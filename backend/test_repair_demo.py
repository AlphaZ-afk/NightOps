"""Offline demo tests; provider and Docker runner are simulated in tests only."""
import hashlib
import json
import sqlite3
import subprocess
import threading
import sys
from types import ModuleType
from contextlib import closing
from types import SimpleNamespace

import pytest

try:
    from backend import repair_demo as demo
    from backend.omega_proposal import OmegaProposalTransport
    from backend.tirion_worker import WorkerDisabledError
    from backend.test_patch_verifier import RunnerDouble, WorkspaceDouble, result
except ModuleNotFoundError:
    import repair_demo as demo
    from omega_proposal import OmegaProposalTransport
    from tirion_worker import WorkerDisabledError
    from test_patch_verifier import RunnerDouble, WorkspaceDouble, result


class BudgetDouble:
    model = 'groq:openai/gpt-oss-20b'
    call_tokens = 4096
    timeout = 10
    def __init__(self, response):
        self.response = response
        self.calls = 0
    def _reserve(self):
        return 'day'
    def _record(self, day, usage):
        return usage
    def invoke(self, request):
        self.calls += 1
        return self.response


def test_provider_checkpoints_completed_response_without_duplicate_call(tmp_path):
    proposal = {'target_file': 'backend/core.py', 'source_sha256': 'a' * 64,
                'original_text': 'old', 'replacement_text': 'new',
                'repair_explanation': 'simplify', 'expected_outcome': 'same behavior'}
    budget = BudgetDouble({'raw': json.dumps(proposal), 'usage': None})
    request = {'prompt': 'synthetic', 'execution_id': 'exec'}
    first = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget)
    response = first.propose(request, timeout=10, cancellation_event=threading.Event())
    reopened = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget)
    assert reopened.propose(request, timeout=10, cancellation_event=threading.Event()) == response
    assert json.loads(response)['structured_output'] == proposal
    assert reopened.diagnostics('exec')['calls'] == [{'status': 'completed', 'category': 'missing_usage_information'}]
    assert budget.calls == 1


def test_uncertain_provider_call_is_not_replayed(tmp_path):
    budget = BudgetDouble({'error': 'rate_limited'})
    request = {'prompt': 'synthetic', 'execution_id': 'exec'}
    for _ in range(2):
        provider = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget)
        with pytest.raises(WorkerDisabledError):
            provider.propose(request, timeout=10, cancellation_event=threading.Event())
    assert budget.calls == 1


@pytest.mark.parametrize('category', ['network_connectivity_failure', 'authentication_failure',
    'rate_limited', 'model_unavailable', 'invalid_response', 'output_token_exhaustion',
    'subprocess_timeout', 'quota_exhausted'])
def test_proposal_diagnostic_is_sanitized_persisted_and_never_retried(tmp_path, category):
    budget = BudgetDouble({'error': category, 'usage': None})
    request = {'prompt': 'synthetic', 'execution_id': 'exec'}
    provider = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget)
    with pytest.raises(WorkerDisabledError):
        provider.propose(request, timeout=10, cancellation_event=threading.Event())
    reopened = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget)
    assert reopened.diagnostics('exec')['calls'] == [{'status': 'pending', 'category': category}]
    with pytest.raises(WorkerDisabledError):
        reopened.propose(request, timeout=10, cancellation_event=threading.Event())
    assert budget.calls == 1


def test_truncated_response_preserves_usage_and_diagnostic(tmp_path, monkeypatch):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', invoke=lambda request: {
        'error': 'output_token_exhaustion', 'usage': {'inputTokens': 300, 'outputTokens': 512}})
    provider = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget)
    with pytest.raises(WorkerDisabledError):
        provider.propose({'prompt': 'synthetic', 'execution_id': 'exec'}, timeout=10,
                         cancellation_event=threading.Event())
    assert provider.diagnostics('exec')['calls'][0] == {'status': 'pending', 'category': 'output_token_exhaustion'}
    usage = budget.status()['usage'][0]
    assert (usage['input_tokens'], usage['output_tokens'], usage['unknown_usage']) == (300, 512, 0)
    assert usage['requests'] == 1 and usage['reserved_tokens'] == 4096


def test_rejected_completed_proposal_keeps_checkpoint_and_diagnostic(tmp_path):
    proposal = {'target_file': 'wrong.py', 'source_sha256': 'a' * 64,
                'original_text': 'old', 'replacement_text': 'new',
                'repair_explanation': 'simplify', 'expected_outcome': 'same behavior'}
    budget = BudgetDouble({'raw': json.dumps(proposal), 'usage': {'inputTokens': 1, 'outputTokens': 1}})
    provider = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget)
    request = {'prompt': 'synthetic', 'execution_id': 'exec'}
    raw = provider.propose(request, timeout=10, cancellation_event=threading.Event())
    provider.note_invalid_response(request)
    assert provider.diagnostics('exec')['calls'] == [{'status': 'completed', 'category': 'invalid_response'}]
    assert provider.propose(request, timeout=10, cancellation_event=threading.Event()) == raw
    assert budget.calls == 1


def test_malformed_proposal_response_is_diagnosed_without_replay(tmp_path):
    budget = BudgetDouble({'raw': '{bad', 'usage': {'inputTokens': 1, 'outputTokens': 1}})
    provider = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget)
    request = {'prompt': 'synthetic', 'execution_id': 'exec'}
    with pytest.raises(ValueError):
        provider.propose(request, timeout=10, cancellation_event=threading.Event())
    assert provider.diagnostics('exec')['calls'][0]['category'] == 'invalid_response'
    with pytest.raises(WorkerDisabledError):
        provider.propose(request, timeout=10, cancellation_event=threading.Event())
    assert budget.calls == 1


