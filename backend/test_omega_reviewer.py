"""Offline Omega reviewer contract tests: no subprocesses or provider requests."""
import difflib
import hashlib
import json
import sqlite3
import subprocess
from contextlib import closing
from types import SimpleNamespace

import pytest

try:
    from backend.omega_reviewer import OmegaReviewer
    from backend.tirion_worker import RepairTask
    from backend.patch_verifier import DockerPatchVerifier, is_approved
    from backend.worker_orchestrator import WorkerOrchestrator
    from backend.test_patch_verifier import WorkspaceDouble, RunnerDouble, FILES, result
except ModuleNotFoundError:
    from omega_reviewer import OmegaReviewer
    from tirion_worker import RepairTask
    from patch_verifier import DockerPatchVerifier, is_approved
    from worker_orchestrator import WorkerOrchestrator
    from test_patch_verifier import WorkspaceDouble, RunnerDouble, FILES, result


ISSUE = {'key': 'issue', 'file': 'backend/core.py', 'message': 'Fix the sample'}
TASK = RepairTask('issue', ('backend/core.py',), 'Repair', ('Reanalyse',),
                  ('backend_pytest',), True, json.dumps(ISSUE))


def response(verdict='PASS'):
    return {'raw': json.dumps({'verdict': verdict, 'summary': 'Reviewed',
                               'identified_risks': [], 'recommended_action': 'Inspect changes'}),
            'usage': {'inputTokens': 100, 'outputTokens': 20}}


def setup_review(tmp_path, invoke, **kwargs):
    workspace = WorkspaceDouble()
    workspace.changed = False
    workspace.generate_patch = lambda: workspace.patch
    reviewer = OmegaReviewer(tmp_path / 'budget.sqlite', invoke=invoke, **kwargs)
    verifier = DockerPatchVerifier(FILES, runner=RunnerDouble([result('1'), result('2')]), reviewer=reviewer)
    baseline = verifier.baseline(TASK, workspace, 'exec')
    workspace.changed = True
    value = verifier.verify(TASK, workspace, 'exec', workspace.patch, baseline)
    return workspace, value


def test_pass_is_bound_and_does_not_bypass_sonar(tmp_path):
    calls = []
    def invoke(request):
        calls.append(request)
        return response()
    workspace, value = setup_review(tmp_path, invoke)
    review = value['review']
    digest = hashlib.sha256(workspace.patch).hexdigest()
    assert review['status'] == 'passed' and review['patch_digest'] == digest
    assert review['base_commit'] == workspace.base_commit and review['execution_id'] == 'exec'
    data = json.loads(calls[0]['input'])
    assert data['issue'] == ISSUE and data['diff'] == 'patch'
    assert data['changed_files'] == ['backend/core.py']
    assert data['baseline_results'][0]['command_id'] == 'backend_pytest'
    assert not is_approved(value, TASK, workspace.base_commit, 'exec', digest)
    value['sonar_reanalysis'] = {'status': 'passed', 'issue_id': TASK.issue_id,
                                 'base_commit': workspace.base_commit, 'execution_id': 'exec', 'patch_digest': digest}
    assert is_approved(value, TASK, workspace.base_commit, 'exec', digest)
    review['execution_id'] = 'stale'
    assert not is_approved(value, TASK, workspace.base_commit, 'exec', digest)
    with closing(sqlite3.connect(tmp_path / 'budget.sqlite')) as db:
        assert db.execute('SELECT requests, reserved_tokens, input_tokens, output_tokens FROM reviewer_budget').fetchone() == (1, 4096, 100, 20)


def test_reasoning_usage_is_separate_and_counted_once_without_budget_schema_migration(tmp_path):
    database = tmp_path / 'budget.sqlite'
    reviewer = OmegaReviewer(database)
    day = reviewer._reserve()
    usage = {'inputTokens': 100, 'outputTokens': 20, 'reasoningTokens': 30, 'totalTokens': 150}
    assert reviewer._record(day, usage) == usage
    with closing(sqlite3.connect(database)) as db:
        assert db.execute('SELECT requests,reserved_tokens,input_tokens,output_tokens,unknown_usage FROM reviewer_budget').fetchone() == (1, 4096, 100, 50, 0)
        assert [row[1] for row in db.execute('PRAGMA table_info(reviewer_budget)')] == [
            'day', 'requests', 'reserved_tokens', 'input_tokens', 'output_tokens', 'unknown_usage']
    with closing(sqlite3.connect(str(database) + '.reasoning.sqlite')) as db:
        assert db.execute('SELECT day,tokens,calls FROM daily_reasoning').fetchone() == (day, 30, 1)


