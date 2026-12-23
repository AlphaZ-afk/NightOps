"""Offline fixtures only; no external API or merge request is exercised."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path

import httpx
import pytest

import pr_gate as p

REPO = 'AlphaZ-afk/NightOps'
BASE = 'a' * 40
HEAD = 'b' * 40
REF = 'nightops-repair-17'
PROJECT = 'AlphaZ-afk_NightOps'
NOW = datetime(2026, 12, 24, 10, 15, tzinfo=timezone.utc)
PATH = '/repos/' + REPO
PR = PATH + '/pulls/17'
MAIN = PATH + '/git/ref/heads/main'
SONAR_LIST = '/api/project_pull_requests/list'
SONAR_GATE = '/api/qualitygates/project_status'
QUALITY_RUNS = PATH + '/actions/workflows/41/runs'
OFFLINE_RUNS = PATH + '/actions/workflows/42/runs'
QUALITY_JOBS = PATH + '/actions/runs/301/attempts/2/jobs'
OFFLINE_JOBS = PATH + '/actions/runs/302/attempts/2/jobs'
QUALITY_SUITE = PATH + '/check-suites/501'
QUALITY_CHECK = PATH + '/check-runs/601'


def expected(**overrides):
    data = dict(repository=REPO, number=17, base_sha=BASE, head_sha=HEAD, head_ref=REF, sonar_project=PROJECT)
    data.update(overrides)
    return p.ExpectedPR(**data)


class FixtureReader:
    def __init__(self, payloads):
        self.payloads = payloads
        self.calls = []
        self.sequence = {}

    def get_json(self, path, params=None):
        self.calls.append((path, deepcopy(params)))
        if self.sequence.get(path):
            return deepcopy(self.sequence[path].pop(0))
        return deepcopy(self.payloads[path])


def readers():
    repo = {'id': 99, 'full_name': REPO}
    head = {'sha': HEAD, 'ref': REF, 'repo': repo}
    base = {'sha': BASE, 'ref': 'main', 'repo': repo}
    gh = {
        PR: dict(id=88, number=17, state='open', merged=False, draft=False, mergeable=True,
                 mergeable_state='clean', author_association='OWNER', head=head, base=base),
        MAIN: {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': BASE}},
    }
    for filename, wid, rid, jid, sid, cid in [
        ('quality.yml', 41, 301, 401, 501, 601), ('backend-offline.yml', 42, 302, 402, 502, 602),
    ]:
        label, job, steps = p._REQUIRED[filename]
        workflow_path = '.github/workflows/' + filename
        gh[PATH + '/actions/workflows/' + filename] = dict(id=wid, name=label, path=workflow_path, state='active')
        gh[PATH + f'/actions/workflows/{wid}/runs'] = {'total_count': 1, 'workflow_runs': [dict(
            id=rid, workflow_id=wid, path=workflow_path + '@refs/pull/17/merge', event='pull_request', head_sha=HEAD,
            head_branch=REF, repository=repo, head_repository=repo, pull_requests=[dict(
                id=88, number=17, head=head, base=base)], run_attempt=2, status='completed', conclusion='success',
            created_at='2026-12-24T10:00:00Z', run_started_at='2026-12-24T10:00:02Z',
            updated_at='2026-12-24T10:10:00Z', check_suite_id=sid)]}
        gh[PATH + f'/actions/runs/{rid}/attempts/2/jobs'] = {'total_count': 1, 'jobs': [dict(
            id=jid, run_id=rid, run_attempt=2, head_sha=HEAD, name=job, status='completed', conclusion='success',
            steps=[dict(name=s, status='completed', conclusion='success') for s in steps],
            started_at='2026-12-24T10:00:10Z', completed_at='2026-12-24T10:09:59Z',
            check_run_url='https://api.github.com' + PATH + f'/check-runs/{cid}') ]}
        gh[PATH + f'/check-suites/{sid}'] = dict(id=sid, head_sha=HEAD, app={'slug': 'github-actions', 'id': 15368},
                                               status='completed', conclusion='success', repository=repo)
        gh[PATH + f'/check-runs/{cid}'] = dict(id=cid, head_sha=HEAD, name=job, app={'slug': 'github-actions', 'id': 15368},
                                             status='completed', conclusion='success', check_suite={'id': sid})
    sq = {
        SONAR_LIST: {'pullRequests': [dict(key='17', branch=REF, base='main', target='main',
                                          url=f'https://github.com/{REPO}/pull/17', commit={'sha': HEAD},
                                          status={'qualityGateStatus': 'OK'}, analysisDate='2026-12-24T15:35:00+0530')]},
        SONAR_GATE: {'projectStatus': dict(status='OK', ignoredConditions=False, conditions=[
            dict(metricKey=k, comparator=op, errorThreshold=t, actualValue=t, status='OK')
            for k, (op, t) in p._CONDITIONS.items()])},
    }
    # Each fixture object is copied so tests cannot leak mutations into other tests.
    return FixtureReader(json.loads(json.dumps(gh))), FixtureReader(json.loads(json.dumps(sq)))


def verify(gh, sq, exp=None, now=NOW):
    return p.verify_pr_gate(gh, sq, exp or expected(), now=now)


def change(obj, path, value):
    for key in path[:-1]: obj = obj[key]
    if value is DELETE: del obj[path[-1]]
    else: obj[path[-1]] = value


DELETE = object()


def test_valid_fixture_binds_three_independent_observations_and_no_merge():
    gh, sq = readers()
    result = verify(gh, sq)
    assert result['status'] == 'verified' and result['head_sha'] == HEAD and result['base_sha'] == BASE
    assert result['evidence_mode'] == 'injected_fixture_or_adapter'
    assert result['sonar_pr_analysis']['sha'] == HEAD and result['sonar_gate'] == 'OK'
    assert result['quality_workflow']['run_id'] == 301 and result['quality_workflow']['run_attempt'] == 2
    assert result['offline_workflow']['run_id'] == 302 and result['merge_performed'] is False
    assert [k for k, args in sq.calls].count(SONAR_LIST) == 4
    assert [k for k, args in sq.calls].count(SONAR_GATE) == 2
    assert all(args == {'projectKey': PROJECT, 'pullRequest': '17'} for k, args in sq.calls if k == SONAR_GATE)
    assert all(args == {'event': 'pull_request', 'head_sha': HEAD, 'per_page': 100}
               for k, args in gh.calls if k.endswith('/runs'))


@pytest.mark.parametrize('key,value', [
    ('repository', '../another/repo'), ('number', True), ('base_sha', HEAD),
    ('head_sha', 'not-a-sha'), ('head_ref', 'main'), ('head_ref', 'x/../y'),
    ('head_ref', 'x//y'), ('head_ref', 'x.lock'), ('sonar_project', 'project?secret=x'),
])
def test_invalid_expected_identity(key, value):
    with pytest.raises(p.GateBlocked): expected(**{key: value})


@pytest.mark.parametrize('endpoint,path,value', [
    (PR, ('state',), 'closed'), (PR, ('merged',), True), (PR, ('draft',), True),
    (PR, ('mergeable',), None), (PR, ('mergeable_state',), 'blocked'),
    (PR, ('author_association',), 'NONE'), (PR, ('number',), 123),
    (PR, ('head', 'repo', 'full_name'), 'attacker/NightOps'), (PR, ('head', 'repo', 'id'), 1),
    (PR, ('head', 'sha'), 'c'*40), (PR, ('head', 'ref'), 'another'),
    (PR, ('base', 'ref'), 'integration'), (PR, ('base', 'sha'), 'c'*40),
    (MAIN, ('object', 'sha'), 'c'*40),
    (PATH+'/actions/workflows/quality.yml', ('state',), 'disabled_manually'),
    (PATH+'/actions/workflows/quality.yml', ('path',), '.github/workflows/other.yml'),
    (QUALITY_RUNS, ('total_count',), 101), (QUALITY_RUNS, ('workflow_runs',), []),
    (QUALITY_RUNS, ('workflow_runs',0,'workflow_id'), 888),
    (QUALITY_RUNS, ('workflow_runs',0,'path'), '.github/workflows/not-quality.yml'),
    (QUALITY_RUNS, ('workflow_runs',0,'path'), '.github/workflows/quality.yml@refs/pull/18/merge'),
    (QUALITY_RUNS, ('workflow_runs',0,'event'), 'push'),
    (QUALITY_RUNS, ('workflow_runs',0,'head_sha'), BASE),
    (QUALITY_RUNS, ('workflow_runs',0,'head_branch'), 'other'),
    (QUALITY_RUNS, ('workflow_runs',0,'head_repository','id'), 92),
    (QUALITY_RUNS, ('workflow_runs',0,'pull_requests'), []),
    (QUALITY_RUNS, ('workflow_runs',0,'pull_requests',0,'number'), 18),
    (QUALITY_RUNS, ('workflow_runs',0,'pull_requests',0,'head','sha'), BASE),
    (QUALITY_RUNS, ('workflow_runs',0,'pull_requests',0,'base','sha'), 'c'*40),
    (QUALITY_RUNS, ('workflow_runs',0,'run_attempt'), 0),
    (QUALITY_RUNS, ('workflow_runs',0,'status'), 'in_progress'),
    (QUALITY_RUNS, ('workflow_runs',0,'conclusion'), 'failure'),
    (QUALITY_RUNS, ('workflow_runs',0,'run_started_at'), '2026-12-24T10:10:01Z'),
    (QUALITY_RUNS, ('workflow_runs',0,'updated_at'), '2026-12-23T10:00:00Z'),
    (QUALITY_JOBS, ('total_count',), 2),
    (QUALITY_JOBS, ('jobs',0,'name'), 'lookalike'),
    (QUALITY_JOBS, ('jobs',0,'run_id'), 999),
    (QUALITY_JOBS, ('jobs',0,'run_attempt'), 1),
    (QUALITY_JOBS, ('jobs',0,'workflow_name'), 'wrong'),
    (QUALITY_JOBS, ('jobs',0,'head_branch'), 'wrong'),
    (QUALITY_JOBS, ('jobs',0,'head_sha'), BASE),
    (QUALITY_JOBS, ('jobs',0,'conclusion'), 'skipped'),
    (QUALITY_JOBS, ('jobs',0,'steps',0,'conclusion'), 'skipped'),
    (QUALITY_JOBS, ('jobs',0,'steps'), []),
    (QUALITY_JOBS, ('jobs',0,'started_at'), '2026-12-24T09:00:00Z'),
    (QUALITY_JOBS, ('jobs',0,'check_run_url'), 'https://evil.example/check-runs/601'),
    (QUALITY_SUITE, ('app','slug'), 'not-github-actions'),
    (QUALITY_SUITE, ('conclusion',), 'neutral'),
    (QUALITY_CHECK, ('app','id'), 999),
    (QUALITY_CHECK, ('check_suite','id'), 987),
    (QUALITY_CHECK, ('conclusion',), 'failure'),
    (OFFLINE_RUNS, ('workflow_runs',0,'conclusion'), 'failure'),
    (OFFLINE_JOBS, ('jobs',0,'steps',2,'conclusion'), 'skipped'),
])
def test_github_fails_closed(endpoint, path, value):
    gh, sq = readers()
    change(gh.payloads[endpoint], path, value)
    with pytest.raises(p.GateBlocked): verify(gh, sq)


@pytest.mark.parametrize('endpoint,path,value', [
    (SONAR_LIST, ('pullRequests',), []),
    (SONAR_LIST, ('pullRequests',0,'branch'), 'other'),
    (SONAR_LIST, ('pullRequests',0,'base'), 'develop'),
    (SONAR_LIST, ('pullRequests',0,'target'), 'develop'),
    (SONAR_LIST, ('pullRequests',0,'url'), 'https://example.invalid/pr/17'),
    (SONAR_LIST, ('pullRequests',0,'commit','sha'), BASE),
    (SONAR_LIST, ('pullRequests',0,'commit'), DELETE),
    (SONAR_LIST, ('pullRequests',0,'status','qualityGateStatus'), 'ERROR'),
    (SONAR_LIST, ('pullRequests',0,'analysisDate'), '2026-12-24T09:59:59Z'),
    (SONAR_LIST, ('pullRequests',0,'analysisDate'), '2026-12-24T10:10:10Z'),
    (SONAR_LIST, ('pullRequests',0,'analysisDate'), '2026-12-24T10:05:00'),
    (SONAR_GATE, ('projectStatus','status'), 'WARN'),
    (SONAR_GATE, ('projectStatus','ignoredConditions'), True),
    (SONAR_GATE, ('projectStatus','ignoredConditions'), DELETE),
    (SONAR_GATE, ('projectStatus','conditions'), []),
    (SONAR_GATE, ('projectStatus','conditions',0,'status'), 'ERROR'),
    (SONAR_GATE, ('projectStatus','conditions',0,'metricKey'), 'not-required'),
    (SONAR_GATE, ('projectStatus','conditions',0,'errorThreshold'), '5'),
    (SONAR_GATE, ('projectStatus','conditions',0,'actualValue'), '4'),
    (SONAR_GATE, ('projectStatus','conditions',0,'actualValue'), 'NaN'),
    (SONAR_GATE, ('projectStatus','conditions',0,'actualValue'), 'garbage'),
])
def test_sonar_fails_closed(endpoint, path, value):
    gh, sq = readers()
    change(sq.payloads[endpoint], path, value)
    with pytest.raises(p.GateBlocked): verify(gh, sq)


def test_newer_pending_run_supersedes_older_green():
    gh, sq = readers()
    payload = gh.payloads[QUALITY_RUNS]
    new = deepcopy(payload['workflow_runs'][0]); new['id'] = 999
    new['created_at'] = '2026-12-24T10:11:00Z'; new['status'] = 'queued'; new['conclusion'] = None
    payload['workflow_runs'].append(new); payload['total_count'] = 2
    with pytest.raises(p.GateBlocked, match='Latest'): verify(gh, sq)


def test_relevant_run_repeated_id_blocks():
    gh, sq = readers(); payload = gh.payloads[QUALITY_RUNS]
    payload['workflow_runs'].append(deepcopy(payload['workflow_runs'][0])); payload['total_count'] = 2
    with pytest.raises(p.GateBlocked, match='Ambiguous'): verify(gh, sq)


def test_sonar_duplicate_pr_row_blocks():
    gh, sq = readers(); rows = sq.payloads[SONAR_LIST]['pullRequests']; rows.append(deepcopy(rows[0]))
    with pytest.raises(p.GateBlocked): verify(gh, sq)


def test_duplicate_quality_metric_blocks():
    gh, sq = readers(); rows = sq.payloads[SONAR_GATE]['projectStatus']['conditions']; rows.append(deepcopy(rows[0]))
    with pytest.raises(p.GateBlocked): verify(gh, sq)


def test_changed_pr_after_first_read_blocks():
    gh, sq = readers(); first = deepcopy(gh.payloads[PR]); moved = deepcopy(first)
    moved['head']['sha'] = 'c'*40; gh.sequence[PR] = [first, moved]
    with pytest.raises(p.GateBlocked): verify(gh, sq)


def test_sonar_revision_or_date_can_change_during_read():
    gh, sq = readers(); first = deepcopy(sq.payloads[SONAR_LIST]); moved = deepcopy(first)
    moved['pullRequests'][0]['analysisDate'] = '2026-12-24T10:06:00Z'; sq.sequence[SONAR_LIST] = [first, moved]
    with pytest.raises(p.GateBlocked, match='changed'): verify(gh, sq)


def test_gate_value_can_change_during_final_read():
    gh, sq = readers(); first = deepcopy(sq.payloads[SONAR_GATE]); moved = deepcopy(first)
    moved['projectStatus']['conditions'][3]['actualValue'] = '99'; sq.sequence[SONAR_GATE] = [first, moved]
    with pytest.raises(p.GateBlocked, match='changed'): verify(gh, sq)


def test_valid_new_run_changed_after_check_is_rejected():
    gh, sq = readers(); first = deepcopy(gh.payloads[QUALITY_RUNS]); moved = deepcopy(first)
    moved['workflow_runs'][0]['id'] = 777; moved['workflow_runs'][0]['status'] = 'queued'
    gh.sequence[QUALITY_RUNS] = [first, moved]
    with pytest.raises(p.GateBlocked): verify(gh, sq)


def test_now_must_be_zoned_and_cannot_use_old_analysis():
    gh, sq = readers()
    with pytest.raises(p.GateBlocked): verify(gh, sq, now=NOW.replace(tzinfo=None))
    with pytest.raises(p.GateBlocked): verify(gh, sq, now=NOW.replace(day=26))


def test_readonly_http_adapter_uses_only_fixed_origin_get_and_no_redirects():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={'ok': True})
    with p.HttpReader('https://api.github.com', 'fixture-secret', transport=httpx.MockTransport(handler)) as c:
        assert c.get_json('/repos/owner/repo', {'key':'v'}) == {'ok': True}
        with pytest.raises(p.GateBlocked): c.get_json('//evil.test/path')
    assert len(requests) == 1 and requests[0].method == 'GET' and requests[0].url.host == 'api.github.com'
    assert requests[0].headers['Authorization'] == 'Bearer fixture-secret'
    with pytest.raises(p.GateBlocked): p.HttpReader('https://evil.test')


@pytest.mark.parametrize('status,body', [(302, 'redirect'), (403, 'fixture-secret'), (200, 'not-json'), (200, '[]')])
def test_http_errors_are_sanitized(status, body):
    with p.HttpReader('https://sonarcloud.io', transport=httpx.MockTransport(
        lambda request: httpx.Response(status, text=body, headers={'Location': 'https://evil.test'}))) as reader:
        with pytest.raises(p.GateBlocked) as refusal: reader.get_json('/api/x')
        assert 'fixture-secret' not in str(refusal.value)


def test_cli_uses_injected_reader_and_outputs_never_merge(monkeypatch, capsys):
    gh, sq = readers()
    class Reader:
        def __init__(self, origin, token): self.value = gh if 'github' in origin else sq
        def __enter__(self): return self.value
        def __exit__(self, *args): pass
    monkeypatch.setattr(p, 'HttpReader', Reader)
    real = p.verify_pr_gate
    monkeypatch.setattr(p, 'verify_pr_gate', lambda github, sonar, exp: real(github, sonar, exp, now=NOW))
    opts = ['--repository', REPO, '--pr', '17', '--base-sha', BASE, '--head-sha', HEAD,
            '--head-ref', REF, '--sonar-project', PROJECT]
    assert p.main(opts) == 0
    output = json.loads(capsys.readouterr().out); assert output['merge_performed'] is False
    gh.payloads[PR]['draft'] = True
    assert p.main(opts) == 1
    output = json.loads(capsys.readouterr().err); assert output['status'] == 'blocked' and not output['merge_performed']


def test_exact_attempt_endpoint_accepts_documented_job_shape_without_optional_attempt_field():
    gh, sq = readers()
    del gh.payloads[QUALITY_JOBS]['jobs'][0]['run_attempt']
    gh.payloads[QUALITY_RUNS]['workflow_runs'][0]['path'] = '.github/workflows/quality.yml@main'
    assert verify(gh, sq)['status'] == 'verified'