def test_subprocess_timeout_is_diagnosed_without_replay(tmp_path):
    class TimeoutBudget(BudgetDouble):
        def invoke(self, request):
            self.calls += 1
            raise subprocess.TimeoutExpired('node', 1)
    budget = TimeoutBudget(None)
    provider = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget)
    with pytest.raises(WorkerDisabledError):
        provider.propose({'prompt': 'synthetic', 'execution_id': 'exec'}, timeout=10,
                         cancellation_event=threading.Event())
    assert provider.diagnostics('exec')['calls'][0]['category'] == 'subprocess_timeout'
    assert budget.calls == 1


def test_legacy_pending_checkpoint_is_preserved_without_guessing_its_cause(tmp_path):
    database = tmp_path / 'calls.sqlite'
    request = {'prompt': 'synthetic', 'execution_id': 'exec'}
    key = hashlib.sha256(b'exec\x00synthetic').hexdigest()
    assert key != hashlib.sha256(b'exec\\0synthetic').hexdigest()
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('CREATE TABLE omega_proposals (call_key TEXT PRIMARY KEY, status TEXT NOT NULL, response TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
        db.execute("INSERT INTO omega_proposals(call_key,status) VALUES (?, 'pending')", (key,))
    budget = BudgetDouble({'error': 'unavailable'})
    provider = OmegaProposalTransport(database, budget)
    assert provider.diagnostics('exec') == {'calls': [], 'legacy_pending_without_execution_id': 1}
    with pytest.raises(WorkerDisabledError):
        provider.propose(request, timeout=10, cancellation_event=threading.Event())
    assert budget.calls == 0
    with closing(sqlite3.connect(database)) as db:
        assert db.execute('SELECT call_key, status FROM omega_proposals').fetchall() == [(key, 'pending')]
        assert [row[1] for row in db.execute('PRAGMA table_info(omega_proposals)')] == [
            'call_key', 'status', 'response', 'created_at', 'updated_at']


@pytest.mark.parametrize('enabled', [False, True])
def test_proposal_uses_same_opt_in_proxy_environment(tmp_path, monkeypatch, enabled):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    monkeypatch.setenv('GROQ_API_KEY', 'example-provider-secret')
    proxy = 'http://' + 'example-user' + ':' + 'example-password' + '@proxy.invalid:8080'
    monkeypatch.setenv('HTTPS_PROXY', proxy)
    monkeypatch.setenv('NODE_USE_ENV_PROXY', '1')
    monkeypatch.setenv('NO_PROXY', 'localhost')
    monkeypatch.setenv('HTTP_PROXY', 'http://untrusted.invalid')
    if enabled:
        monkeypatch.setenv('NIGHTOPS_REVIEW_INHERIT_PROXY', '1')
    else:
        monkeypatch.delenv('NIGHTOPS_REVIEW_INHERIT_PROXY', raising=False)
    proposal = {'target_file': 'backend/core.py', 'source_sha256': 'a' * 64,
                'original_text': 'old', 'replacement_text': 'new',
                'repair_explanation': 'simplify', 'expected_outcome': 'same behavior'}
    captured = {}
    def invoke(args, **kwargs):
        captured.update(kwargs['env'])
        assert json.loads(kwargs['input'])['role'] == 'proposal'
        response = {'raw': json.dumps(proposal), 'usage': {'inputTokens': 10, 'outputTokens': 10}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(response).encode(), stderr=b'')
    monkeypatch.setattr(subprocess, 'run', invoke)
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite')
    provider = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget)
    provider.propose({'prompt': 'synthetic', 'execution_id': 'exec'}, timeout=10,
                     cancellation_event=threading.Event())
    for key in ('HTTPS_PROXY', 'NODE_USE_ENV_PROXY', 'NO_PROXY'):
        assert (key in captured) is enabled
    if enabled:
        assert captured['HTTPS_PROXY'] == proxy
    assert 'HTTP_PROXY' not in captured
    assert 'example-password' not in json.dumps(provider.diagnostics('exec'))


def test_fixture_checks_preserve_boolean_comparison_for_non_boolean_inputs(monkeypatch):
    module = ModuleType('core')
    exec(demo.SOURCE, module.__dict__)
    monkeypatch.setitem(sys.modules, 'core', module)
    tests = {}
    exec(demo.TEST, tests)
    check = tests['test_eligible']
    cases = [(True, True), (False, False), (None, False), (0, False),
             (1, True), (2, False), ('', False), ('text', False)]
    for value, expected in cases:
        check(value, expected)
    tests['eligible'] = lambda flag: flag
    for value, expected in cases[2:]:
        with pytest.raises(AssertionError):
            check(value, expected)


def test_offline_proposal_resolves_comparison_and_preserves_behavior(monkeypatch):
    source = demo.SOURCE.decode('utf-8')
    payload = {'target_file': 'backend/core.py', 'source_sha256': hashlib.sha256(demo.SOURCE).hexdigest()}
    raw = demo.OfflineProposal().propose({'prompt': 'instruction\n' + json.dumps(payload)}, timeout=1,
                                         cancellation_event=threading.Event())
    proposal = json.loads(raw)['structured_output']
    assert source.count(proposal['original_text']) == 1
    repaired = source.replace(proposal['original_text'], proposal['replacement_text'])
    assert 'flag == True' not in repaired
    module = ModuleType('core')
    exec(repaired, module.__dict__)
    monkeypatch.setitem(sys.modules, 'core', module)
    tests = {}
    exec(demo.TEST, tests)
    for value, expected in [(True, True), (False, False), (None, False), (0, False),
                            (1, True), (2, False), ('', False), ('text', False)]:
        tests['test_eligible'](value, expected)
    class DistinguishesBool:
        def __eq__(self, other):
            return type(other) is bool
    assert module.eligible(DistinguishesBool()) is True