@pytest.mark.parametrize(('stderr', 'expected'), [(b'RATE_LIMIT', 'rate_limited'),
    (b'QUOTA_EXHAUSTED', 'quota_exhausted'),
    (b'NIGHTOPS_DIAGNOSTIC:network_connectivity_failure', 'network_connectivity_failure'),
    (b'NIGHTOPS_DIAGNOSTIC:authentication_failure', 'authentication_failure'),
    (b'NIGHTOPS_DIAGNOSTIC:model_unavailable', 'model_unavailable'),
    (b'NIGHTOPS_DIAGNOSTIC:invalid_response', 'invalid_response'),
    (b'NIGHTOPS_DIAGNOSTIC:output_token_exhaustion', 'output_token_exhaustion'),
    (b'NIGHTOPS_DIAGNOSTIC:example-secret-value', 'unavailable')])
def test_provider_limit_error_is_classified_without_leaking_output(tmp_path, monkeypatch, stderr, expected):
    monkeypatch.setenv('GROQ_API_KEY', 'example-secret-value')
    monkeypatch.setattr(subprocess, 'run', lambda *args, **kwargs: SimpleNamespace(
        returncode=1, stdout=b'private data', stderr=stderr))
    reviewer = OmegaReviewer(tmp_path / 'budget.sqlite')
    assert reviewer._invoke({'model': 'groq:openai/gpt-oss-20b'}) == {'error': expected}


def test_missing_api_key_is_a_sanitized_authentication_diagnostic(tmp_path, monkeypatch):
    monkeypatch.delenv('GROQ_API_KEY', raising=False)
    monkeypatch.setattr(subprocess, 'run', lambda *args, **kwargs: pytest.fail('unexpected provider invocation'))
    reviewer = OmegaReviewer(tmp_path / 'budget.sqlite')
    assert reviewer._invoke({'model': 'groq:openai/gpt-oss-20b'}) == {'error': 'authentication_failure'}


def test_subprocess_timeout_is_a_sanitized_diagnostic(tmp_path, monkeypatch):
    monkeypatch.setenv('GROQ_API_KEY', 'example-secret-value')
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired('secret-command', 1, output=b'secret-output')
    monkeypatch.setattr(subprocess, 'run', timeout)
    reviewer = OmegaReviewer(tmp_path / 'budget.sqlite')
    assert reviewer._invoke({'model': 'groq:openai/gpt-oss-20b'}) == {'error': 'subprocess_timeout'}


def test_non_strict_review_reports_missing_usage_without_fabricating_it(tmp_path):
    reply = response()
    reply['usage'] = None
    _, value = setup_review(tmp_path, lambda request: reply)
    assert value['review']['status'] == 'passed'
    assert value['review']['usage'] is None
    assert value['review']['diagnostic_category'] == 'missing_usage_information'


def test_hold_rejects_patch(tmp_path):
    workspace, value = setup_review(tmp_path, lambda request: response('HOLD'))
    assert value['review']['status'] == 'failed'
    assert not is_approved(value, TASK, workspace.base_commit, 'exec', hashlib.sha256(workspace.patch).hexdigest())


@pytest.mark.parametrize('reply', [
    {'raw': 'not json'},
    {'raw': '{"verdict":"PASS","verdict":"HOLD","summary":"x","identified_risks":[],"recommended_action":"x"}'},
    {'raw': json.dumps({'verdict': 'PASS', 'summary': 'x'})},
    {'error': 'rate_limited'},
    {'error': 'unavailable'},
])
def test_malformed_or_unavailable_response_is_pending(tmp_path, reply):
    _, value = setup_review(tmp_path, lambda request: reply)
    assert value['status'] == 'passed'
    assert value['review']['status'] == 'not_executed'


