"""Opt-in Omega reviewer. Repository data is untrusted; provider calls are bounded."""
from __future__ import annotations

import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit

try:
    from .repair_workspace import SECRET_PATTERN
except ImportError:
    from repair_workspace import SECRET_PATTERN

DEFAULT_MODEL = 'groq:openai/gpt-oss-20b'
MAX_INPUT_BYTES = 16000
MAX_OUTPUT_BYTES = 8192
DIAGNOSTIC_CATEGORIES = frozenset({'network_connectivity_failure', 'authentication_failure',
    'rate_limited', 'quota_exhausted', 'model_unavailable', 'missing_usage_information',
    'invalid_response', 'output_token_exhaustion', 'subprocess_timeout', 'provider_timeout',
    'usage_limit_exceeded', 'local_quota_exhausted', 'budget_unavailable', 'cancelled', 'no_change_proposal', 'unavailable'})


def diagnostic_category(value):
    return value if isinstance(value, str) and value in DIAGNOSTIC_CATEGORIES else 'unavailable'


def valid_usage(usage):
    if (not isinstance(usage, dict) or not {'inputTokens', 'outputTokens'} <= set(usage)
            or set(usage) - {'inputTokens', 'outputTokens', 'reasoningTokens', 'totalTokens'}
            or any(type(value) is not int or not 0 <= value <= 10000000 for value in usage.values())):
        return False
    total = usage['inputTokens'] + usage['outputTokens'] + usage.get('reasoningTokens', 0)
    return 'totalTokens' not in usage or usage['totalTokens'] == total


def usage_total(usage):
    return usage['inputTokens'] + usage['outputTokens'] + usage.get('reasoningTokens', 0)
SENSITIVE = re.compile(r'(?i)(?:bearer\s+\S{8,}|(?:password|secret|token|api[_-]?key)\s*[:=]\s*[\'\"]?[^\s\'\",]{8,}|-----BEGIN [^-]*PRIVATE KEY-----)')


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


def _decode(raw):
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Invalid constant')))


def _safe_text(text):
    if not isinstance(text, str) or any(ord(c) < 32 and c not in '\n\r\t' for c in text):
        raise ValueError('Invalid text')
    encoded = text.encode('utf-8')
    if SECRET_PATTERN.search(encoded) or SENSITIVE.search(text):
        raise ValueError('Sensitive content')
    # Do not disclose any configured credential, even if it has an unusual format.
    for name, value in os.environ.items():
        if re.search(r'(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)', name, re.I) and len(value) >= 8 and value in text:
            raise ValueError('Sensitive content')
    # Proxy URLs may contain credentials that are not named like API keys.
    proxy = os.environ.get('HTTPS_PROXY', '') if os.getenv('NIGHTOPS_REVIEW_INHERIT_PROXY') == '1' else ''
    try:
        parsed = urlsplit(proxy)
        credentials = (parsed.username, parsed.password)
    except ValueError:
        raise ValueError('Invalid proxy configuration') from None
    for credential in credentials:
        if credential and (credential in text or unquote(credential) in text):
            raise ValueError('Sensitive content')
    return text


def _check_values(value):
    if isinstance(value, str):
        _safe_text(value)
    elif isinstance(value, dict):
        for key, item in value.items():
            _safe_text(key)
            _check_values(item)
    elif isinstance(value, list):
        for item in value:
            _check_values(item)


def _verdict(value):
    if not isinstance(value, dict) or set(value) != {'verdict', 'summary', 'identified_risks', 'recommended_action'}:
        raise ValueError('Invalid review schema')
    if value['verdict'] not in ('PASS', 'HOLD'):
        raise ValueError('Invalid review verdict')
    for key in ('summary', 'recommended_action'):
        if not isinstance(value[key], str) or not value[key].strip() or len(value[key]) > 1000:
            raise ValueError('Invalid review text')
        _safe_text(value[key])
    risks = value['identified_risks']
    if not isinstance(risks, list) or len(risks) > 10 or any(not isinstance(x, str) or not x.strip() or len(x) > 500 for x in risks):
        raise ValueError('Invalid risks')
    for risk in risks:
        _safe_text(risk)
    return value