def test_demo_git_enables_long_paths(tmp_path, monkeypatch):
    def inspect(args, **kwargs):
        assert '-c' in args and 'core.longpaths=true' in args
        assert kwargs['env']['GIT_CONFIG_GLOBAL'] == demo.os.devnull
        return SimpleNamespace(returncode=0, stdout=b'ok')
    monkeypatch.setattr(demo.subprocess, 'run', inspect)
    assert demo.git(tmp_path, 'rev-parse', 'HEAD') == 'ok'


def test_offline_demo_checkpoints_and_restart_without_redispatch(tmp_path, monkeypatch):
    # This test deliberately simulates Docker results; the demo itself does not.
    runner = RunnerDouble([result('1'), result('2')])
    monkeypatch.setattr(demo, 'DockerTestRunner', lambda: runner)
    directory = tmp_path / 'demo'
    first = demo.run(directory, 'offline')
    assert first['source'].startswith('synthetic')
    assert first['job']['state'] == 'awaiting_review'
    assert first['job']['verification_evidence']['review']['status'] == 'not_executed'
    assert first['job']['verification_evidence']['sonar_reanalysis']['status'] == 'not_executed'
    assert '+    return bool(eq(flag, True))' in first['patch']
    assert '-    if flag == True:' in first['patch']
    assert (directory / 'proposed.patch').is_file()
    second = demo.run(directory, 'offline')
    assert second['job']['id'] == first['job']['id']
    assert len(runner.calls) == 2
    persisted = json.loads((directory / 'morning-report.json').read_text())
    assert persisted['job']['id'] == first['job']['id']
    assert persisted['morning_report']['pending_repair_checks'][0]['state'] == 'awaiting_review'
    lifecycle = persisted['morning_report']['repair_lifecycle'][0]
    assert lifecycle['generated'] is True and lifecycle['verified'] is True
    assert lifecycle['history_available'] is True and lifecycle['rejected_attempts'] == 0
    assert lifecycle['reviewed'] is False and lifecycle['approval_pending'] is False


def test_offline_demo_with_long_directory_restores_checkpoint(tmp_path, monkeypatch):
    runner = RunnerDouble([result('1'), result('2')])
    monkeypatch.setattr(demo, 'DockerTestRunner', lambda: runner)
    parent = tmp_path
    while len(str(parent)) < 240:
        parent = parent / ('long-workspace-segment-' + 'x' * 30)
    # The test's own setup also needs Win32 extended paths on systems without
    # the process-wide long-path policy; the execution directory stays short.
    parent = demo.filesystem_path(parent)
    parent.mkdir(parents=True)
    directory = parent / 'demo'
    first = demo.run(directory, 'offline')
    assert first['job']['state'] == 'awaiting_review'
    assert first['patch']
    second = demo.run(directory, 'offline')
    assert second['job']['id'] == first['job']['id']
    assert len(runner.calls) == 2
    if demo.os.name == 'nt':
        state = json.loads((directory / 'demo.json').read_text(encoding='utf-8'))
        execution = demo.validate_execution_directory(state['execution_root'], 'nightops-demo-')
        assert len(str(execution)) < len(str(directory))
        marker = execution / 'origin.json'
        marker.write_text(json.dumps({'directory': 'different'}), encoding='utf-8')
        with pytest.raises(ValueError, match='mapping'):
            demo.run(directory, 'offline')
        assert len(runner.calls) == 2