def test_limits_are_durable_and_sensitive_content_is_not_sent(tmp_path, monkeypatch):
    calls = []
    reviewer = OmegaReviewer(tmp_path / 'budget.sqlite', invoke=lambda request: calls.append(request) or response(), max_requests=1)
    workspace = WorkspaceDouble()
    workspace.changed = True
    workspace.generate_patch = lambda: workspace.patch
    baseline = {'results': [result('1')]}
    first = reviewer(TASK, workspace, 'exec', workspace.patch, baseline, result('2'))
    assert first['status'] == 'passed'
    assert reviewer(TASK, workspace, 'exec', workspace.patch, baseline, result('2'))['status'] == 'not_executed'
    assert len(calls) == 1
    monkeypatch.setenv('PRIVATE_API_KEY', 'example-secret-value')
    unsafe = RepairTask('issue', ('backend/core.py',), 'example-secret-value', ('Reanalyse',),
                        ('backend_pytest',), True, json.dumps(ISSUE))
    other = OmegaReviewer(tmp_path / 'other.sqlite', invoke=lambda request: pytest.fail('credential was sent'))
    assert other(unsafe, workspace, 'exec', workspace.patch, baseline, result('2'))['status'] == 'not_executed'


def test_rate_limit_leaves_orchestrator_awaiting_review(tmp_path):
    workspace = WorkspaceDouble()
    workspace.changed = False
    workspace.directory = tmp_path / 'workspace'
    workspace.create_workspace = lambda: workspace.path
    workspace.generate_patch = lambda: workspace.patch
    class Executor:
        calls = 0
        def execute(self, task, workspace, execution_id):
            self.calls += 1
            workspace.changed = True
        def cancel(self, execution_id):
            pass
    executor = Executor()
    reviewer = OmegaReviewer(tmp_path / 'budget.sqlite', invoke=lambda request: {'error': 'rate_limited'})
    verifier = DockerPatchVerifier(FILES, runner=RunnerDouble([result('1'), result('2')]), reviewer=reviewer)
    orchestrator = WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace, executor, verifier=verifier)
    job_id = orchestrator.submit(TASK)
    orchestrator.dispatch(job_id)
    assert orchestrator.get(job_id)['state'] == 'awaiting_review'
    assert executor.calls == 1


def test_failed_docker_checks_never_invoke_reviewer(tmp_path):
    workspace = WorkspaceDouble()
    workspace.changed = False
    reviewer = OmegaReviewer(tmp_path / 'budget.sqlite', invoke=lambda request: pytest.fail('review invoked'))
    verifier = DockerPatchVerifier(FILES, runner=RunnerDouble([result('1'), result('2', status='failed', exit_code=1)]), reviewer=reviewer)
    baseline = verifier.baseline(TASK, workspace, 'exec')
    workspace.changed = True
    value = verifier.verify(TASK, workspace, 'exec', workspace.patch, baseline)
    assert value['status'] == 'failed'
    assert value['review']['status'] == 'not_executed'


def test_timeout_is_pending_and_reservation_is_not_refunded(tmp_path):
    def timeout(request):
        raise TimeoutError('provider timed out')
    _, value = setup_review(tmp_path, timeout)
    assert value['review']['status'] == 'not_executed'
    with closing(sqlite3.connect(tmp_path / 'budget.sqlite')) as db:
        assert db.execute('SELECT requests, reserved_tokens, unknown_usage FROM reviewer_budget').fetchone() == (1, 4096, 1)


@pytest.mark.parametrize('reply, expected', [
    (response('PASS'), 'passed'),
    (response('HOLD'), 'failed'),
    ({'error': 'unavailable'}, 'not_executed'),
])
def test_review_closes_all_connections_and_database_can_be_deleted(tmp_path, monkeypatch, reply, expected):
    database = tmp_path / 'budget.sqlite'
    connections = []
    connect = sqlite3.connect
    def tracked_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connections.append(connection)
        return connection
    monkeypatch.setattr(sqlite3, 'connect', tracked_connect)
    workspace = WorkspaceDouble()
    workspace.changed = True
    workspace.generate_patch = lambda: workspace.patch
    reviewer = OmegaReviewer(database, invoke=lambda request: reply)
    review = reviewer(TASK, workspace, 'exec', workspace.patch, {'results': [result('1')]}, result('2'))
    assert review['status'] == expected
    assert len(connections) == 3  # schema creation, reservation and usage recording
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute('SELECT 1')
    database.unlink()
    assert not database.exists()


