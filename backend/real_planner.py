"""At-most-once, free-tier-budgeted planning over locally validated findings."""
import hashlib
import json
import sqlite3
from contextlib import closing

try:
    from .omega_reviewer import _check_values, _decode, diagnostic_category
except ImportError:
    from omega_reviewer import _check_values, _decode, diagnostic_category


class PlanningUnavailable(RuntimeError):
    pass


def plan_findings(database, budget, run_id, candidates):
    if not isinstance(candidates, list) or not 1 <= len(candidates) <= 10:
        raise ValueError('One to ten validated findings are required')
    _check_values(candidates)
    payload = json.dumps({'candidates': candidates}, ensure_ascii=True, separators=(',', ':'))
    if len(payload.encode('utf-8')) > budget.call_tokens - 1536:
        raise ValueError('Finding context exceeds the planning budget')
    digest = hashlib.sha256(payload.encode('utf-8')).hexdigest()
    with closing(sqlite3.connect(database, timeout=30, isolation_level=None)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS plans (run_id TEXT PRIMARY KEY, input_digest TEXT NOT NULL, status TEXT NOT NULL, result TEXT)')
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT input_digest,status,result FROM plans WHERE run_id=?', (run_id,)).fetchone()
        if row:
            db.commit()
            if row[0] == digest and row[1] == 'completed':
                return json.loads(row[2])
            raise PlanningUnavailable('Planning was already attempted or its inputs changed; start a new investigation')
        db.execute("INSERT INTO plans VALUES (?, ?, 'pending', NULL)", (run_id, digest))
        db.commit()
    day = budget._reserve(preserve_review=True)
    if day is None:
        raise PlanningUnavailable('Free-tier budget is unavailable; the attempt will not be replayed')
    try:
        response = budget.invoke({'model': budget.model, 'input': payload, 'role': 'planning',
                                  'maxTokens': budget.call_tokens, 'timeoutMs': budget.timeout * 1000})
    except Exception:
        response = {'error': 'unavailable'}
    if not isinstance(response, dict):
        response = {'error': 'invalid_response'}
    error = diagnostic_category(response.get('error')) if response.get('error') else None
    if error:
        budget.note_provider_error(error)
    usage = budget._record(day, response.get('usage'))
    if error or usage is None:
        raise PlanningUnavailable('Planning provider or usage unavailable; the attempt will not be replayed')
    try:
        raw = response.get('raw')
        if not isinstance(raw, str) or len(raw.encode('utf-8')) > 4096:
            raise ValueError('Invalid response')
        result = _decode(raw)
        if (not isinstance(result, dict) or set(result) != {'indices', 'summary'}
                or not isinstance(result['summary'], str) or not result['summary'].strip()
                or len(result['summary']) > 1000 or not isinstance(result['indices'], list)
                or len(result['indices']) > len(candidates)
                or any(type(i) is not int or not 0 <= i < len(candidates) for i in result['indices'])
                or len(set(result['indices'])) != len(result['indices'])):
            raise ValueError('Invalid response')
        _check_values(result)
        plan = {'summary': result['summary'], 'issue_ids': [candidates[i]['issue_id'] for i in result['indices']],
                'base_commit': candidates[0]['base_commit'], 'model': budget.model, 'usage': usage}
    except (ValueError, TypeError, KeyError, RecursionError):
        raise PlanningUnavailable('Invalid planning response; the attempt will not be replayed') from None
    with closing(sqlite3.connect(database, timeout=30)) as db, db:
        changed = db.execute("UPDATE plans SET status='completed',result=? WHERE run_id=? AND input_digest=? AND status='pending'",
                             (json.dumps(plan), run_id, digest)).rowcount
        if changed != 1:
            raise PlanningUnavailable('Planning checkpoint changed')
    return plan