@pytest.mark.parametrize('sequence', ['no_change', 'cycle', 'regression'])
def test_truthiness_regression_no_change_and_recovery_preserve_review_slot(tmp_path, monkeypatch, sequence):
    import base64
    first = 'def eligible(flag):\n    return bool(flag)\n'
    second = "def eligible(flag):\n    return flag.__bool__() if hasattr(flag, '__bool__') else False\n"
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    workspace = WorkspaceDouble()
    workspace.directory = tmp_path / 'workspace'
    workspace.source = demo.SOURCE.decode()
    workspace.create_workspace = lambda: workspace.path
    workspace.generate_patch = lambda: workspace.patch
    workspace.proposal_source = lambda target: (workspace.source, hashlib.sha256(workspace.source.encode()).hexdigest())
    workspace.baseline_source = lambda target: (demo.SOURCE.decode(), hashlib.sha256(demo.SOURCE).hexdigest())
    def apply(target, original, replacement, digest):
        assert original == workspace.source and digest == hashlib.sha256(workspace.source.encode()).hexdigest()
        workspace.source = replacement
        workspace.patch = replacement.encode()
        workspace.changed = True
    workspace.apply_proposal = apply
    prompts = []
    roles = []
    def invoke(request):
        roles.append(request.get('role', 'review'))
        usage = {'inputTokens': 100, 'outputTokens': 50}
        if request.get('role') != 'proposal':
            return {'raw': json.dumps({'verdict': 'PASS', 'summary': 'Reviewed', 'identified_risks': [],
                                       'recommended_action': 'Inspect'}), 'usage': usage}
        prompts.append(request['input'])
        data = json.loads(request['input'].split('\n', 1)[1])
        if len(prompts) == 1:
            replacement = first
        elif len(prompts) == 2:
            replacement = data['source'] if sequence == 'no_change' else second
        elif sequence == 'cycle':
            replacement = first
        elif sequence == 'regression':
            replacement = 'def eligible(flag):\n    return not not flag\n'
        else:
            replacement = 'def eligible(flag):\n    return flag == 1\n'
        proposal = {'target_file': data['target_file'], 'source_sha256': data['source_sha256'],
                    'original_text': data['source'], 'replacement_text': replacement,
                    'repair_explanation': 'Adjust the fixture', 'expected_outcome': 'Preserve behavior'}
        return {'raw': json.dumps(proposal), 'usage': usage}
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', max_requests=4, daily_tokens=16384, invoke=invoke)
    transport = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget, preserve_review=True)
    failure = result('2', status='failed', exit_code=1,
                     output='2 failed, 6 passed; failed fixture cases: two, nonempty_string',
                     private='do-not-forward')
    outcomes = [result('1', output='8 passed'), failure]
    if sequence == 'no_change':
        outcomes.append(result('3', output='8 passed'))
    else:
        outcomes.append(result('3', status='failed', exit_code=1, output='1 failed, 7 passed; failed fixture cases: two'))
        if sequence == 'regression':
            outcomes.append(dict(failure, snapshot_digest='4' * 64))
    runner = RunnerDouble(outcomes)
    verifier = demo.DockerPatchVerifier(demo.FILES, runner=runner, reviewer=budget)
    task = demo.RepairTask(demo.FINDING['key'], ('backend/core.py',), demo.FINDING['message'],
                           ('Reanalyse',), ('backend_pytest',), True, json.dumps(demo.FINDING))
    orchestrator = demo.WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace,
                                          demo.TirionProposalExecutor(transport), verifier=verifier)
    job_id = orchestrator.submit(task)
    orchestrator.dispatch(job_id)
    job = orchestrator.get(job_id)
    expected = [(True, True), (False, False), (None, False), (0, False), (1, True), (2, False), ('', False), ('text', False)]
    for prompt in prompts:
        assert len(prompt.encode()) <= 4096 - 1536
        assert 'Preserve equality, not truthiness, for non-Boolean inputs' in prompt
        assert 'do-not-forward' not in prompt
        requirements = json.loads(prompt.split('\n', 1)[1])['fixture_behavior']['requirements']
        assert len(requirements) == 8
        for row, (flag, value) in zip(requirements, expected):
            assert type(row['input']) is type(flag) and row['input'] == flag
            assert row['expected'] is value and row['return_type'] == 'bool'
    if sequence != 'no_change':
        assert job['state'] == 'failed' and roles == ['proposal'] * 3
        assert budget.status()['usage'][0]['requests'] == 3
        assert len(runner.calls) == (3 if sequence == 'cycle' else 4)
        reopened = demo.WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace)
        events = reopened.events(job_id)
        records = [e['details'] for e in events if e['event'] == 'candidate_tested']
        assert [r['passed'] for r in records] == ([6, 7] if sequence == 'cycle' else [6, 7, 6])
        assert all(r['status'] == 'failed' for r in records)
        history = json.loads(prompts[2].split('\n', 1)[1])['rejected_history']
        assert [r['sha256'] for r in history] == [hashlib.sha256(s.encode()).hexdigest() for s in (first, second)]
        assert [r['cases'] for r in history] == [['two', 'nonempty_string'], ['two']]
        best = [e['details'] for e in events if e['event'] == 'best_tested_candidate'][-1]
        assert best == records[1] and 'private_patch' not in json.dumps(events)
        with reopened._connect() as db:
            saved = db.execute("SELECT details FROM worker_events WHERE job_id=? AND event='best_tested_candidate' ORDER BY sequence DESC LIMIT 1", (job_id,)).fetchone()
        assert base64.b64decode(json.loads(saved[0])['private_patch']) == second.encode()
        if sequence == 'cycle':
            assert workspace.source == second and job['patch_digest'] == best['patch_digest']
            assert [e['details']['source_digest'] for e in events if e['event'] == 'correction_cycle'] == [records[0]['source_digest']]
        else:
            assert job['patch_digest'] != best['patch_digest']
        return
    assert job['state'] == 'awaiting_reanalysis'  # Docker results and review are test doubles.
    assert roles == ['proposal', 'proposal', 'proposal', 'review']
    assert len(runner.calls) == 3
    assert budget.status()['usage'][0]['requests'] == 4
    for prompt in prompts[1:]:
        data = json.loads(prompt.split('\n', 1)[1])
        assert data['baseline_source'] == demo.SOURCE.decode()
        assert data['source'] == 'def eligible(flag):\n    return bool(flag)\n'
        assert len(data['fixture_behavior']['requirements']) == 8
        outcomes = data['fixture_behavior']['failed_case_outcomes']
        assert [(item['case'], item['expected'], item['actual'], item['return_type']) for item in outcomes] == [
            ('two', False, True, 'bool'), ('nonempty_string', False, True, 'bool')]
        assert 'do-not-forward' not in prompt
        assert 'previous implementation failed' in prompt
    assert 'last proposal made no change' in prompts[2]
    calls = transport.diagnostics(job['execution_id'])['calls']
    assert [call['category'] for call in calls] == [None, 'no_change_proposal', None]
    assert sum(e['event'] == 'proposal_no_change' for e in orchestrator.events(job_id)) == 1


def test_explicit_demo_review_only_never_dispatches_coding_or_tests(tmp_path, monkeypatch):
    directory = tmp_path / 'demo'
    directory.mkdir()
    state = {'mode': 'live', 'billing_mode': 'paid_budget', 'base_commit': 'base', 'job_id': 'job',
             'finding': demo.FINDING, 'finding_source': 'synthetic fixture'}
    (directory / 'demo.json').write_text(json.dumps(state))
    monkeypatch.setenv('NIGHTOPS_DEMO_LIVE', '1')
    monkeypatch.setenv('NIGHTOPS_FREE_TIER_ONLY', '0')
    monkeypatch.setattr(demo, 'git', lambda *args: 'base')
    monkeypatch.setattr(demo.DemoBudget, 'from_environment', lambda path: object())
    monkeypatch.setattr(demo, 'DockerTestRunner', lambda: object())
    class Transport:
        def __init__(self, *args, **kwargs):
            pass
        def diagnostics(self, execution_id):
            return {'calls': [], 'legacy_pending_without_execution_id': 0}
    monkeypatch.setattr(demo, 'OmegaProposalTransport', Transport)
    resumed = []
    class Worker:
        def __init__(self, *args, **kwargs):
            self.state = 'awaiting_review'
        def get(self, job_id):
            return {'id': job_id, 'state': self.state, 'active': 0, 'patch_digest': None,
                    'workspace_directory': None, 'verification_evidence': None, 'task': '{}',
                    'execution_id': 'exec'}
        def resume_verification(self, job_id, *, review_only=False):
            resumed.append((job_id, review_only))
            self.state = 'awaiting_reanalysis'
        def events(self, job_id):
            return []
        def dispatch(self, job_id):
            pytest.fail('review-only must not dispatch coding')
    monkeypatch.setattr(demo, 'WorkerOrchestrator', Worker)
    report = demo.run(directory, 'live', resume_review=True)
    assert resumed == [('job', True)]
    assert report['job']['state'] == 'awaiting_reanalysis'


