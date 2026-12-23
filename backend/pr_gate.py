"""Read-only, fail-closed promotion evidence for a trusted GitHub PR.

This module never creates, approves, updates or merges a PR. A positive result
is a point-in-time observation, not an atomic merge authorization. Re-run it
immediately before the separately authorized promotion, requiring the same
head SHA in the merge API; a changed base is a reason to stop and re-verify.

SonarCloud's documented project_analyses/search supports long-lived branches,
not PR keys. Its project_pull_requests/list provides commit.sha, analysisDate,
branch/base and status. We bind the exact PR gate to this metadata on both sides
of the gate read and again after rechecking GitHub. No generic commit-status
check is accepted as proof of Actions success.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import os
import re
import sys
from typing import Any, Protocol

import httpx


class GateBlocked(RuntimeError):
    """A safe, sanitized refusal; no merge is allowed."""


class JsonReader(Protocol):
    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict: ...


class HttpReader:
    """Fixed-origin GET-only client. No redirects, inherited proxy or body logs."""
    def __init__(self, origin: str, token: str | None = None, *, transport=None):
        if origin not in ('https://api.github.com', 'https://sonarcloud.io'):
            raise GateBlocked('Unapproved read-only API origin')
        headers = {'Accept': 'application/json'}
        if origin.endswith('github.com'):
            headers.update({'Accept': 'application/vnd.github+json',
                            'X-GitHub-Api-Version': '2022-11-28'})
        if token:
            headers['Authorization'] = 'Bearer ' + token
        self.is_live = transport is None
        self._client = httpx.Client(base_url=origin, headers=headers, timeout=20,
                                    follow_redirects=False, trust_env=False,
                                    transport=transport)

    def get_json(self, path: str, params=None):
        if not path.startswith('/') or path.startswith('//') or '..' in path:
            raise GateBlocked('Unapproved API path')
        try:
            response = self._client.get(path, params=params)
            response.raise_for_status()
            value = response.json()
        except (httpx.HTTPError, ValueError):
            raise GateBlocked('API evidence unavailable or invalid') from None
        if not isinstance(value, dict):
            raise GateBlocked('API evidence is not an object')
        return value

    def __enter__(self): return self
    def __exit__(self, *args): self._client.close()


_SHA = re.compile(r'[a-f0-9]{40}\Z')
_REPO = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z')
_HEAD_REF = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,127}\Z')
_PROJECT = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,254}\Z')
_TRUSTED_AUTHORS = {'OWNER', 'MEMBER', 'COLLABORATOR'}


def require(condition, message):
    if not condition:
        raise GateBlocked(message)


def timestamp(value):
    require(isinstance(value, str), 'Missing server timestamp')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    require(result.tzinfo is not None, 'Unzoned server timestamp')
    return result.astimezone(timezone.utc)


def same_repo(value, expected):
    return isinstance(value, str) and value.casefold() == expected.casefold()


def integer(value):
    return type(value) is int and value > 0


@dataclass(frozen=True)
class ExpectedPR:
    repository: str
    number: int
    base_sha: str
    head_sha: str
    head_ref: str
    sonar_project: str

    def __post_init__(self):
        require(isinstance(self.repository, str) and _REPO.fullmatch(self.repository)
                and '..' not in self.repository, 'Invalid expected repository')
        require(integer(self.number), 'Invalid PR number')
        require(isinstance(self.base_sha, str) and _SHA.fullmatch(self.base_sha)
                and isinstance(self.head_sha, str) and _SHA.fullmatch(self.head_sha)
                and self.base_sha != self.head_sha, 'Expected exact distinct commit SHAs')
        require(isinstance(self.head_ref, str) and _HEAD_REF.fullmatch(self.head_ref)
                and self.head_ref != 'main' and '..' not in self.head_ref
                and '//' not in self.head_ref and not self.head_ref.endswith(('.', '/', '.lock')),
                'Invalid expected candidate branch')
        require(isinstance(self.sonar_project, str) and _PROJECT.fullmatch(self.sonar_project),
                'Invalid expected Sonar project')

    @property
    def gh_path(self): return '/repos/' + self.repository


def _pr_snapshot(github, expected):
    path = expected.gh_path
    pr = github.get_json(f'{path}/pulls/{expected.number}')
    require(pr['number'] == expected.number and integer(pr['id'])
            and pr['state'] == 'open' and pr['merged'] is False,
            'PR is not the expected open unmerged request')
    require(pr['draft'] is False and pr['mergeable'] is True,
            'PR is draft, conflicted or mergeability is unknown')
    require(pr['mergeable_state'] == 'clean', 'PR mergeability is not clean')
    require(pr['author_association'] in _TRUSTED_AUTHORS, 'PR author association is not trusted')
    head, base = pr['head'], pr['base']
    require(same_repo(head['repo']['full_name'], expected.repository)
            and same_repo(base['repo']['full_name'], expected.repository)
            and integer(head['repo']['id']) and head['repo']['id'] == base['repo']['id'],
            'Fork or wrong PR repository')
    require(head['sha'] == expected.head_sha and head['ref'] == expected.head_ref
            and base['ref'] == 'main' and base['sha'] == expected.base_sha,
            'PR base or candidate head changed')
    branch = github.get_json(f'{path}/git/ref/heads/main')
    require(branch['ref'] == 'refs/heads/main' and branch['object']['type'] == 'commit'
            and branch['object']['sha'] == expected.base_sha, 'Main advanced or branch evidence mismatched')
    return (pr['id'], head['repo']['id'], head['sha'], base['sha'], head['ref'])


def _bounded_rows(payload, field):
    rows = payload[field]
    require(isinstance(rows, list) and type(payload['total_count']) is int
            and payload['total_count'] == len(rows) <= 100,
            'Incomplete or oversized GitHub evidence; pagination required')
    return rows


_REQUIRED = {
    'quality.yml': ('NightOps quality', 'quality', (
        'Admit trusted source', 'Verify checkout revision', 'Build frontend',
        'Run Python tests with coverage', 'Run offline Omega JavaScript tests with LCOV',
        'Scan trusted pull request',
    )),
    'backend-offline.yml': ('Backend offline verification', 'backend', (
        'Verify checkout revision', 'Build backend test image',
        'Run backend tests without network access',
    )),
}


def _successful_check(github, expected, run, job, repo_id):
    """Only the actual Actions job/check suite, not a similarly named status."""
    path = expected.gh_path
    suite_id = run['check_suite_id']
    require(integer(suite_id), 'Workflow has no check suite')
    suite = github.get_json(f'{path}/check-suites/{suite_id}')
    require(suite['id'] == suite_id and suite['head_sha'] == expected.head_sha
            and suite['app']['slug'] == 'github-actions' and integer(suite['app']['id'])
            and suite['status'] == 'completed' and suite['conclusion'] == 'success'
            and suite['repository']['id'] == repo_id
            and same_repo(suite['repository']['full_name'], expected.repository),
            'Actions check suite identity or conclusion invalid')
    match = re.fullmatch(r'https://api\.github\.com/repos/' + re.escape(expected.repository)
                         + r'/check-runs/([1-9][0-9]*)', job['check_run_url'], re.I)
    require(match is not None, 'Job check run URL invalid')
    check_id = int(match.group(1))
    check = github.get_json(f'{path}/check-runs/{check_id}')
    require(check['id'] == check_id and check['head_sha'] == expected.head_sha
            and check['name'] == job['name'] and check['check_suite']['id'] == suite_id
            and check['app']['slug'] == 'github-actions' and check['app']['id'] == suite['app']['id']
            and check['status'] == 'completed' and check['conclusion'] == 'success',
            'Actions job check identity or conclusion invalid')
    return check_id


def _workflow_snapshot(github, expected, filename, pr_id, repo_id, now):
    path = expected.gh_path
    label, job_name, required_steps = _REQUIRED[filename]
    workflow = github.get_json(f'{path}/actions/workflows/{filename}')
    wid = workflow['id']
    require(integer(wid) and workflow['path'] == '.github/workflows/' + filename
            and workflow['name'] == label and workflow['state'] == 'active',
            'Expected Actions workflow identity is unavailable')
    payload = github.get_json(f'{path}/actions/workflows/{wid}/runs', {
        'event': 'pull_request', 'head_sha': expected.head_sha, 'per_page': 100,
    })
    candidates = []
    seen = set()
    # GitHub documents a run path with an optional @ref suffix. Bind the
    # workflow file and allow only refs belonging to this exact PR/base/head.
    workflow_path = '.github/workflows/' + filename
    run_paths = {workflow_path, *(workflow_path + '@' + ref for ref in (
        'main', 'refs/heads/main', expected.head_ref, 'refs/heads/' + expected.head_ref,
        expected.head_sha, f'refs/pull/{expected.number}/merge', f'refs/pull/{expected.number}/head'))}
    for run in _bounded_rows(payload, 'workflow_runs'):
        require(integer(run['id']) and run['id'] not in seen, 'Ambiguous workflow runs')
        seen.add(run['id'])
        require(run['workflow_id'] == wid and run['path'] in run_paths
                and run['event'] == 'pull_request' and run['head_sha'] == expected.head_sha
                and run['head_branch'] == expected.head_ref
                and same_repo(run['repository']['full_name'], expected.repository)
                and same_repo(run['head_repository']['full_name'], expected.repository)
                and run['repository']['id'] == repo_id == run['head_repository']['id'],
                'Actions run does not bind the expected workflow/head/repository')
        associations = run['pull_requests']
        require(isinstance(associations, list) and bool(associations),
                'Actions run has no verifiable PR association')
        matching = [entry for entry in associations if entry['number'] == expected.number]
        if not matching:
            continue
        require(len(matching) == 1 and matching[0]['id'] == pr_id
                and matching[0]['head']['sha'] == expected.head_sha
                and matching[0]['head']['ref'] == expected.head_ref
                and matching[0]['base']['sha'] == expected.base_sha
                and matching[0]['base']['ref'] == 'main'
                and matching[0]['head']['repo']['id'] == repo_id == matching[0]['base']['repo']['id'],
                'Actions run PR association is stale or mismatched')
        require(integer(run['run_attempt']), 'Missing Actions run attempt')
        candidates.append((timestamp(run['created_at']), run['id'], run['run_attempt'], run))
    require(bool(candidates), 'No exact PR Actions run found')
    # Do not cherry-pick an earlier green run while the latest is pending or red.
    _, run_id, attempt, run = max(candidates, key=lambda value: value[:3])
    require(run['status'] == 'completed' and run['conclusion'] == 'success',
            f'Latest {label} run is not completed successfully')
    created, started, updated = map(timestamp, (run['created_at'], run['run_started_at'], run['updated_at']))
    require(created <= started <= updated <= now + timedelta(seconds=5)
            and now - updated <= timedelta(hours=24), 'Actions run timestamp stale or inconsistent')
    payload = github.get_json(f'{path}/actions/runs/{run_id}/attempts/{attempt}/jobs', {'per_page': 100})
    jobs = _bounded_rows(payload, 'jobs')
    matches = [job for job in jobs if job['name'] == job_name]
    require(len(matches) == 1, 'Expected Actions job missing or ambiguous')
    job = matches[0]
    require(integer(job['id']) and job['run_id'] == run_id and job.get('run_attempt', attempt) == attempt
            and job['head_sha'] == expected.head_sha and job.get('workflow_name', label) == label
            and job.get('head_branch', expected.head_ref) == expected.head_ref and job['status'] == 'completed'
            and job['conclusion'] == 'success', 'Actions job did not pass for the exact run attempt')
    steps = job['steps']
    require(isinstance(steps, list), 'Actions step evidence missing')
    for step_name in required_steps:
        entries = [step for step in steps if step['name'] == step_name]
        require(len(entries) == 1 and entries[0]['status'] == 'completed'
                and entries[0]['conclusion'] == 'success', 'Required Actions step was missing, skipped or failed')
    js, jc = timestamp(job['started_at']), timestamp(job['completed_at'])
    require(started <= js <= jc <= updated + timedelta(seconds=2), 'Actions job timestamps inconsistent')
    check_id = _successful_check(github, expected, run, job, repo_id)
    return {'workflow_id': wid, 'run_id': run_id, 'run_attempt': attempt,
            'job_id': job['id'], 'check_run_id': check_id, 'head_sha': expected.head_sha,
            'job_started_at': js.isoformat(), 'job_completed_at': jc.isoformat()}


def _sonar_pr_snapshot(sonar, expected, quality, now):
    result = sonar.get_json('/api/project_pull_requests/list', {'project': expected.sonar_project})
    fields = result['pullRequests']
    require(isinstance(fields, list), 'Sonar PR list missing')
    rows = [row for row in fields if row['key'] == str(expected.number)]
    require(len(rows) == 1, 'Sonar PR analysis missing or ambiguous')
    row = rows[0]
    require(row['branch'] == expected.head_ref and row['base'] == 'main'
            and row.get('target', 'main') == 'main'
            and same_repo(row['url'], f'https://github.com/{expected.repository}/pull/{expected.number}')
            and row['commit']['sha'] == expected.head_sha,
            'Sonar PR analysis is for a different branch, PR or revision')
    require(row['status']['qualityGateStatus'] == 'OK', 'Latest Sonar PR gate is not green')
    analyzed = timestamp(row['analysisDate'])
    require(timestamp(quality['job_started_at']) - timedelta(seconds=2) <= analyzed
            <= timestamp(quality['job_completed_at']) + timedelta(seconds=2)
            and analyzed <= now + timedelta(seconds=5) and now - analyzed <= timedelta(hours=24),
            'Sonar PR analysis is stale or not from the verified quality job')
    return {'key': row['key'], 'branch': row['branch'], 'base': row['base'],
            'sha': row['commit']['sha'], 'analysis_at': analyzed.isoformat(),
            'status': row['status']['qualityGateStatus']}


# The existing main Quality Gate's required new-code conditions. No changes to
# thresholds, exclusions or handling of ignored checks are made by this guard.
_CONDITIONS = {
    'new_reliability_rating': ('GT', '1'), 'new_security_rating': ('GT', '1'),
    'new_maintainability_rating': ('GT', '1'), 'new_coverage': ('LT', '80'),
    'new_duplicated_lines_density': ('GT', '3'), 'new_security_hotspots_reviewed': ('LT', '100'),
}


def _gate(sonar, expected):
    gate = sonar.get_json('/api/qualitygates/project_status', {
        'projectKey': expected.sonar_project, 'pullRequest': str(expected.number),
    })['projectStatus']
    require(gate['status'] == 'OK' and gate['ignoredConditions'] is False,
            'Sonar PR gate failed or ignored conditions')
    conditions = gate['conditions']
    require(isinstance(conditions, list), 'Sonar PR gate conditions missing')
    by_metric = {}
    for condition in conditions:
        metric = condition['metricKey']
        require(isinstance(metric, str) and metric not in by_metric
                and condition['status'] == 'OK', 'Sonar PR gate condition failed or is ambiguous')
        by_metric[metric] = condition
    require(set(_CONDITIONS) <= set(by_metric), 'Required Sonar PR gate conditions missing')
    for metric, (comparator, threshold) in _CONDITIONS.items():
        condition = by_metric[metric]
        actual, limit = Decimal(condition['actualValue']), Decimal(condition['errorThreshold'])
        require(condition['comparator'] == comparator and limit == Decimal(threshold)
                and actual.is_finite() and (actual <= limit if comparator == 'GT' else actual >= limit),
                'Sonar PR condition threshold or value is inconsistent')
    return {metric: {'status': row['status'], 'value': row.get('actualValue'),
                     'threshold': row.get('errorThreshold')} for metric, row in sorted(by_metric.items())}


def verify_pr_gate(github: JsonReader, sonar: JsonReader, expected: ExpectedPR, *, now=None) -> dict:
    """Return evidence only if every exact, current, read-only check passes."""
    now = now if now is not None else datetime.now(timezone.utc)
    require(isinstance(now, datetime) and now.tzinfo is not None, 'Unzoned verification time')
    try:
        pr = _pr_snapshot(github, expected)
        quality = _workflow_snapshot(github, expected, 'quality.yml', pr[0], pr[1], now)
        offline = _workflow_snapshot(github, expected, 'backend-offline.yml', pr[0], pr[1], now)
        before = _sonar_pr_snapshot(sonar, expected, quality, now)
        gate = _gate(sonar, expected)
        require(_sonar_pr_snapshot(sonar, expected, quality, now) == before,
                'Sonar PR analysis changed while reading its gate')
        require(_pr_snapshot(github, expected) == pr, 'PR changed while verifying evidence')
        require(_workflow_snapshot(github, expected, 'quality.yml', pr[0], pr[1], now) == quality
                and _workflow_snapshot(github, expected, 'backend-offline.yml', pr[0], pr[1], now) == offline,
                'A newer or changed Actions run appeared during verification')
        require(_sonar_pr_snapshot(sonar, expected, quality, now) == before
                and _gate(sonar, expected) == gate
                and _sonar_pr_snapshot(sonar, expected, quality, now) == before,
                'Sonar PR gate changed while verifying Actions')
        require(_pr_snapshot(github, expected) == pr, 'PR changed at final verification')
    except (KeyError, TypeError, IndexError, ValueError, AttributeError, InvalidOperation, OverflowError):
        raise GateBlocked('Incomplete or malformed API evidence') from None
    live = (type(github) is HttpReader and type(sonar) is HttpReader
            and github.is_live and sonar.is_live)
    return {'status': 'verified', 'evidence_mode': 'live_read_only_api' if live else 'injected_fixture_or_adapter',
            'repository': expected.repository, 'pr_number': expected.number,
            'base_ref': 'main', 'base_sha': expected.base_sha, 'head_ref': expected.head_ref,
            'head_sha': expected.head_sha, 'observed_at': now.isoformat(),
            'quality_workflow': quality, 'offline_workflow': offline,
            'sonar_project': expected.sonar_project, 'sonar_pr_analysis': before,
            'sonar_gate': 'OK', 'sonar_conditions': gate,
            'merge_performed': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description='Read-only exact PR promotion evidence; never merges.')
    parser.add_argument('--repository', required=True)
    parser.add_argument('--pr', type=int, required=True)
    parser.add_argument('--base-sha', required=True)
    parser.add_argument('--head-sha', required=True)
    parser.add_argument('--head-ref', required=True)
    parser.add_argument('--sonar-project', required=True)
    args = parser.parse_args(argv)
    try:
        expected = ExpectedPR(args.repository, args.pr, args.base_sha, args.head_sha,
                              args.head_ref, args.sonar_project)
        # Public repositories may be queried anonymously. For private evidence,
        # explicitly configure read-only credentials in the process environment.
        with HttpReader('https://api.github.com', os.getenv('NIGHTOPS_GITHUB_READ_TOKEN')) as github:
            with HttpReader('https://sonarcloud.io', os.getenv('SONAR_TOKEN')) as sonar:
                result = verify_pr_gate(github, sonar, expected)
    except GateBlocked as error:
        print(json.dumps({'status': 'blocked', 'reason': str(error), 'merge_performed': False}), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