def test_budget_persists_across_reviewer_instances(tmp_path):
    database = tmp_path / 'budget.sqlite'
    workspace = WorkspaceDouble()
    workspace.changed = True
    workspace.generate_patch = lambda: workspace.patch
    calls = []
    def invoke(request):
        calls.append(request)
        return response()
    first = OmegaReviewer(database, invoke=invoke, max_requests=1)
    assert first(TASK, workspace, 'exec', workspace.patch, {'results': [result('1')]}, result('2'))['status'] == 'passed'
    second = OmegaReviewer(database, invoke=invoke, max_requests=1)
    assert second(TASK, workspace, 'exec', workspace.patch, {'results': [result('1')]}, result('2'))['status'] == 'not_executed'
    assert len(calls) == 1
    with closing(sqlite3.connect(database)) as db:
        assert db.execute('SELECT requests, reserved_tokens, input_tokens, output_tokens FROM reviewer_budget').fetchone() == (1, 4096, 100, 20)
    database.unlink()


def test_failed_reservation_rolls_back_and_closes_connection(tmp_path, monkeypatch):
    database = tmp_path / 'budget.sqlite'
    reviewer = OmegaReviewer(database, invoke=lambda request: response())
    connect = sqlite3.connect
    connections = []
    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith('UPDATE reviewer_budget SET requests='):
                raise sqlite3.OperationalError('simulated reservation failure')
            return super().execute(sql, *args)
    def failing_connect(*args, **kwargs):
        connection = connect(*args, **kwargs, factory=FailingConnection)
        connections.append(connection)
        return connection
    monkeypatch.setattr(sqlite3, 'connect', failing_connect)
    with pytest.raises(sqlite3.OperationalError):
        reviewer._reserve()
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute('SELECT 1')
    with closing(connect(database)) as db:
        assert db.execute('SELECT COUNT(*) FROM reviewer_budget').fetchone() == (0,)
    database.unlink()


@pytest.mark.parametrize('enabled', [False, True])
def test_proxy_environment_is_explicitly_opted_in(tmp_path, monkeypatch, enabled):
    monkeypatch.setenv('GROQ_API_KEY', 'example-groq-secret')
    monkeypatch.setenv('HTTPS_PROXY', 'http://' + 'proxy-user' + ':' + 'proxy-password' + '@proxy.invalid:8080')
    monkeypatch.setenv('NODE_USE_ENV_PROXY', '1')
    monkeypatch.setenv('NO_PROXY', 'localhost,127.0.0.1')
    monkeypatch.setenv('HTTP_PROXY', 'http://untrusted.invalid')
    monkeypatch.setenv('NODE_OPTIONS', '--untrusted-option')
    if enabled:
        monkeypatch.setenv('NIGHTOPS_REVIEW_INHERIT_PROXY', '1')
    else:
        monkeypatch.delenv('NIGHTOPS_REVIEW_INHERIT_PROXY', raising=False)
    captured = {}
    def run(args, **kwargs):
        captured.update(kwargs['env'])
        return SimpleNamespace(returncode=0, stdout=b'{}', stderr=b'')
    monkeypatch.setattr(subprocess, 'run', run)
    reviewer = OmegaReviewer(tmp_path / 'budget.sqlite')
    assert reviewer._invoke({}) == {}
    assert captured['GROQ_API_KEY'] == 'example-groq-secret'
    for name in ('HTTPS_PROXY', 'NODE_USE_ENV_PROXY', 'NO_PROXY'):
        assert (name in captured) is enabled
    if enabled:
        assert captured['HTTPS_PROXY'] == 'http://' + 'proxy-user' + ':' + 'proxy-password' + '@proxy.invalid:8080'
        assert captured['NODE_USE_ENV_PROXY'] == '1'
        assert captured['NO_PROXY'] == 'localhost,127.0.0.1'
    assert 'HTTP_PROXY' not in captured and 'NODE_OPTIONS' not in captured
    assert 'NIGHTOPS_REVIEW_INHERIT_PROXY' not in captured