def test_review_only_requires_existing_live_demo(tmp_path):
    with pytest.raises(ValueError, match='existing live demo'):
        demo.run(tmp_path / 'missing', 'offline', resume_review=True)


def test_demo_report_preserves_persisted_failure_category(tmp_path, monkeypatch):
    try:
        from backend.repair_workspace import WorkspaceError
    except ModuleNotFoundError:
        from repair_workspace import WorkspaceError
    directory = tmp_path / 'demo'
    directory.mkdir()
    (directory / 'demo.json').write_text(json.dumps({'mode': 'live', 'billing_mode': 'paid_budget',
        'base_commit': 'base', 'job_id': 'job', 'finding': demo.FINDING, 'finding_source': 'synthetic fixture'}))
    monkeypatch.setenv('NIGHTOPS_DEMO_LIVE', '1')
    monkeypatch.setenv('NIGHTOPS_FREE_TIER_ONLY', '0')
    monkeypatch.setattr(demo, 'git', lambda *args: 'base')
    monkeypatch.setattr(demo.DemoBudget, 'from_environment', lambda path: object())
    monkeypatch.setattr(demo, 'DockerTestRunner', lambda: object())
    class Transport:
        def __init__(self, *args, **kwargs):
            pass
        def diagnostics(self, execution_id):
            return {'calls': [], 'legacy_pending_without_execution_id': 0}
    monkeypatch.setattr(demo, 'OmegaProposalTransport', Transport)
    class Worker:
        def __init__(self, *args, **kwargs):
            self.state = 'queued'
        def get(self, job_id):
            return {'id': job_id, 'state': self.state, 'active': 0, 'patch_digest': None,
                    'workspace_directory': None, 'verification_evidence': None, 'task': '{}',
                    'execution_id': 'exec'}
        def dispatch(self, job_id):
            self.state = 'failed'
            raise WorkspaceError('private', stage='checkpoint_persistence', category='sharing_violation')
        def events(self, job_id):
            return [{'event': 'failure_diagnostic', 'details': {'execution_id': 'exec',
                     'stage': 'checkpoint_persistence', 'category': 'sharing_violation',
                     'context_stage': 'patch_validation'}}]
    monkeypatch.setattr(demo, 'WorkerOrchestrator', Worker)
    report = demo.run(directory, 'live')
    assert report['dispatch_error'] == {'stage': 'checkpoint_persistence', 'category': 'sharing_violation',
                                        'context_stage': 'patch_validation'}
    assert 'private' not in json.dumps(report)


def test_live_budget_reserves_money_and_tokens_together(tmp_path, monkeypatch):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    monkeypatch.setenv('NIGHTOPS_COST_BUDGET_USD', '0.01')
    monkeypatch.setenv('NIGHTOPS_INPUT_USD_PER_MILLION', '1')
    monkeypatch.setenv('NIGHTOPS_OUTPUT_USD_PER_MILLION', '1')
    budget = demo.DemoBudget.from_environment(tmp_path / 'budget.sqlite')
    assert budget._reserve() is not None
    assert budget._reserve() is not None
    assert budget._reserve() is None


def test_paid_proposal_reservation_keeps_money_for_review(tmp_path, monkeypatch):
    monkeypatch.setenv('NIGHTOPS_COST_BUDGET_USD', '0.01')
    monkeypatch.setenv('NIGHTOPS_INPUT_USD_PER_MILLION', '1')
    monkeypatch.setenv('NIGHTOPS_OUTPUT_USD_PER_MILLION', '1')
    budget = demo.DemoBudget(tmp_path / 'budget.sqlite')
    day = budget._reserve(preserve_review=True)
    assert day is not None
    budget._record(day, {'inputTokens': 10, 'outputTokens': 10})
    assert budget._reserve(preserve_review=True) is None
    assert budget._reserve() is not None


def test_paid_budget_still_requires_positive_monetary_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    for key in ('NIGHTOPS_COST_BUDGET_USD', 'NIGHTOPS_INPUT_USD_PER_MILLION', 'NIGHTOPS_OUTPUT_USD_PER_MILLION'):
        monkeypatch.delenv(key, raising=False)
    budget = demo.DemoBudget.from_environment(tmp_path / 'budget.sqlite')
    with pytest.raises(ValueError, match='Positive cost budget'):
        budget._reserve()


def test_demo_cannot_switch_billing_modes_on_restart(tmp_path, monkeypatch):
    directory = tmp_path / 'demo'
    directory.mkdir()
    (directory / 'demo.json').write_text(json.dumps({'mode': 'live', 'billing_mode': 'paid_budget'}))
    monkeypatch.setenv('NIGHTOPS_FREE_TIER_ONLY', '1')
    with pytest.raises(ValueError, match='billing modes'):
        demo.run(directory, 'live')


def test_free_tier_requires_confirmation_and_groq(tmp_path, monkeypatch):
    monkeypatch.delenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', raising=False)
    with pytest.raises(ValueError, match='confirmation'):
        demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite')
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    with pytest.raises(ValueError, match='Groq'):
        demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', model='openai:model')
    with pytest.raises(ValueError, match='hard cap'):
        demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', max_requests=11)


