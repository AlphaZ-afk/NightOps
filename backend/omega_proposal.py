"""Opt-in Omega proposal transport with durable at-most-once call reservations."""
import hashlib
import json
import sqlite3
import subprocess
from contextlib import closing

try:
    from .omega_reviewer import OmegaReviewer, _check_values, _decode, _safe_text, diagnostic_category, valid_usage
    from .tirion_proposal import FIELDS
    from .tirion_worker import WorkerDisabledError
except ImportError:
    from omega_reviewer import OmegaReviewer, _check_values, _decode, _safe_text, diagnostic_category, valid_usage
    from tirion_proposal import FIELDS
    from tirion_worker import WorkerDisabledError


class OmegaProposalTransport:
    """Uses the reviewer's Groq-only configuration and shared daily token budget.

    An in-flight or failed call is never replayed: a crash can leave an unknown
    outcome requiring operator reconciliation, rather than a duplicate call.
    """
    def __init__(self, database, budget, *, preserve_review=False):
        if type(preserve_review) is not bool:
            raise ValueError('Invalid review reservation policy')
        self.preserve_review = preserve_review
        self.database = str(database)
        self.diagnostic_database = self.database + '.diagnostics.sqlite'
        self.budget = budget
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS omega_proposals (call_key TEXT PRIMARY KEY, status TEXT NOT NULL, response TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
        # Keep diagnostics separate: existing checkpoint databases need no migration.
        with closing(sqlite3.connect(self.diagnostic_database)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS proposal_diagnostics (call_key TEXT PRIMARY KEY, execution_id TEXT NOT NULL, category TEXT)')

    def _diagnostic(self, key, category):
        with closing(sqlite3.connect(self.diagnostic_database)) as db, db:
            db.execute('UPDATE proposal_diagnostics SET category=? WHERE call_key=?',
                       (diagnostic_category(category), key))

    def note_invalid_response(self, request):
        key = hashlib.sha256((request['execution_id'] + '\0' + request['prompt']).encode('utf-8')).hexdigest()
        self._diagnostic(key, 'invalid_response')

    def note_no_change_response(self, request):
        key = hashlib.sha256((request['execution_id'] + '\0' + request['prompt']).encode('utf-8')).hexdigest()
        self._diagnostic(key, 'no_change_proposal')

    def diagnostics(self, execution_id):
        """Return categories only, never stored model output or prompt data."""
        with closing(sqlite3.connect(self.diagnostic_database)) as db:
            db.execute('ATTACH DATABASE ? AS checkpoints', (self.database,))
            rows = db.execute('SELECT p.status,d.category FROM proposal_diagnostics d LEFT JOIN checkpoints.omega_proposals p ON p.call_key=d.call_key WHERE d.execution_id=? ORDER BY d.rowid', (execution_id,)).fetchall()
            legacy = db.execute("SELECT COUNT(*) FROM checkpoints.omega_proposals p LEFT JOIN proposal_diagnostics d ON d.call_key=p.call_key WHERE d.call_key IS NULL AND p.status='pending'").fetchone()[0]
        return {'calls': [{'status': status if status in ('pending', 'completed') else 'unknown',
                           'category': diagnostic_category(category) if category else None}
                          for status, category in rows],
                'legacy_pending_without_execution_id': legacy}

    @classmethod
    def from_environment(cls, database, budget_database):
        return cls(database, OmegaReviewer.from_environment(budget_database))

    def cancel(self, execution_id):
        # The calling executor owns the cancellation event; an in-flight provider
        # subprocess has its own timeout and cannot currently be interrupted here.
        pass

    def propose(self, request, *, timeout, cancellation_event):
        if cancellation_event.is_set():
            raise WorkerDisabledError('Proposal cancelled')
        prompt = request['prompt']
        if not isinstance(prompt, str) or len(prompt.encode('utf-8')) > self.budget.call_tokens - 1536:
            raise ValueError('Proposal exceeds call budget')
        _safe_text(prompt)
        key = hashlib.sha256((request['execution_id'] + '\0' + prompt).encode('utf-8')).hexdigest()
        with closing(sqlite3.connect(self.database, timeout=30, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT status,response FROM omega_proposals WHERE call_key=?', (key,)).fetchone()
            if row:
                db.commit()
                if row[0] == 'completed':
                    return row[1].encode('utf-8')
                raise WorkerDisabledError('Proposal call outcome requires reconciliation')
            db.execute("INSERT INTO omega_proposals(call_key,status) VALUES (?, 'pending')", (key,))
            db.commit()
        # A crash between these writes leaves an unassociated pending checkpoint,
        # which remains non-retryable and is reported as a legacy/unknown call.
        with closing(sqlite3.connect(self.diagnostic_database)) as db, db:
            db.execute('INSERT INTO proposal_diagnostics(call_key,execution_id) VALUES (?, ?)',
                       (key, request['execution_id']))
        day = self.budget._reserve(preserve_review=True) if self.preserve_review else self.budget._reserve()
        if day is None:
            self._diagnostic(key, 'budget_unavailable')
            raise WorkerDisabledError('Proposal request limit reached')
        try:
            response = self.budget.invoke({'model': self.budget.model, 'input': prompt, 'role': 'proposal',
                                           'maxTokens': self.budget.call_tokens,
                                           'timeoutMs': min(timeout, self.budget.timeout) * 1000})
        except subprocess.TimeoutExpired:
            response = {'error': 'subprocess_timeout'}
        except Exception:
            response = {'error': 'unavailable'}
        if not isinstance(response, dict):
            response = {'error': 'invalid_response'}
        provider_error = diagnostic_category(response['error']) if response.get('error') else None
        if provider_error:
            self._diagnostic(key, provider_error)
        note_error = getattr(self.budget, 'note_provider_error', None)
        if note_error is not None and provider_error:
            note_error(provider_error)
        usage = self.budget._record(day, response.get('usage'))
        if provider_error:
            raise WorkerDisabledError('Proposal provider unavailable')
        if cancellation_event.is_set():
            self._diagnostic(key, 'cancelled')
            raise WorkerDisabledError('Proposal cancelled')
        raw = response.get('raw')
        try:
            if not isinstance(raw, str) or len(raw.encode('utf-8')) > 4096:
                raise ValueError('Invalid proposal response')
            proposal = _decode(raw)
            if (not isinstance(proposal, dict) or set(proposal) != set(FIELDS)
                    or any(not isinstance(proposal[field], str) for field in FIELDS)):
                raise ValueError('Invalid proposal response')
            _check_values(proposal)
        except (ValueError, TypeError, RecursionError):
            self._diagnostic(key, 'invalid_response')
            raise ValueError('Invalid proposal response') from None
        if getattr(self.budget, 'strict_usage', False) and usage is None:
            self._diagnostic(key, 'usage_limit_exceeded' if valid_usage(response.get('usage')) else 'missing_usage_information')
            raise WorkerDisabledError('Proposal usage unavailable or exceeds limit')
        envelope = json.dumps({'schema_version': 1, 'exit_code': 0, 'exit_classification': 'success',
                               'outcome': {'status': 'completed'}, 'structured_output': proposal},
                              ensure_ascii=True, separators=(',', ':'))
        with closing(sqlite3.connect(self.database)) as db, db:
            changed = db.execute("UPDATE omega_proposals SET status='completed',response=?,updated_at=CURRENT_TIMESTAMP WHERE call_key=? AND status='pending'", (envelope, key)).rowcount
            if changed != 1:
                raise WorkerDisabledError('Proposal checkpoint changed')
        if not valid_usage(response.get('usage')):
            self._diagnostic(key, 'missing_usage_information')
        return envelope.encode('utf-8')
