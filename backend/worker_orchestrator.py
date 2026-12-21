"""Offline, durable orchestration; a worktree is not an execution sandbox.

No production process launcher is provided. Recovery must only be invoked after
all executors from the previous orchestrator have been stopped externally.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

try:
    from .tirion_worker import RepairTask, WorkerDisabledError
    from .repair_workspace import RepairWorkspace
    from .patch_verifier import DisabledVerifier, baseline_satisfied, checks, is_approved
except ImportError:
    from tirion_worker import RepairTask, WorkerDisabledError
    from repair_workspace import RepairWorkspace
    from patch_verifier import DisabledVerifier, baseline_satisfied, checks, is_approved


STATES = frozenset({"queued", "preparing", "running", "verifying", "awaiting_review", "awaiting_reanalysis", "awaiting_approval",
                    "completed", "failed", "cancelled", "interrupted"})
TRANSITIONS = {
    "queued": {"preparing", "cancelled"},
    "preparing": {"running", "failed", "cancelled", "interrupted"},
    "running": {"verifying", "failed", "cancelled", "interrupted"},
    "verifying": {"awaiting_review", "awaiting_reanalysis", "awaiting_approval", "failed", "cancelled", "interrupted"},
    "awaiting_review": {"verifying", "cancelled"},
    "awaiting_reanalysis": {"verifying", "cancelled"},
    "awaiting_approval": {"completed", "failed", "cancelled"},
    "interrupted": {"queued", "cancelled"},
    "failed": {"queued"},
    "completed": set(),
    "cancelled": set(),
}


class StateConflict(RuntimeError):
    """A job changed concurrently or a transition is not permitted."""


class WorkerExecutor(Protocol):
    def execute(self, task: RepairTask, workspace: RepairWorkspace, execution_id: str) -> None:
        """Perform work synchronously; raise on failure. Never assume a worktree is isolation."""

    def cancel(self, execution_id: str) -> None:
        """Signal cancellation; returning does not imply that execution has stopped."""


class DisabledExecutor:
    def execute(self, task: RepairTask, workspace: RepairWorkspace, execution_id: str) -> None:
        raise WorkerDisabledError("Tirion execution is disabled pending operational isolation")

    def cancel(self, execution_id: str) -> None:
        pass


def build_tirion_command(prompt: str, *, executable: str = "tirion") -> list[str]:
    """Build arguments only. Deliberately omit unverified flag values and modes."""
    if not isinstance(prompt, str) or not prompt.strip() or not isinstance(executable, str) or not executable:
        raise ValueError("A prompt and executable are required")
    return [executable, "--prompt", prompt]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _task(data):
    return RepairTask(data['issue_id'], tuple(data['permitted_paths']), data['repair_instructions'],
                      tuple(data['verification_criteria']), tuple(data.get('executable_checks', ())),
                      data.get('require_sonar_reanalysis', False), data.get('sonar_issue_json', ''))


def _outcome(value, task, base, execution_id, digest):
    """Classify only bound, valid test evidence as pending; never infer approval."""
    if is_approved(value, task, base, execution_id, digest):
        return 'awaiting_approval'
    if not isinstance(value, dict):
        return 'failed'
    pending = (None, 'not_executed', 'pending')
    review = value.get('review')
    sonar = value.get('sonar_reanalysis')
    review_pending = review is None or isinstance(review, dict) and review.get('status') in pending
    sonar_pending = task.require_sonar_reanalysis and (sonar is None or isinstance(sonar, dict) and sonar.get('status') in pending)
    candidate = dict(value)
    if review_pending:
        candidate['review'] = {'status': 'passed', 'base_commit': base,
                               'execution_id': execution_id, 'patch_digest': digest}
    if sonar_pending:
        candidate['sonar_reanalysis'] = {'status': 'passed', 'issue_id': task.issue_id,
            'base_commit': base, 'execution_id': execution_id, 'patch_digest': digest}
    if (review_pending or sonar_pending) and is_approved(candidate, task, base, execution_id, digest):
        return 'awaiting_review' if review_pending else 'awaiting_reanalysis'
    # Only an explicitly failed repair test is actionable, not missing evidence,
    # timeouts, reviewer decisions, stale bindings, or infrastructure failures.
    rows = value.get('results')
    baseline = value.get('baseline')
    if (value.get('status') == 'failed' and value.get('base_commit') == base
            and value.get('execution_id') == execution_id and value.get('patch_digest') == digest
            and value.get('criteria') == list(checks(task))
            and baseline_satisfied(baseline, task, base, execution_id)
            and isinstance(rows, list) and len(rows) == len(checks(task)) and rows
            and all(isinstance(row, dict) and row.get('criterion') == criterion
                    and row.get('status') in ('passed', 'failed')
                    for row, criterion in zip(rows, checks(task)))
            and any(row['status'] == 'failed' for row in rows)):
        if value.get('provider') != 'docker' or all(
                row.get('status') != 'failed' or (type(row.get('exit_code')) is int
                and row['exit_code'] != 0 and row.get('timed_out') is False
                and row.get('cancelled') is False and row.get('cleanup_ok') is True
                and row.get('command_id') == 'backend_pytest'
                and row.get('image_id') == baseline.get('image_id')
                and isinstance(row.get('snapshot_digest'), str)
                and len(row['snapshot_digest']) == 64)
                for row in rows):
            return 'correctable'
    return 'failed'


class WorkerOrchestrator:
    """SQLite-backed job lifecycle with injected workspace and executor factories.

    Cancellation prevents subsequent transitions, but cannot terminate an executor
    already running. An executor must enforce its own process-tree cancellation.
    Failed and interrupted jobs require an explicit retry, with a fresh workspace.
    Workspace cleanup is intentionally left to an operator after review.
    """

    def __init__(self, database: str | Path, workspace_factory, executor: WorkerExecutor | None = None,
                 *, max_attempts: int = 3, workspace_recover=None, verifier=None):
        if type(max_attempts) is not int or not 1 <= max_attempts <= 3:
            raise ValueError("max_attempts must be between 1 and 3")
        self.database = str(database)
        if self.database == ":memory:":
            raise ValueError("A durable database file is required")
        self.workspace_factory = workspace_factory
        self.workspace_recover = workspace_recover
        self.executor = executor if executor is not None else DisabledExecutor()
        self.verifier = verifier if verifier is not None else DisabledVerifier()
        self.max_attempts = max_attempts
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS worker_jobs (
                    id TEXT PRIMARY KEY, task TEXT NOT NULL, state TEXT NOT NULL,
                    execution_id TEXT UNIQUE, attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL, workspace_directory TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS worker_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
                    at TEXT NOT NULL, event TEXT NOT NULL, details TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES worker_jobs(id)
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {row['name'] for row in db.execute('PRAGMA table_info(worker_jobs)')}
            for name, kind in (("patch_digest", "TEXT"), ("base_commit", "TEXT"),
                               ("verification_evidence", "TEXT"), ("active", "INTEGER NOT NULL DEFAULT 0"),
                               ("run_id", "TEXT")):
                if name not in columns:
                    db.execute(f'ALTER TABLE worker_jobs ADD COLUMN {name} {kind}')
            db.commit()

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.database, timeout=30, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db
        finally:
            db.close()

    @staticmethod
    def _event(db, job_id, event, details):
        db.execute("INSERT INTO worker_events(job_id, at, event, details) VALUES (?, ?, ?, ?)",
                   (job_id, _now(), event, json.dumps(details, sort_keys=True)))

    def submit(self, task: RepairTask, *, run_id: str | None = None) -> str:
        if not isinstance(task, RepairTask):
            raise TypeError("task must be a RepairTask")
        job_id, now = uuid.uuid4().hex, _now()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO worker_jobs(id, task, state, execution_id, attempts, max_attempts, workspace_directory, created_at, updated_at) VALUES (?, ?, 'queued', NULL, 0, ?, NULL, ?, ?)",
                       (job_id, json.dumps(asdict(task)), self.max_attempts, now, now))
            db.execute('UPDATE worker_jobs SET run_id=? WHERE id=?', (run_id, job_id))
            self._event(db, job_id, "submitted", {"state": "queued"})
            db.commit()
        return job_id

    def get(self, job_id: str) -> dict:
        with self._connect() as db:
            row = db.execute("SELECT * FROM worker_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return dict(row)

    def list_jobs(self) -> list[dict]:
        with self._connect() as db:
            return [dict(row) for row in db.execute('SELECT * FROM worker_jobs ORDER BY rowid DESC')]

    def events(self, job_id: str) -> list[dict]:
        self.get(job_id)
        with self._connect() as db:
            rows = db.execute("SELECT * FROM worker_events WHERE job_id = ? ORDER BY sequence", (job_id,)).fetchall()
        return [{**dict(row), "details": json.loads(row["details"])} for row in rows]

    def _transition(self, job_id: str, expected: str, target: str, *, execution_id=None,
                    workspace_directory=None):
        if target not in TRANSITIONS.get(expected, set()):
            raise StateConflict("Invalid state transition")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM worker_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if row["state"] != expected or (execution_id is not None and row["execution_id"] != execution_id):
                raise StateConflict("Job state or execution changed")
            if target == "queued" and row["active"]:
                raise StateConflict("Previous execution is not confirmed stopped")
            if target == "queued" and row["attempts"] >= row["max_attempts"]:
                raise StateConflict("Retry limit reached")
            new_execution = uuid.uuid4().hex if target == "preparing" else row["execution_id"]
            attempts = row["attempts"] + (target == "preparing")
            directory = workspace_directory if workspace_directory is not None else row["workspace_directory"]
            if target == "queued":
                directory = None
            db.execute("UPDATE worker_jobs SET state=?, execution_id=?, attempts=?, workspace_directory=?, updated_at=?, active=CASE WHEN ?='preparing' THEN 1 ELSE active END, patch_digest=CASE WHEN ?='queued' THEN NULL ELSE patch_digest END, base_commit=CASE WHEN ?='queued' THEN NULL ELSE base_commit END, verification_evidence=CASE WHEN ?='queued' THEN NULL ELSE verification_evidence END WHERE id=?",
                       (target, new_execution, attempts, directory, _now(), target, target, target, target, job_id))
            self._event(db, job_id, "transition", {"from": expected, "to": target,
                                                     "execution_id": new_execution, "attempt": attempts})
            db.commit()
        return new_execution

    def cancel(self, job_id: str):
        job = self.get(job_id)
        self._transition(job_id, job["state"], "cancelled")
        if job['active'] and job['execution_id']:
            try:
                self.executor.cancel(job['execution_id'])
            finally:
                cancel_verification = getattr(self.verifier, 'cancel', None)
                if cancel_verification is not None:
                    cancel_verification(job['execution_id'])

    def retry(self, job_id: str):
        state = self.get(job_id)["state"]
        self._transition(job_id, state, "queued")

    def resume_verification(self, job_id: str):
        """Resume only external checks using a trusted injected verifier, never the executor."""
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            job = db.execute('SELECT * FROM worker_jobs WHERE id=?', (job_id,)).fetchone()
            if job is None:
                raise KeyError(job_id)
            if job['state'] not in ('awaiting_review', 'awaiting_reanalysis') or job['active']:
                raise StateConflict('Verification is not resumable')
            if self.workspace_recover is None or not callable(getattr(self.verifier, 'resume', None)):
                raise StateConflict('Verification resumption unavailable')
            execution_id, old_state = job['execution_id'], job['state']
            db.execute("UPDATE worker_jobs SET state='verifying', active=1, updated_at=? WHERE id=?",
                       (_now(), job_id))
            self._event(db, job_id, 'transition', {'from': old_state, 'to': 'verifying',
                                                   'execution_id': execution_id, 'attempt': job['attempts']})
            db.commit()
        try:
            task = _task(json.loads(job['task']))
            previous = json.loads(job['verification_evidence'])
            base, digest = job['base_commit'], job['patch_digest']
            if _outcome(previous, task, base, execution_id, digest) != old_state:
                raise StateConflict('Pending evidence is invalid')
            workspace = self.workspace_recover(job['workspace_directory'])
            if workspace.base_commit != base:
                raise StateConflict('Workspace base changed')
            patch = workspace.generate_patch()
            workspace.validate_patch(patch)
            if hashlib.sha256(patch).hexdigest() != digest:
                raise StateConflict('Verified patch changed')
            updates = self.verifier.resume(task, workspace, execution_id, patch,
                                           json.loads(json.dumps(previous)))
            if not isinstance(updates, dict) or set(updates) - {'review', 'sonar_reanalysis'}:
                raise ValueError('Invalid external verification update')
            result = dict(previous)
            for key, update in updates.items():
                old = previous.get(key)
                if isinstance(old, dict) and old.get('status') not in (None, 'pending', 'not_executed'):
                    raise ValueError('Completed evidence cannot be replaced')
                result[key] = update
            workspace.validate_patch(patch)
            if workspace.base_commit != base or hashlib.sha256(workspace.generate_patch()).hexdigest() != digest:
                raise StateConflict('Verified patch changed during verification')
            serialized = json.dumps(result, sort_keys=True)
            if len(serialized.encode('utf-8')) > 65536:
                raise ValueError('Verification evidence exceeds limit')
            outcome = _outcome(result, task, base, execution_id, digest)
            if outcome == 'correctable':
                outcome = 'failed'
            with self._connect() as db:
                db.execute('BEGIN IMMEDIATE')
                changed = db.execute("UPDATE worker_jobs SET verification_evidence=?, state=?, updated_at=? "
                    "WHERE id=? AND state='verifying' AND execution_id=? AND active=1 AND patch_digest=?",
                    (serialized, outcome, _now(), job_id, execution_id, digest)).rowcount
                if changed != 1:
                    raise StateConflict('Verification checkpoint changed')
                self._event(db, job_id, 'verification_resumed', {'execution_id': execution_id, 'evidence': result})
                self._event(db, job_id, 'transition', {'from': 'verifying', 'to': outcome,
                                                       'execution_id': execution_id, 'attempt': job['attempts']})
                db.commit()
        except Exception:
            try:
                self._transition(job_id, 'verifying', 'failed', execution_id=execution_id)
            except StateConflict:
                pass
            raise
        finally:
            with self._connect() as db:
                db.execute('UPDATE worker_jobs SET active=0 WHERE id=? AND execution_id=?', (job_id, execution_id))

    def _verified_patch(self, job, digest, execution_id):
        if (job['execution_id'] != execution_id or job['patch_digest'] != digest or
                not digest or not job['base_commit'] or not job['verification_evidence']):
            raise StateConflict('Approval does not match verified execution and patch')
        try:
            task = _task(json.loads(job['task']))
            evidence = json.loads(job['verification_evidence'])
        except (ValueError, TypeError, KeyError):
            raise StateConflict('Invalid verification evidence')
        if not is_approved(evidence, task, job['base_commit'], execution_id, digest):
            raise StateConflict('Verification criteria or review not satisfied')
        if self.workspace_recover is None or not job['workspace_directory']:
            raise StateConflict('Workspace recovery unavailable')
        workspace = self.workspace_recover(job['workspace_directory'])
        if workspace.base_commit != job['base_commit']:
            raise StateConflict('Workspace base changed')
        patch = workspace.generate_patch()
        workspace.validate_patch(patch)
        if hashlib.sha256(patch).hexdigest() != digest:
            raise StateConflict('Verified patch changed')
        return patch

    def approve(self, job_id: str, digest: str, execution_id: str):
        job = self.get(job_id)
        if job['state'] != 'awaiting_approval':
            raise StateConflict('Job is not awaiting approval')
        self._verified_patch(job, digest, execution_id)
        self._transition(job_id, 'awaiting_approval', 'completed', execution_id=execution_id)

    def reject(self, job_id: str):
        self._transition(job_id, 'awaiting_approval', 'failed')

    def delivery(self, job_id: str):
        job = self.get(job_id)
        if job['state'] != 'completed':
            raise StateConflict('Patch has not been approved')
        return self._verified_patch(job, job['patch_digest'], job['execution_id'])

    def recover_interrupted(self):
        """Mark only checkpoints known inactive interrupted; never replay active work.

        A crash leaves active markers set. They intentionally require separate,
        externally verified reconciliation and are not cleared by this method.
        """
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT id, state, execution_id FROM worker_jobs WHERE state IN ('preparing','running','verifying') AND active=0").fetchall()
            for row in rows:
                db.execute("UPDATE worker_jobs SET state='interrupted', updated_at=? WHERE id=?", (_now(), row["id"]))
                self._event(db, row["id"], "transition", {"from": row["state"], "to": "interrupted",
                                                          "execution_id": row["execution_id"]})
            db.commit()
        return len(rows)

    def dispatch(self, job_id: str):
        """Claim exactly once, prepare, execute and validate a patch for approval."""
        execution_id = self._transition(job_id, "queued", "preparing")
        state = "preparing"
        try:
            job = self.get(job_id)
            task = _task(json.loads(job['task']))
            workspace = self.workspace_factory(task)
            workspace.create_workspace()
            base = workspace.base_commit
            if not isinstance(base, str) or not base:
                raise ValueError('Workspace base commit missing')
            baseline = self.verifier.baseline(task, workspace, execution_id)
            with self._connect() as db:
                db.execute('BEGIN IMMEDIATE')
                checkpoint = json.dumps({'status': 'not_executed', 'baseline': baseline}, sort_keys=True)
                if len(checkpoint.encode('utf-8')) > 65536:
                    checkpoint = json.dumps({'status': 'failed', 'reason': 'baseline evidence exceeds limit'})
                    baseline = None
                changed = db.execute("UPDATE worker_jobs SET base_commit=?, workspace_directory=?, verification_evidence=? WHERE id=? AND state='preparing' AND execution_id=?",
                                     (base, str(workspace.directory), checkpoint, job_id, execution_id)).rowcount
                if changed != 1:
                    raise StateConflict('Baseline checkpoint changed')
                self._event(db, job_id, 'verification_baseline', {'execution_id': execution_id, 'base_commit': base, 'evidence': baseline})
                db.commit()
            if not baseline_satisfied(baseline, task, base, execution_id):
                self._transition(job_id, state, 'failed', execution_id=execution_id)
                return
            self._transition(job_id, state, "running", execution_id=execution_id,
                             workspace_directory=str(workspace.directory))
            state = "running"
            correction_task = task
            previous_checks = sum(event['event'] == 'verification_checkpoint' for event in self.events(job_id))
            for correction in range(max(0, 3 - previous_checks)):
                current = self.get(job_id)
                if current['state'] != state or current['execution_id'] != execution_id:
                    raise StateConflict('Execution no longer active')
                self.executor.execute(correction_task, workspace, execution_id)
                if correction == 0:
                    self._transition(job_id, state, "verifying", execution_id=execution_id)
                    state = "verifying"
                patch = workspace.generate_patch()
                workspace.validate_patch(patch)
                digest = hashlib.sha256(patch).hexdigest()
                if workspace.base_commit != base:
                    raise ValueError('Workspace base changed')
                result = self.verifier.verify(task, workspace, execution_id, patch, baseline)
                serialized = json.dumps(result, sort_keys=True)
                if len(serialized.encode('utf-8')) > 65536:
                    result = {'status': 'failed', 'reason': 'verification evidence exceeds limit',
                              'review': {'status': 'not_executed'}}
                    serialized = json.dumps(result, sort_keys=True)
                with self._connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    changed = db.execute("UPDATE worker_jobs SET patch_digest=?, base_commit=?, verification_evidence=? WHERE id=? AND state='verifying' AND execution_id=?",
                                         (digest, base, serialized, job_id, execution_id)).rowcount
                    if changed != 1:
                        raise StateConflict('Verification checkpoint changed')
                    self._event(db, job_id, 'verification_checkpoint', {'attempt': previous_checks + correction + 1, 'execution_id': execution_id, 'evidence': result})
                    db.commit()
                outcome = _outcome(result, task, base, execution_id, digest)
                if outcome != 'correctable':
                    self._transition(job_id, state, outcome, execution_id=execution_id)
                    break
                feedback = serialized[:3000]
                correction_task = RepairTask(task.issue_id, task.permitted_paths,
                    (task.repair_instructions[:900] + '\nVerification failure evidence: ' + feedback)[:4096],
                    task.verification_criteria, task.executable_checks, task.require_sonar_reanalysis,
                    task.sonar_issue_json)
            else:
                self._transition(job_id, state, 'failed', execution_id=execution_id)
        except StateConflict:
            raise
        except Exception:
            try:
                self._transition(job_id, state, "failed", execution_id=execution_id)
            except StateConflict:
                pass  # Cancellation or recovery won the race; do not overwrite it.
            raise
        finally:
            with self._connect() as db:
                db.execute('UPDATE worker_jobs SET active=0 WHERE id=? AND execution_id=?', (job_id, execution_id))