def test_free_tier_reservations_need_no_monetary_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    for key in ('NIGHTOPS_COST_BUDGET_USD', 'NIGHTOPS_INPUT_USD_PER_MILLION', 'NIGHTOPS_OUTPUT_USD_PER_MILLION'):
        monkeypatch.delenv(key, raising=False)
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', max_requests=2, daily_tokens=8192)
    day = budget._reserve()
    assert day is not None
    assert budget._reserve() is None  # A second call cannot race an in-flight call.
    budget._record(day, {'inputTokens': 10, 'outputTokens': 10})
    second = budget._reserve()
    assert second == day
    budget._record(day, {'inputTokens': 10, 'outputTokens': 10})
    assert budget._reserve() is None
    reopened = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', max_requests=2, daily_tokens=8192)
    assert reopened._reserve() is None
    assert reopened.status()['stop_reason'] == 'local quota exhausted'
    assert reopened.status()['provider_billing'] == 'not measured'
    with pytest.raises(ValueError, match='cannot change'):
        demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', max_requests=3, daily_tokens=8192)
    with pytest.raises(ValueError, match='cannot change'):
        demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', model='groq:another-model', max_requests=2, daily_tokens=8192)


@pytest.mark.parametrize('usage', [None, {'inputTokens': 4096, 'outputTokens': 1},
    {'inputTokens': 1000, 'outputTokens': 3000, 'reasoningTokens': 100, 'totalTokens': 4100},
    {'inputTokens': 10, 'outputTokens': 20, 'reasoningTokens': 5, 'totalTokens': 30}])
def test_free_tier_unknown_or_excess_usage_stops_further_calls(tmp_path, monkeypatch, usage):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite')
    day = budget._reserve()
    budget._record(day, usage)
    assert budget._reserve() is None


def test_free_tier_reasoning_is_reported_and_not_double_counted(tmp_path, monkeypatch):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite')
    day = budget._reserve()
    usage = {'inputTokens': 1000, 'outputTokens': 1000, 'reasoningTokens': 1000, 'totalTokens': 3000}
    assert budget._record(day, usage) == usage
    entry = budget.status()['usage'][0]
    assert entry['input_tokens'] == 1000 and entry['output_tokens'] == 2000
    assert entry['reasoning_tokens_reported'] == 1000 and entry['reasoning_reports'] == 1
    assert budget.status()['stop_reason'] is None


def test_proposal_reservation_preserves_last_review_call(tmp_path, monkeypatch):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', max_requests=2, daily_tokens=8192)
    day = budget._reserve(preserve_review=True)
    assert day is not None
    budget._record(day, {'inputTokens': 10, 'outputTokens': 10})
    assert budget._reserve(preserve_review=True) is None
    assert budget.status()['stop_reason'] is None
    assert budget._reserve() is not None


def test_free_tier_unfinished_reservation_survives_restart(tmp_path, monkeypatch):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    first = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite')
    assert first._reserve() is not None
    reopened = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite')
    assert reopened.status()['in_flight'] is True
    assert reopened._reserve() is None


@pytest.mark.parametrize('stage', ['proposal', 'review'])
def test_free_tier_does_not_accept_response_without_usage(tmp_path, monkeypatch, stage):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    review = {'verdict': 'PASS', 'summary': 'Reviewed', 'identified_risks': [], 'recommended_action': 'Inspect'}
    proposal = {'target_file': 'backend/core.py', 'source_sha256': 'a' * 64,
                'original_text': 'old', 'replacement_text': 'new',
                'repair_explanation': 'simplify', 'expected_outcome': 'same behavior'}
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', invoke=lambda request: {
        'raw': json.dumps(proposal if stage == 'proposal' else review)})
    if stage == 'proposal':
        transport = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget)
        with pytest.raises(WorkerDisabledError, match='usage'):
            transport.propose({'prompt': 'synthetic', 'execution_id': 'exec'}, timeout=10,
                              cancellation_event=threading.Event())
        assert transport.diagnostics('exec')['calls'][0]['category'] == 'missing_usage_information'
    else:
        workspace = WorkspaceDouble()
        workspace.changed = True
        workspace.generate_patch = lambda: workspace.patch
        task = demo.RepairTask('issue', ('backend/core.py',), 'Repair', ('Reanalyse',),
                               ('backend_pytest',), True, json.dumps({'key': 'issue'}))
        value = budget(task, workspace, 'exec', workspace.patch, {'results': [result('1')]}, result('2'))
        assert value['status'] == 'not_executed'
    assert budget.status()['stop_reason'] == 'provider usage unavailable'


@pytest.mark.parametrize('stage', ['proposal', 'review'])
@pytest.mark.parametrize('reasoning,accepted', [(30, True), (4000, False)])
def test_free_tier_proposal_and_review_include_reasoning_in_limits(tmp_path, monkeypatch, stage, reasoning, accepted):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    review = {'verdict': 'PASS', 'summary': 'Reviewed', 'identified_risks': [], 'recommended_action': 'Inspect'}
    proposal = {'target_file': 'backend/core.py', 'source_sha256': 'a' * 64,
                'original_text': 'old', 'replacement_text': 'new',
                'repair_explanation': 'simplify', 'expected_outcome': 'same behavior'}
    usage = {'inputTokens': 100, 'outputTokens': 20, 'reasoningTokens': reasoning,
             'totalTokens': 120 + reasoning}
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', invoke=lambda request: {
        'raw': json.dumps(proposal if stage == 'proposal' else review), 'usage': usage})
    if stage == 'proposal':
        transport = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget)
        request = {'prompt': 'synthetic', 'execution_id': 'exec'}
        if accepted:
            assert json.loads(transport.propose(request, timeout=10, cancellation_event=threading.Event()))['structured_output'] == proposal
        else:
            with pytest.raises(WorkerDisabledError, match='usage'):
                transport.propose(request, timeout=10, cancellation_event=threading.Event())
    else:
        workspace = WorkspaceDouble()
        workspace.changed = True
        workspace.generate_patch = lambda: workspace.patch
        task = demo.RepairTask('issue', ('backend/core.py',), 'Repair', ('Reanalyse',),
                               ('backend_pytest',), True, json.dumps({'key': 'issue'}))
        value = budget(task, workspace, 'exec', workspace.patch, {'results': [result('1')]}, result('2'))
        assert value['status'] == ('passed' if accepted else 'not_executed')
    entry = budget.status()['usage'][0]
    assert entry['output_tokens'] == 20 + reasoning
    assert entry['reasoning_tokens_reported'] == reasoning
    assert budget.status()['stop_reason'] == (None if accepted else 'provider token limit exceeded')


