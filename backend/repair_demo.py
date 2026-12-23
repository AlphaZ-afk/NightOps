"""Explicit local repair demonstration; Docker checks are real in both modes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR

try:
    from .docker_runner import DockerTestRunner
    from .omega_proposal import OmegaProposalTransport
    from .omega_reviewer import OmegaReviewer, _check_values, usage_total
    from .sonar_client import SonarClient
    from .patch_verifier import DockerPatchVerifier
    from .repair_workspace import RepairWorkspace
    from .repair_reports import render_morning_report
    from .tirion_proposal import TirionProposalExecutor
    from .tirion_worker import RepairTask
    from .worker_orchestrator import WorkerOrchestrator, failure_diagnostic
    from .windows_execution import filesystem_path, private_execution_directory, validate_execution_directory
except ImportError:
    from docker_runner import DockerTestRunner
    from omega_proposal import OmegaProposalTransport
    from omega_reviewer import OmegaReviewer, _check_values, usage_total
    from sonar_client import SonarClient
    from patch_verifier import DockerPatchVerifier
    from repair_workspace import RepairWorkspace
    from repair_reports import render_morning_report
    from tirion_proposal import TirionProposalExecutor
    from tirion_worker import RepairTask
    from worker_orchestrator import WorkerOrchestrator, failure_diagnostic
    from windows_execution import filesystem_path, private_execution_directory, validate_execution_directory

SOURCE = b'def eligible(flag):\n    if flag == True:\n        return True\n    return False\n'
TEST = b'''import pytest\nfrom core import eligible\n\n@pytest.mark.parametrize("flag,expected", [\n    (True, True), (False, False), (None, False), (0, False),\n    (1, True), (2, False), ("", False), ("text", False),\n], ids=["bool_true", "bool_false", "none", "zero", "one", "two", "empty_string", "nonempty_string"])\ndef test_eligible(flag, expected):\n    value = eligible(flag)\n    assert type(value) is bool\n    assert value is expected\n'''
FILES = ['backend/core.py', 'backend/test_core.py']
FINDING = {'key': 'demo:python:S1125', 'rule': 'python:S1125', 'severity': 'MINOR',
           'type': 'CODE_SMELL', 'file': 'backend/core.py', 'line': 2,
           'message': 'Remove the unnecessary Boolean literal comparison.'}


def git(repo, *args):
    allowed = {'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP'}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update(GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
    result = subprocess.run(['git', '-c', 'core.hooksPath=' + os.devnull, '-c', 'core.fsmonitor=false', '-c', 'core.longpaths=true',
                             '-C', str(repo), *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=30, check=False, env=env)
    if result.returncode:
        raise RuntimeError('Synthetic fixture Git operation failed')
    return result.stdout.decode('ascii').strip()


def write_json(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True), encoding='utf-8')
    os.replace(temporary, path)


class DemoBudget(OmegaReviewer):
    """Atomically reserve shared token and estimated monetary budgets per UTC day."""
    def _reserve(self, *, preserve_review=False):
        try:
            cost = Decimal(os.environ['NIGHTOPS_COST_BUDGET_USD'])
            rates = [Decimal(os.environ[key]) for key in
                     ('NIGHTOPS_INPUT_USD_PER_MILLION', 'NIGHTOPS_OUTPUT_USD_PER_MILLION')]
            if not all(value.is_finite() and 0 < value <= 1000000 for value in [cost, *rates]):
                raise ValueError('Invalid monetary budget')
            limit = int((cost * 1000000000).to_integral_value(rounding=ROUND_FLOOR))
            reserve = int((Decimal(self.call_tokens) * max(rates) * 1000).to_integral_value(rounding=ROUND_CEILING))
        except (KeyError, InvalidOperation, ValueError):
            raise ValueError('Positive cost budget and token rates are required') from None
        day = datetime.now(timezone.utc).date().isoformat()
        with closing(sqlite3.connect(self.database, timeout=30, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS demo_cost_budget (day TEXT PRIMARY KEY, reserved_nano INTEGER NOT NULL)')
            db.execute('INSERT OR IGNORE INTO reviewer_budget VALUES (?, 0, 0, 0, 0, 0)', (day,))
            db.execute('INSERT OR IGNORE INTO demo_cost_budget VALUES (?, 0)', (day,))
            tokens = db.execute('SELECT requests,reserved_tokens FROM reviewer_budget WHERE day=?', (day,)).fetchone()
            money = db.execute('SELECT reserved_nano FROM demo_cost_budget WHERE day=?', (day,)).fetchone()[0]
            slots = 1 + int(preserve_review)
            if tokens[0] + slots > self.max_requests or tokens[1] + slots * self.call_tokens > self.daily_tokens or money + slots * reserve > limit:
                db.rollback()
                return None
            db.execute('UPDATE reviewer_budget SET requests=requests+1,reserved_tokens=reserved_tokens+? WHERE day=?',
                       (self.call_tokens, day))
            db.execute('UPDATE demo_cost_budget SET reserved_nano=reserved_nano+? WHERE day=?', (reserve, day))
            db.commit()
        return day


class FreeTierDemoBudget(OmegaReviewer):
    """Pinned Groq-only call limits, without a monetary billing assumption."""
    strict_usage = True
    def __init__(self, database, **kwargs):
        if os.getenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED') != '1':
            raise ValueError('Explicit free-tier account confirmation is required')
        super().__init__(database, **kwargs)
        if self.max_requests > 10 or self.daily_tokens > 40000 or self.call_tokens > 4096:
            raise ValueError('Free-tier request or token limit exceeds the hard cap')
        with closing(sqlite3.connect(self.database, timeout=30, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS free_tier_policy (id INTEGER PRIMARY KEY CHECK(id=1), model TEXT NOT NULL, max_requests INTEGER NOT NULL, daily_tokens INTEGER NOT NULL, call_tokens INTEGER NOT NULL, in_flight INTEGER NOT NULL DEFAULT 0, stop_reason TEXT)')
            db.execute('INSERT OR IGNORE INTO free_tier_policy(id,model,max_requests,daily_tokens,call_tokens) VALUES (1,?,?,?,?)',
                       (self.model, self.max_requests, self.daily_tokens, self.call_tokens))
            policy = db.execute('SELECT model,max_requests,daily_tokens,call_tokens FROM free_tier_policy WHERE id=1').fetchone()
            if tuple(policy) != (self.model, self.max_requests, self.daily_tokens, self.call_tokens):
                db.rollback()
                raise ValueError('Free-tier model and limits cannot change for an existing demo')
            db.commit()

    def _reserve(self, *, preserve_review=False):
        return self._reserve_tokens(self.call_tokens, preserve_review=preserve_review)

    def reserve_tirion(self):
        # One explicitly bounded larger reservation, same UTC daily ledger.
        return self._reserve_tokens(24576, preserve_review=True)

    def _reserve_tokens(self, amount, *, preserve_review):
        day = datetime.now(timezone.utc).date().isoformat()
        with closing(sqlite3.connect(self.database, timeout=30, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            in_flight, stopped = db.execute('SELECT in_flight,stop_reason FROM free_tier_policy WHERE id=1').fetchone()
            if in_flight or stopped:
                db.rollback()
                return None
            db.execute('INSERT OR IGNORE INTO reviewer_budget VALUES (?, 0, 0, 0, 0, 0)', (day,))
            requests, tokens = db.execute('SELECT requests,reserved_tokens FROM reviewer_budget WHERE day=?', (day,)).fetchone()
            slots = 1 + int(preserve_review)
            if requests + slots > self.max_requests or tokens + amount + int(preserve_review) * self.call_tokens > self.daily_tokens:
                # A protected review slot is not quota exhaustion for the reviewer.
                if not preserve_review:
                    db.execute("UPDATE free_tier_policy SET stop_reason='local quota exhausted' WHERE id=1")
                    db.commit()
                else:
                    db.rollback()
                return None
            db.execute('UPDATE reviewer_budget SET requests=requests+1,reserved_tokens=reserved_tokens+? WHERE day=?',
                       (amount, day))
            db.execute('UPDATE free_tier_policy SET in_flight=1 WHERE id=1')
            db.commit()
        return day

    def status(self):
        with closing(sqlite3.connect(self.database)) as db:
            model, requests, daily, per_call, active, reason = db.execute(
                'SELECT model,max_requests,daily_tokens,call_tokens,in_flight,stop_reason FROM free_tier_policy WHERE id=1').fetchone()
            rows = db.execute('SELECT day,requests,reserved_tokens,input_tokens,output_tokens,unknown_usage FROM reviewer_budget ORDER BY day').fetchall()
        reasoning = {}
        sidecar = Path(self.database + '.reasoning.sqlite')
        if sidecar.exists():
            with closing(sqlite3.connect(sidecar)) as db:
                reasoning = {day: (tokens, calls) for day, tokens, calls in
                             db.execute('SELECT day,tokens,calls FROM daily_reasoning')}
        usage = []
        for row in rows:
            entry = dict(zip(('day', 'requests', 'reserved_tokens', 'input_tokens', 'output_tokens', 'unknown_usage'), row))
            entry['reasoning_tokens_reported'], entry['reasoning_reports'] = reasoning.get(row[0], (None, 0))
            usage.append(entry)
        return {'model': model, 'max_requests': requests, 'daily_tokens': daily, 'call_tokens': per_call,
                'in_flight': bool(active), 'stop_reason': reason, 'usage': usage,
                'provider_billing': 'not measured'}

    def note_provider_error(self, error):
        if error in ('rate_limited', 'quota_exhausted'):
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute('UPDATE free_tier_policy SET stop_reason=? WHERE id=1', (error,))

    def _record(self, day, usage):
        return self._record_tokens(day, usage, self.call_tokens)

    def record_tirion(self, day, usage):
        return self._record_tokens(day, usage, 24576)

    def _record_tokens(self, day, usage, amount):
        recorded = super()._record(day, usage)
        stop = None
        if recorded is None:
            stop = 'provider usage unavailable'
        elif usage_total(recorded) > amount:
            stop = 'provider token limit exceeded'
        with closing(sqlite3.connect(self.database)) as db, db:
            requests, tokens = db.execute('SELECT requests,reserved_tokens FROM reviewer_budget WHERE day=?', (day,)).fetchone()
            if not stop and (requests >= self.max_requests or tokens + self.call_tokens > self.daily_tokens):
                stop = 'local quota exhausted'
            db.execute('UPDATE free_tier_policy SET in_flight=0, stop_reason=COALESCE(stop_reason, ?) WHERE id=1', (stop,))
        if recorded is not None and usage_total(recorded) > amount:
            return None
        return recorded


class OfflineProposal:
    """Synthetic deterministic proposal, never represented as AI review evidence."""
    def propose(self, request, *, timeout, cancellation_event):
        if cancellation_event.is_set():
            raise RuntimeError('Cancelled')
        data = json.loads(request['prompt'].split('\n', 1)[1])
        proposal = {'target_file': data['target_file'], 'source_sha256': data['source_sha256'],
                    'original_text': SOURCE.decode('utf-8'),
                    'replacement_text': 'from operator import eq\n\ndef eligible(flag):\n    return bool(eq(flag, True))\n',
                    'repair_explanation': 'Remove the Boolean literal comparison while retaining equality semantics.',
                    'expected_outcome': 'Eligibility preserves the original comparison and Boolean return type.'}
        return json.dumps({'schema_version': 1, 'exit_code': 0, 'exit_classification': 'success',
                           'outcome': {'status': 'completed'}, 'structured_output': proposal}).encode()
    def cancel(self, execution_id):
        pass


def initialize(directory, mode):
    execution_root = private_execution_directory('nightops-demo-') if os.name == 'nt' else directory
    if execution_root != directory:
        write_json(execution_root / 'origin.json', {'directory': str(directory.resolve(strict=True))})
    repo = execution_root / 'fixture'
    repo.mkdir()
    (repo / 'backend').mkdir()
    (repo / FILES[0]).write_bytes(SOURCE)
    (repo / FILES[1]).write_bytes(TEST)
    git(repo, 'init')
    git(repo, 'add', *FILES)
    # This creates only a synthetic fixture baseline, never a repair commit.
    git(repo, '-c', 'user.name=NightOps Fixture', '-c', 'user.email=fixture@example.invalid',
        'commit', '-m', 'Synthetic fixture baseline')
    state = {'mode': mode, 'base_commit': git(repo, 'rev-parse', 'HEAD'), 'job_id': None}
    if execution_root != directory:
        state['execution_root'] = str(execution_root)
    return state


def select_sonar_finding(issue_key):
    """Select a unique matching finding from an explicitly configured project."""
    token = os.getenv('SONAR_TOKEN', '')
    project = os.getenv('SONAR_PROJECT_KEY', '')
    branch = os.getenv('SONAR_BRANCH') or None
    if not token or not project or not isinstance(issue_key, str) or not issue_key.strip():
        raise ValueError('Sonar token, project and issue key are required')
    with SonarClient(token) as client:
        findings = client.fetch_findings(project, branch=branch)
    matches = [item for item in findings if item.get('key') == issue_key]
    if len(matches) != 1:
        raise ValueError('Sonar issue is missing or ambiguous')
    finding = matches[0]
    if (finding.get('file') != FILES[0] or finding.get('rule') != 'python:S1125'
            or finding.get('line') != 2 or not isinstance(finding.get('message'), str)
            or not finding['message'].strip() or len(finding['message']) > 4096):
        raise ValueError('Sonar issue does not match the controlled fixture')
    _check_values(finding)
    return finding


def _run(directory, mode, sonar_issue=None, *, resume_review=False, budget_database=None):
    free_setting = os.getenv('NIGHTOPS_FREE_TIER_ONLY', '0')
    if mode == 'live' and free_setting not in ('0', '1'):
        raise ValueError('NIGHTOPS_FREE_TIER_ONLY must be 0 or 1')
    billing_mode = ('free_tier_only' if free_setting == '1' else 'paid_budget') if mode == 'live' else 'offline'
    state_file = directory / 'demo.json'
    if resume_review and (mode != 'live' or not state_file.exists()):
        raise ValueError('Review-only resumption requires an existing live demo')
    if state_file.exists():
        state = json.loads(state_file.read_text(encoding='utf-8'))
        if state['mode'] != mode:
            raise ValueError('A demo directory cannot change modes')
        previous_billing = state.get('billing_mode', 'paid_budget' if mode == 'live' else 'offline')
        if previous_billing != billing_mode:
            raise ValueError('A demo directory cannot change billing modes')
    else:
        if any(item.name not in ('.demo.lock', 'workspace.json') for item in directory.iterdir()):
            raise ValueError('New demo directory must be empty')
        state = initialize(directory, mode)
        state['billing_mode'] = billing_mode
        write_json(state_file, state)
    execution_root = directory
    if 'execution_root' in state:
        execution_root = validate_execution_directory(state['execution_root'], 'nightops-demo-')
        marker = execution_root / 'origin.json'
        if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 8192:
            raise ValueError('Demo execution mapping unavailable')
        origin = json.loads(marker.read_text(encoding='utf-8'))
        if origin != {'directory': str(directory.resolve(strict=True))}:
            raise ValueError('Demo execution mapping does not match its original directory')
    repo = execution_root / 'fixture'
    if repo.is_symlink() or ('execution_root' in state and
            repo.resolve(strict=True).parent != execution_root.resolve(strict=True)):
        raise ValueError('Demo fixture path is invalid')
    base = state['base_commit']
    if git(repo, 'rev-parse', 'HEAD') != base:
        raise ValueError('Fixture base changed')
    if sonar_issue and mode != 'live':
        raise ValueError('SonarQube selection is unavailable in offline mode')
    if mode == 'live' and os.getenv('NIGHTOPS_DEMO_LIVE') != '1':
        raise ValueError('Live demo requires NIGHTOPS_DEMO_LIVE=1')
    if 'finding' not in state:
        state['finding'] = select_sonar_finding(sonar_issue) if sonar_issue else FINDING
        state['finding_source'] = 'sonarqube' if sonar_issue else 'synthetic fixture'
        write_json(state_file, state)
    elif sonar_issue and (state.get('finding_source') != 'sonarqube' or state['finding']['key'] != sonar_issue):
        raise ValueError('A demo directory cannot change its selected finding')
    finding = state['finding']
    budget = None
    if mode == 'live':
        budget_type = FreeTierDemoBudget if billing_mode == 'free_tier_only' else DemoBudget
        budget = budget_type.from_environment(budget_database or directory / 'budget.sqlite')
        transport = OmegaProposalTransport(directory / 'proposal_calls.sqlite', budget, preserve_review=True)
        reviewer = budget
    else:
        transport = OfflineProposal()
        reviewer = None
    def workspace_factory(task):
        return RepairWorkspace(repo, base, list(task.permitted_paths), parent=execution_root)
    verifier = DockerPatchVerifier(FILES, runner=DockerTestRunner(), reviewer=reviewer)
    worker = WorkerOrchestrator(directory / 'jobs.sqlite', workspace_factory,
                                TirionProposalExecutor(transport), verifier=verifier,
                                workspace_recover=lambda path: RepairWorkspace.recover(path, repo))
    if resume_review and state['job_id'] is None:
        raise ValueError('Review-only resumption requires an existing checkpoint')
    if state['job_id'] is None:
        # A crash between submit and updating demo.json must not create a second job.
        existing = [job for job in worker.list_jobs() if job.get('run_id') == 'synthetic-demo']
        if len(existing) > 1:
            raise ValueError('Ambiguous existing demo jobs')
        if existing:
            state['job_id'] = existing[0]['id']
            write_json(state_file, state)
    if state['job_id'] is None:
        issue = json.dumps(finding, separators=(',', ':'))
        task = RepairTask(finding['key'], (FILES[0],), finding['message'],
                          ('Pass backend tests', 'Resolve issue in fresh SonarQube analysis'),
                          ('backend_pytest',), True, issue)
        state['job_id'] = worker.submit(task, run_id='synthetic-demo')
        write_json(state_file, state)
    job = worker.get(state['job_id'])
    dispatch_error = None
    if resume_review:
        worker.resume_verification(state['job_id'], review_only=True)
        job = worker.get(state['job_id'])
    elif job['state'] == 'queued':
        try:
            worker.dispatch(state['job_id'])
        except Exception as exc:
            dispatch_error = failure_diagnostic(exc, 'dispatch')
        job = worker.get(state['job_id'])
    # Recover only inactive checkpoints. Never clear active markers or replay
    # uncertain external calls; the prior process may still be alive.
    if job['state'] in ('preparing', 'running', 'verifying') and not job['active']:
        worker.recover_interrupted()
        job = worker.get(state['job_id'])
    patch_text = None
    if job['patch_digest'] and job['workspace_directory']:
        workspace = RepairWorkspace.recover(job['workspace_directory'], repo)
        patch = workspace.generate_patch()
        workspace.validate_patch(patch)
        if hashlib.sha256(patch).hexdigest() != job['patch_digest']:
            raise ValueError('Stored patch changed')
        patch_text = patch.decode('utf-8')
        (directory / 'proposed.patch').write_bytes(patch)
    events = worker.events(job['id'])
    diagnostic = next((event['details'] for event in reversed(events)
                       if event['event'] == 'failure_diagnostic'
                       and event['details'].get('execution_id') == job.get('execution_id')), None)
    if diagnostic:
        dispatch_error = {key: value for key, value in diagnostic.items() if key != 'execution_id'}
    report = {'run_id': 'synthetic-demo', 'source': ('sonarqube finding' if state['finding_source'] == 'sonarqube'
              else 'synthetic Sonar-style fixture (not a SonarQube scan)'),
              'finding': finding, 'mode': mode, 'billing_mode': billing_mode,
              'billing_notice': 'Local reservations are not provider billing records.', 'job': {k: v for k, v in job.items() if k != 'workspace_directory'},
              'events': events, 'patch': patch_text, 'dispatch_error': dispatch_error,
              'note': 'No automatic approval; SonarQube reanalysis remains required.'}
    if mode == 'live':
        report['proposal_diagnostics'] = transport.diagnostics(job['execution_id'])
    if billing_mode == 'free_tier_only':
        report['free_tier_status'] = budget.status()
    if report['job']['verification_evidence']:
        report['job']['verification_evidence'] = json.loads(report['job']['verification_evidence'])
    report['job']['task'] = json.loads(report['job']['task'])
    run_record = {'id': 'synthetic-demo', 'phase': 'complete', 'source': state['finding_source'],
                  'scan': {'candidates': [finding]}, 'tasks': [report['job']['task']], 'events': []}
    report['morning_report'] = render_morning_report(run_record, [report['job']],
                                                     repair_events={job['id']: report['events']})
    write_json(directory / 'morning-report.json', report)
    return report


def _lock_descriptor(fd):
    if os.name == 'nt':
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def run(directory, mode, sonar_issue=None, *, resume_review=False, budget_database=None):
    directory = filesystem_path(Path(directory).resolve())
    directory.mkdir(parents=True, exist_ok=True)
    lock = directory / '.demo.lock'
    if lock.is_symlink():
        raise ValueError('Demo lock cannot be a symlink')
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        try:
            _lock_descriptor(fd)
        except OSError:
            raise RuntimeError('Demo is active in another process') from None
        # Retain the lock file; closing the descriptor releases the OS lock even
        # after a crash. A durable active job marker still requires reconciliation.
        return _run(directory, mode, sonar_issue, resume_review=resume_review, budget_database=budget_database)
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description='NightOps synthetic repair demonstration')
    parser.add_argument('--directory', required=True, help='Persistent demo directory, initially empty')
    parser.add_argument('--mode', choices=('offline', 'live'), default='offline')
    parser.add_argument('--sonar-issue', help='Select an exact issue from the configured SonarQube project (live mode only)')
    parser.add_argument('--resume-review', action='store_true', help='Explicitly resume only a pending independent review')
    args = parser.parse_args()
    report = run(args.directory, args.mode, args.sonar_issue, resume_review=args.resume_review)
    print(json.dumps({'state': report['job']['state'], 'report': str(Path(args.directory) / 'morning-report.json')}))


if __name__ == '__main__':
    main()