class OmegaReviewer:
    """One model call per request; durable daily reservations are never refunded."""
    def __init__(self, database, *, model=DEFAULT_MODEL, max_requests=10, daily_tokens=40000,
                 call_tokens=4096, timeout=90, invoke=None):
        if not re.fullmatch(r'groq:[A-Za-z0-9][A-Za-z0-9._/-]{0,127}', model):
            raise ValueError('Only explicitly configured Groq models are allowed')
        if any(type(v) is not int for v in (max_requests, daily_tokens, call_tokens, timeout)):
            raise ValueError('Reviewer limits must be integers')
        if not (1 <= max_requests <= 1000 and 2048 <= call_tokens <= 16000
                and call_tokens <= daily_tokens <= 10000000 and 1 <= timeout <= 300):
            raise ValueError('Reviewer limits out of range')
        self.database, self.model = str(database), model
        self.max_requests, self.daily_tokens, self.call_tokens, self.timeout = max_requests, daily_tokens, call_tokens, timeout
        self.invoke = invoke or self._invoke
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS reviewer_budget (day TEXT PRIMARY KEY, requests INTEGER NOT NULL, reserved_tokens INTEGER NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, unknown_usage INTEGER NOT NULL)')

    @classmethod
    def from_environment(cls, database):
        if os.getenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED') != '1':
            raise ValueError('Free-tier confirmation is required; billing is controlled by the provider')
        return cls(database, model=os.getenv('NIGHTOPS_REVIEW_MODEL', DEFAULT_MODEL),
                   max_requests=int(os.getenv('NIGHTOPS_REVIEW_MAX_REQUESTS', '10')),
                   daily_tokens=int(os.getenv('NIGHTOPS_REVIEW_DAILY_TOKENS', '40000')),
                   call_tokens=int(os.getenv('NIGHTOPS_REVIEW_CALL_TOKENS', '4096')),
                   timeout=int(os.getenv('NIGHTOPS_REVIEW_TIMEOUT_SECONDS', '90')))

    def _reserve(self, *, preserve_review=False):
        day = datetime.now(timezone.utc).date().isoformat()
        with closing(sqlite3.connect(self.database, timeout=30, isolation_level=None)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT OR IGNORE INTO reviewer_budget VALUES (?, 0, 0, 0, 0, 0)', (day,))
            changed = db.execute('UPDATE reviewer_budget SET requests=requests+1, reserved_tokens=reserved_tokens+? WHERE day=? AND requests<? AND reserved_tokens+?<=?',
                                 (self.call_tokens, day, self.max_requests - int(preserve_review),
                                  self.call_tokens * (1 + int(preserve_review)), self.daily_tokens)).rowcount
            db.commit()
        return day if changed else None

    def _record(self, day, usage):
        valid = valid_usage(usage)
        with closing(sqlite3.connect(self.database)) as db:
            if valid and 'reasoningTokens' in usage:
                # A separate sidecar avoids migrating existing budget databases.
                db.execute('ATTACH DATABASE ? AS reasoning_usage', (self.database + '.reasoning.sqlite',))
                db.execute('CREATE TABLE IF NOT EXISTS reasoning_usage.daily_reasoning (day TEXT PRIMARY KEY, tokens INTEGER NOT NULL, calls INTEGER NOT NULL)')
            with db:
                db.execute('UPDATE reviewer_budget SET input_tokens=input_tokens+?, output_tokens=output_tokens+?, unknown_usage=unknown_usage+? WHERE day=?',
                           (usage['inputTokens'] if valid else 0,
                            usage['outputTokens'] + usage.get('reasoningTokens', 0) if valid else 0,
                            0 if valid else 1, day))
                if valid and 'reasoningTokens' in usage:
                    db.execute('INSERT INTO reasoning_usage.daily_reasoning VALUES (?, ?, 1) ON CONFLICT(day) DO UPDATE SET tokens=tokens+excluded.tokens, calls=calls+1',
                               (day, usage['reasoningTokens']))
        return usage if valid else None

    def _invoke(self, request):
        allowed = {'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'GROQ_API_KEY'}
        if os.getenv('NIGHTOPS_REVIEW_INHERIT_PROXY') == '1':
            allowed.update({'HTTPS_PROXY', 'NODE_USE_ENV_PROXY', 'NO_PROXY'})
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        env.update(OMEGA_TELEMETRY='0', DO_NOT_TRACK='1', OTEL_SDK_DISABLED='true',
                   OMEGA_NO_UPDATE_CHECK='1', OMEGA_TRACE_EXPORT_MODE='off')
        if not env.get('GROQ_API_KEY'):
            return {'error': 'authentication_failure'}
        try:
            process = subprocess.run(['node', str(Path(__file__).with_name('omega_reviewer.mjs'))],
                                     input=json.dumps(request).encode(), stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, timeout=self.timeout, env=env, check=False)
        except subprocess.TimeoutExpired:
            return {'error': 'subprocess_timeout'}
        except OSError:
            return {'error': 'unavailable'}
        if process.returncode:
            markers = process.stderr.splitlines()
            if b'RATE_LIMIT' in markers:
                return {'error': 'rate_limited'}
            if b'QUOTA_EXHAUSTED' in markers:
                return {'error': 'quota_exhausted'}
            prefix = b'NIGHTOPS_DIAGNOSTIC:'
            for marker in markers:
                if marker.startswith(prefix):
                    return {'error': diagnostic_category(marker[len(prefix):].decode('ascii', errors='replace'))}
            return {'error': 'unavailable'}
        if len(process.stdout) > MAX_OUTPUT_BYTES:
            return {'error': 'invalid_response'}
        try:
            return _decode(process.stdout.decode('utf-8'))
        except (ValueError, UnicodeError, RecursionError):
            return {'error': 'invalid_response'}

    def __call__(self, task, workspace, execution_id, patch, baseline, result):
        digest = hashlib.sha256(patch).hexdigest()
        bound = {'base_commit': workspace.base_commit, 'execution_id': execution_id, 'patch_digest': digest}
        def pending(reason, category=None):
            value = {'status': 'not_executed', **bound, 'reason': reason}
            if category is not None:
                value['diagnostic_category'] = diagnostic_category(category)
            return value
        try:
            workspace.validate_patch(patch)
            issue = _decode(task.sonar_issue_json)
            if not isinstance(issue, dict) or issue.get('key') != task.issue_id:
                return pending('original issue unavailable')
            files = workspace.inspect_changes()
            if not isinstance(files, list) or not files or len(files) > 100 or any(f not in task.permitted_paths for f in files):
                return pending('invalid changed files')
            # Exclude arbitrary test logs; only structured non-secret evidence is sent.
            fields = ('status', 'command_id', 'image_id', 'snapshot_digest', 'exit_code', 'duration_seconds', 'timed_out', 'cancelled', 'cleanup_ok')
            payload = {'issue': issue, 'diff': patch.decode('utf-8'), 'repair_instructions': task.repair_instructions,
                       'changed_files': files, 'baseline': {k: baseline.get(k) for k in ('status', 'base_commit', 'execution_id', 'image_id', 'snapshot_digest')},
                       'baseline_results': [{k: row.get(k) for k in fields} for row in baseline['results']],
                       'post_repair': {k: result.get(k) for k in fields}}
            if files == ['backend/shift.html']:
                # Only the separately admitted exact CSS declaration: independently
                # prove all other source bytes are unchanged, then send the
                # entire changed line (zero context) and full patch/source hashes.
                target = 'backend/shift.html'
                if (task.permitted_paths != (target,) or not task.require_sonar_reanalysis
                        or task.issue_id != 'AaKJr6N0mly3cZBwKoJb'
                        or issue.get('rule') != 'css:S4649' or issue.get('file') != target or issue.get('line') != 4):
                    return pending('unsupported compact HTML review')
                original, original_sha = workspace.baseline_source(target)
                candidate, candidate_sha = workspace.proposal_source(target)
                declaration = 'em{font-family:Georgia;color:#bcdbff}'
                if (original.count(declaration) != 1 or candidate not in (
                        original.replace(declaration, 'em{font-family:Georgia, serif;color:#bcdbff}', 1),
                        original.replace(declaration, 'em{font-family:Georgia,serif;color:#bcdbff}', 1))
                        or hashlib.sha256(original.encode()).hexdigest() != original_sha
                        or hashlib.sha256(candidate.encode()).hexdigest() != candidate_sha
                        or workspace.generate_patch() != patch):
                    return pending('compact HTML review source mismatch')
                payload.update(diff=''.join(difflib.unified_diff(original.splitlines(keepends=True),
                    candidate.splitlines(keepends=True), 'a/'+target, 'b/'+target, n=0)),
                    full_patch_sha256=digest, baseline_source_sha256=original_sha,
                    candidate_source_sha256=candidate_sha)
                base_rows = payload['baseline_results']
                repeated = ('status', 'image_id', 'snapshot_digest')
                if len(base_rows) != 1 or any(base_rows[0].get(k) != payload['baseline'].get(k) for k in repeated):
                    return pending('compact HTML review baseline mismatch')
                # Keep each binding exactly once; only repeated baseline values
                # are omitted here, never the actual stored Docker evidence.
                for field in repeated:
                    base_rows[0].pop(field)
            _check_values(payload)
            text = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
            _safe_text(text)
            if len(text.encode('utf-8')) > min(MAX_INPUT_BYTES, self.call_tokens - 1536):
                return pending('review input exceeds budget')
        except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            return pending('review input unavailable or unsafe')
        day = self._reserve()
        if day is None:
            return pending('review request limit reached')
        try:
            try:
                response = self.invoke({'model': self.model, 'input': text, 'maxTokens': self.call_tokens, 'timeoutMs': self.timeout * 1000})
            except subprocess.TimeoutExpired:
                response = {'error': 'subprocess_timeout'}
            except Exception:
                response = {'error': 'unavailable'}
            if not isinstance(response, dict):
                response = {'error': 'invalid_response'}
            provider_error = diagnostic_category(response['error']) if response.get('error') else None
            note_error = getattr(self, 'note_provider_error', None)
            if note_error is not None and provider_error:
                note_error(provider_error)
            usage = self._record(day, response.get('usage'))
            if provider_error:
                reason = {'rate_limited': 'rate limited', 'quota_exhausted': 'provider quota exhausted'}
                return pending(reason.get(provider_error, 'review provider unavailable'), provider_error)
            raw = response.get('raw')
            if not isinstance(raw, str) or len(raw.encode('utf-8')) > 4096:
                return pending('invalid review response', 'invalid_response')
            try:
                review = _verdict(_decode(raw))
            except (ValueError, TypeError, RecursionError):
                return pending('invalid review response', 'invalid_response')
            if getattr(self, 'strict_usage', False) and usage is None:
                category = 'usage_limit_exceeded' if valid_usage(response.get('usage')) else 'missing_usage_information'
                return pending('provider usage unavailable or exceeds limit', category)
            workspace.validate_patch(patch)
            if hashlib.sha256(workspace.generate_patch()).hexdigest() != digest:
                return pending('patch changed during review')
            value = {'status': 'passed' if review['verdict'] == 'PASS' else 'failed', **bound,
                     'provider': 'omega', 'model': self.model, 'usage': usage, **review}
            if usage is None:
                value['diagnostic_category'] = 'missing_usage_information'
            return value
        except Exception:
            return pending('review unavailable or invalid')