def test_invalid_review_with_missing_usage_reports_invalid_response(tmp_path, monkeypatch):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', invoke=lambda request: {'raw': '{bad'})
    workspace = WorkspaceDouble()
    workspace.changed = True
    workspace.generate_patch = lambda: workspace.patch
    task = demo.RepairTask('issue', ('backend/core.py',), 'Repair', ('Reanalyse',),
                           ('backend_pytest',), True, json.dumps({'key': 'issue'}))
    value = budget(task, workspace, 'exec', workspace.patch, {'results': [result('1')]}, result('2'))
    assert value['status'] == 'not_executed' and value['diagnostic_category'] == 'invalid_response'
    assert budget.status()['stop_reason'] == 'provider usage unavailable'


@pytest.mark.parametrize('error', ['rate_limited', 'quota_exhausted'])
@pytest.mark.parametrize('stage', ['proposal', 'review'])
def test_free_tier_provider_limit_stops_all_further_requests(tmp_path, monkeypatch, error, stage):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    calls = []
    def invoke(request):
        calls.append(request)
        return {'error': error}
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', invoke=invoke)
    if stage == 'proposal':
        transport = OmegaProposalTransport(tmp_path / 'calls.sqlite', budget)
        for prompt in ('one', 'two'):
            with pytest.raises(WorkerDisabledError):
                transport.propose({'prompt': prompt, 'execution_id': 'exec'}, timeout=10,
                                  cancellation_event=threading.Event())
    else:
        workspace = WorkspaceDouble()
        workspace.changed = True
        workspace.generate_patch = lambda: workspace.patch
        task = demo.RepairTask('issue', ('backend/core.py',), 'Repair', ('Reanalyse',),
                               ('backend_pytest',), True,
                               json.dumps({'key': 'issue', 'file': 'backend/core.py'}))
        baseline = {'results': [result('1')]}
        for _ in range(2):
            assert budget(task, workspace, 'exec', workspace.patch, baseline, result('2'))['status'] == 'not_executed'
    assert len(calls) == 1
    reopened = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite')
    assert reopened._reserve() is None


def test_review_only_resumption_requires_a_fresh_budget_reservation(tmp_path, monkeypatch):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    replies = iter([
        {'error': 'output_token_exhaustion', 'usage': {'inputTokens': 100, 'outputTokens': 512}},
        {'raw': json.dumps({'verdict': 'PASS', 'summary': 'Reviewed', 'identified_risks': [],
                            'recommended_action': 'Inspect'}),
         'usage': {'inputTokens': 100, 'outputTokens': 20}},
    ])
    calls = []
    def invoke(request):
        calls.append(request)
        return next(replies)
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', max_requests=3, daily_tokens=12288, invoke=invoke)
    workspace = WorkspaceDouble()
    workspace.directory = tmp_path / 'workspace'
    workspace.create_workspace = lambda: workspace.path
    workspace.generate_patch = lambda: workspace.patch
    class Executor:
        calls = 0
        def execute(self, task, candidate, execution_id):
            self.calls += 1
            candidate.changed = True
        def cancel(self, execution_id):
            pass
    executor = Executor()
    runner = RunnerDouble([result('1'), result('2')])
    verifier = demo.DockerPatchVerifier(['backend/core.py', 'backend/test_core.py'], runner=runner, reviewer=budget)
    orchestrator = demo.WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace, executor,
                                           verifier=verifier, workspace_recover=lambda directory: workspace)
    task = demo.RepairTask('issue', ('backend/core.py',), 'Repair', ('Reanalyse',), ('backend_pytest',), True,
                           json.dumps({'key': 'issue', 'file': 'backend/core.py'}))
    job_id = orchestrator.submit(task)
    orchestrator.dispatch(job_id)
    first = orchestrator.get(job_id)
    assert first['state'] == 'awaiting_review'
    assert json.loads(first['verification_evidence'])['review']['diagnostic_category'] == 'output_token_exhaustion'
    orchestrator.resume_verification(job_id, review_only=True)
    resumed = orchestrator.get(job_id)
    assert resumed['state'] == 'awaiting_reanalysis'
    assert executor.calls == 1 and len(runner.calls) == 2 and len(calls) == 2
    assert budget.status()['usage'][0]['requests'] == 2
    assert budget.status()['usage'][0]['reserved_tokens'] == 8192
    assert resumed['patch_digest'] == first['patch_digest']