def test_proxy_and_api_credentials_are_not_logged_or_returned(tmp_path, monkeypatch, capsys, caplog):
    monkeypatch.setenv('GROQ_API_KEY', 'example-groq-secret')
    monkeypatch.setenv('HTTPS_PROXY', 'http://' + 'proxy-user' + ':' + 'proxy-password' + '@proxy.invalid:8080')
    monkeypatch.setenv('NIGHTOPS_REVIEW_INHERIT_PROXY', '1')
    def run(args, **kwargs):
        return SimpleNamespace(returncode=1, stdout=b'',
                               stderr=b'example-groq-secret proxy-user proxy-password')
    monkeypatch.setattr(subprocess, 'run', run)
    reviewer = OmegaReviewer(tmp_path / 'budget.sqlite')
    assert reviewer._invoke({}) == {'error': 'unavailable'}
    captured = capsys.readouterr()
    output = captured.out + captured.err + caplog.text
    assert all(secret not in output for secret in ('example-groq-secret', 'proxy-user', 'proxy-password'))

    leaked = response()
    leaked['raw'] = json.dumps({'verdict': 'PASS', 'summary': 'proxy-password',
                                'identified_risks': [], 'recommended_action': 'Inspect changes'})
    workspace, value = setup_review(tmp_path, lambda request: leaked)
    assert value['review']['status'] == 'not_executed'
    assert 'proxy-password' not in json.dumps(value)


def test_changed_patch_after_provider_response_is_pending(tmp_path):
    workspace = WorkspaceDouble()
    workspace.changed = True
    workspace.generate_patch = lambda: b'changed'
    reviewer = OmegaReviewer(tmp_path / 'budget.sqlite', invoke=lambda request: response())
    assert reviewer(TASK, workspace, 'exec', workspace.patch, {'results': [result('1')]}, result('2'))['status'] == 'not_executed'

def test_exact_css_review_compacts_only_unchanged_context_and_binds_full_patch(tmp_path):
    target='backend/shift.html'
    issue={'key':'AaKJr6N0mly3cZBwKoJb','rule':'css:S4649','file':target,'line':4}
    task=RepairTask(issue['key'],(target,),'Add generic serif',('Reanalyse',),
                    ('backend_pytest',),True,json.dumps(issue))
    class HtmlWorkspace(WorkspaceDouble):
        original='outside-'+'x'*1200+'\n'+'em{font-family:Georgia;color:#bcdbff}\n'+'outside-'+'y'*1200+'\n'
        candidate=original.replace('Georgia;', 'Georgia, serif;')
        def baseline_source(self,_):return self.original,hashlib.sha256(self.original.encode()).hexdigest()
        def proposal_source(self,_):return self.candidate,hashlib.sha256(self.candidate.encode()).hexdigest()
        def inspect_changes(self):return [target]
        def generate_patch(self):return ''.join(difflib.unified_diff(self.original.splitlines(True),self.candidate.splitlines(True),'a/'+target,'b/'+target)).encode()
        def validate_patch(self,patch):assert self.generate_patch()==patch
    ws=HtmlWorkspace()
    seen=[]
    reviewer=OmegaReviewer(tmp_path/'budget.sqlite',invoke=lambda req:(seen.append(req) or response()))
    before={'status':'passed','base_commit':ws.base_commit,'execution_id':'exec','image_id':result('1')['image_id'],'snapshot_digest':'1'*64,'results':[result('1')]}
    patch=ws.generate_patch()
    assert len(patch)>2560
    value=reviewer(task,ws,'exec',patch,before,result('2'))
    assert value['status']=='passed' and value['patch_digest']==hashlib.sha256(patch).hexdigest()
    payload=json.loads(seen[0]['input'])
    assert payload['full_patch_sha256']==value['patch_digest']
    assert payload['baseline_source_sha256']==ws.baseline_source(target)[1]
    assert payload['candidate_source_sha256']==ws.proposal_source(target)[1]
    assert '-em{font-family:Georgia;color:#bcdbff}' in payload['diff']
    assert '+em{font-family:Georgia, serif;color:#bcdbff}' in payload['diff']
    assert 'outside-' not in payload['diff']
    ws.candidate += '<script>unrelated()</script>'
    value=reviewer(task,ws,'exec2',ws.generate_patch(),before,result('2'))
    assert value['status']=='not_executed' and len(seen)==1