def test_review_only_resumption_cannot_bypass_exhausted_budget(tmp_path, monkeypatch):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    calls = []
    def invoke(request):
        calls.append(request)
        return {'error': 'output_token_exhaustion', 'usage': {'inputTokens': 100, 'outputTokens': 512}}
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', max_requests=1, daily_tokens=4096, invoke=invoke)
    workspace = WorkspaceDouble()
    workspace.directory = tmp_path / 'workspace'
    workspace.create_workspace = lambda: workspace.path
    workspace.generate_patch = lambda: workspace.patch
    class Executor:
        def execute(self, task, candidate, execution_id):
            candidate.changed = True
        def cancel(self, execution_id):
            pass
    runner = RunnerDouble([result('1'), result('2')])
    verifier = demo.DockerPatchVerifier(['backend/core.py', 'backend/test_core.py'], runner=runner, reviewer=budget)
    orchestrator = demo.WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace, Executor(),
                                           verifier=verifier, workspace_recover=lambda directory: workspace)
    task = demo.RepairTask('issue', ('backend/core.py',), 'Repair', ('Reanalyse',), ('backend_pytest',), True,
                           json.dumps({'key': 'issue', 'file': 'backend/core.py'}))
    job_id = orchestrator.submit(task)
    orchestrator.dispatch(job_id)
    assert orchestrator.get(job_id)['state'] == 'awaiting_review'
    orchestrator.resume_verification(job_id, review_only=True)
    assert orchestrator.get(job_id)['state'] == 'awaiting_review'
    assert len(calls) == 1 and len(runner.calls) == 2
    assert budget.status()['stop_reason'] == 'local quota exhausted'


def test_free_tier_success_does_not_bypass_reanalysis(tmp_path, monkeypatch):
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED', '1')
    payload = {'verdict': 'PASS', 'summary': 'Reviewed', 'identified_risks': [], 'recommended_action': 'Inspect'}
    budget = demo.FreeTierDemoBudget(tmp_path / 'budget.sqlite', invoke=lambda request: {
        'raw': json.dumps(payload), 'usage': {'inputTokens': 10, 'outputTokens': 10}})
    workspace = WorkspaceDouble()
    workspace.changed = False
    workspace.generate_patch = lambda: workspace.patch
    verifier = demo.DockerPatchVerifier(['backend/core.py', 'backend/test_core.py'],
                                         runner=RunnerDouble([result('1'), result('2')]), reviewer=budget)
    task = demo.RepairTask('issue', ('backend/core.py',), 'Repair', ('Reanalyse',),
                           ('backend_pytest',), True,
                           json.dumps({'key': 'issue', 'file': 'backend/core.py'}))
    baseline = verifier.baseline(task, workspace, 'exec')
    workspace.changed = True
    evidence = verifier.verify(task, workspace, 'exec', workspace.patch, baseline)
    assert evidence['review']['status'] == 'passed'
    assert evidence['sonar_reanalysis']['status'] == 'not_executed'
    from hashlib import sha256
    try:
        from backend.patch_verifier import is_approved
    except ModuleNotFoundError:
        from patch_verifier import is_approved
    assert not is_approved(evidence, task, workspace.base_commit, 'exec', sha256(workspace.patch).hexdigest())


def test_select_real_sonar_issue_with_mocked_read_only_client(monkeypatch):
    calls = []
    finding = dict(demo.FINDING, key='real-issue')
    class Client:
        def __init__(self, token):
            assert token == 'private-token'
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def fetch_findings(self, project, *, branch=None):
            calls.append((project, branch))
            return [finding]
    monkeypatch.setattr(demo, 'SonarClient', Client)
    monkeypatch.setenv('SONAR_TOKEN', 'private-token')
    monkeypatch.setenv('SONAR_PROJECT_KEY', 'fixture-project')
    monkeypatch.setenv('SONAR_BRANCH', 'main')
    assert demo.select_sonar_finding('real-issue') == finding
    assert calls == [('fixture-project', 'main')]
    with pytest.raises(ValueError):
        demo.select_sonar_finding('missing')
    finding['file'] = 'app/page.tsx'
    with pytest.raises(ValueError):
        demo.select_sonar_finding('real-issue')


def test_offline_sonar_selection_cannot_contact_network(tmp_path, monkeypatch):
    monkeypatch.setattr(demo, 'select_sonar_finding', lambda key: pytest.fail('unexpected Sonar request'))
    # Avoid fixture creation in this focused network-policy test.
    directory = tmp_path / 'existing'
    directory.mkdir()
    (directory / 'demo.json').write_text(json.dumps({'mode': 'offline', 'base_commit': 'base', 'job_id': None}))
    monkeypatch.setattr(demo, 'git', lambda *args: 'base')
    with pytest.raises(ValueError, match='offline'):
        demo.run(directory, 'offline', 'issue')


def test_restart_marks_only_inactive_checkpoint_interrupted(tmp_path, monkeypatch):
    directory = tmp_path / 'demo'
    directory.mkdir()
    (directory / 'demo.json').write_text(json.dumps({'mode': 'offline', 'base_commit': 'base',
        'job_id': 'job', 'finding': demo.FINDING, 'finding_source': 'synthetic fixture'}))
    monkeypatch.setattr(demo, 'git', lambda *args: 'base')
    class Worker:
        def __init__(self, *args, **kwargs):
            self.state = 'verifying'
        def get(self, job_id):
            return {'id': job_id, 'state': self.state, 'active': 0, 'patch_digest': None,
                    'workspace_directory': None, 'verification_evidence': None, 'task': '{}'}
        def recover_interrupted(self):
            self.state = 'interrupted'
        def events(self, job_id):
            return []
        def dispatch(self, job_id):
            pytest.fail('Interrupted work must not be replayed')
    monkeypatch.setattr(demo, 'WorkerOrchestrator', Worker)
    result = demo.run(directory, 'offline')
    assert result['job']['state'] == 'interrupted'


def test_concurrent_demo_lock_fails_closed(tmp_path, monkeypatch):
    def deny(fd):
        raise OSError('locked')
    monkeypatch.setattr(demo, '_lock_descriptor', deny)
    with pytest.raises(RuntimeError, match='active'):
        demo.run(tmp_path / 'demo', 'offline')
