"""Offline proposal integration tests; Git only touches temporary fixture repositories."""
import hashlib
import io
import json
import subprocess
import threading

import pytest

try:
    from backend.tirion_proposal import IsolatedTirionTransport, TirionProposalExecutor, command, parse_response
    from backend.tirion_worker import RepairTask, WorkerDisabledError
    from backend.repair_workspace import RepairWorkspace, WorkspaceError
    from backend.worker_orchestrator import WorkerOrchestrator, StateConflict
    from backend.patch_verifier import DockerPatchVerifier
    from backend.test_patch_verifier import RunnerDouble, result, reviewer
except ModuleNotFoundError:
    from tirion_proposal import IsolatedTirionTransport, TirionProposalExecutor, command, parse_response
    from tirion_worker import RepairTask, WorkerDisabledError
    from repair_workspace import RepairWorkspace, WorkspaceError
    from worker_orchestrator import WorkerOrchestrator, StateConflict
    from patch_verifier import DockerPatchVerifier
    from test_patch_verifier import RunnerDouble, result, reviewer


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=30).stdout.decode().strip()


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / 'repo'
    (repo / 'backend').mkdir(parents=True)
    (repo / 'backend' / 'core.py').write_bytes(b'value = 1\n')
    (repo / 'backend' / 'test_core.py').write_bytes(b'def test_value():\n    assert True\n')
    git(repo, 'init')
    git(repo, 'add', 'backend/core.py', 'backend/test_core.py')
    git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'fixture')
    return repo, git(repo, 'rev-parse', 'HEAD')


def task():
    return RepairTask('issue', ('backend/core.py',), 'Update the value', ('Reanalyse',),
                      ('backend_pytest',), True,
                      json.dumps({'key': 'issue', 'file': 'backend/core.py', 'message': 'Update value'}))


def envelope(proposal):
    return json.dumps({'schema_version': 1, 'exit_code': 0, 'exit_classification': 'success',
                       'outcome': {'status': 'completed'}, 'structured_output': proposal}).encode()


class FakeTransport:
    def __init__(self, mutate=None):
        self.calls = []
        self.mutate = mutate
    def propose(self, request, *, timeout, cancellation_event):
        self.calls.append(request)
        data = json.loads(request['prompt'].split('\n', 1)[1])
        proposal = {'target_file': data['target_file'], 'source_sha256': data['source_sha256'],
                    'original_text': 'value = 1', 'replacement_text': 'value = 2',
                    'repair_explanation': 'Update value', 'expected_outcome': 'Correct value'}
        if self.mutate:
            self.mutate(proposal)
        return envelope(proposal)
    def cancel(self, execution_id):
        pass


def test_fake_proposal_to_real_worktree_and_verification_checkpoint(repository, tmp_path):
    repo, base = repository
    original = (repo / 'backend' / 'core.py').read_bytes()
    workspaces = []
    def factory(task):
        workspace = RepairWorkspace(repo, base, list(task.permitted_paths), parent=tmp_path)
        workspaces.append(workspace)
        return workspace
    transport = FakeTransport()
    executor = TirionProposalExecutor(transport)
    runner = RunnerDouble([result('1'), result('2')])
    verifier = DockerPatchVerifier(['backend/core.py', 'backend/test_core.py'], runner=runner, reviewer=reviewer)
    orchestrator = WorkerOrchestrator(tmp_path / 'jobs.sqlite', factory, executor, verifier=verifier,
                                      workspace_recover=lambda directory: RepairWorkspace.recover(directory, repo))
    job_id = orchestrator.submit(task())
    try:
        orchestrator.dispatch(job_id)
        job = orchestrator.get(job_id)
        evidence = json.loads(job['verification_evidence'])
        assert job['state'] == 'awaiting_reanalysis'
        assert evidence['baseline']['status'] == 'passed' and evidence['results'][0]['status'] == 'passed'
        assert evidence['review']['status'] == 'passed' and evidence['sonar_reanalysis']['status'] == 'not_executed'
        patch = workspaces[0].generate_patch()
        assert b'-value = 1' in patch and b'+value = 2' in patch
        assert job['patch_digest'] == hashlib.sha256(patch).hexdigest()
        assert (repo / 'backend' / 'core.py').read_bytes() == original
        assert len(transport.calls) == 1 and len(runner.calls) == 2
        with pytest.raises(StateConflict):
            orchestrator.dispatch(job_id)
        with pytest.raises(StateConflict):
            orchestrator.approve(job_id, job['patch_digest'], job['execution_id'])
    finally:
        if workspaces and workspaces[0].path is not None:
            workspaces[0].cleanup_workspace()


@pytest.mark.parametrize('mutation', [
    lambda p: p.update(target_file='backend/other.py'),
    lambda p: p.update(source_sha256='0' * 64),
    lambda p: p.update(original_text='missing'),
    lambda p: p.update(replacement_text='x' * 40000),
])
def test_invalid_proposals_leave_worktree_unchanged(repository, tmp_path, mutation):
    repo, base = repository
    workspace = RepairWorkspace(repo, base, ['backend/core.py'], parent=tmp_path)
    workspace.create_workspace()
    try:
        with pytest.raises(ValueError):
            TirionProposalExecutor(FakeTransport(mutation)).execute(task(), workspace, 'exec')
        assert workspace.inspect_changes() == []
    finally:
        workspace.cleanup_workspace()


def test_stale_and_ambiguous_replacements_are_rejected(repository, tmp_path):
    repo, base = repository
    workspace = RepairWorkspace(repo, base, ['backend/core.py'], parent=tmp_path)
    workspace.create_workspace()
    try:
        source, digest = workspace.proposal_source('backend/core.py')
        with pytest.raises(WorkspaceError):
            workspace.apply_proposal('backend/core.py', 'value', 'other', '0' * 64)
        with pytest.raises(WorkspaceError):
            workspace.apply_proposal('backend/core.py', '', 'other', digest)
        with pytest.raises(WorkspaceError):
            workspace.apply_proposal('backend/core.py', ' ', 'other', digest)
        with pytest.raises(WorkspaceError):
            workspace.apply_proposal('backend/other.py', source, 'other', digest)
        assert workspace.inspect_changes() == []
    finally:
        workspace.cleanup_workspace()


def test_cancelled_proposal_never_changes_worktree(repository, tmp_path):
    repo, base = repository
    workspace = RepairWorkspace(repo, base, ['backend/core.py'], parent=tmp_path)
    workspace.create_workspace()
    class CancellingTransport(FakeTransport):
        def propose(self, request, *, timeout, cancellation_event):
            response = super().propose(request, timeout=timeout, cancellation_event=cancellation_event)
            cancellation_event.set()
            return response
    try:
        with pytest.raises(WorkerDisabledError):
            TirionProposalExecutor(CancellingTransport()).execute(task(), workspace, 'exec')
        assert workspace.inspect_changes() == []
    finally:
        workspace.cleanup_workspace()


def test_cli_is_disabled_and_arguments_never_approve_permissions():
    args = command()
    assert args[args.index('--prompt-permission-mode') + 1] == 'fail-on-ask'
    assert args[args.index('--deny-tool') + 1] == '*'
    assert '--output-schema' in args and '--prompt' in args
    assert args[args.index('--shell-sandbox') + 1] == 'required'
    with pytest.raises(WorkerDisabledError):
        TirionProposalExecutor().transport.propose({}, timeout=1, cancellation_event=None)


def test_live_transport_is_opt_in_and_preflight_never_launches(tmp_path, monkeypatch):
    executable = tmp_path / 'tirion'
    executable.write_text('not executed')
    monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: pytest.fail('unexpected process'))
    request = {'prompt': 'synthetic', 'execution_id': 'exec'}
    for enabled in (False, True):
        with pytest.raises(WorkerDisabledError):
            IsolatedTirionTransport(executable, enabled=enabled).propose(
                request, timeout=1, cancellation_event=threading.Event())


class FakeProcess:
    def __init__(self, stdout=b'{}', stderr=b'', returncode=0):
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode = returncode
        self.pid = 12345
        self.killed = False
    def poll(self):
        return self.returncode
    def wait(self, timeout=None):
        return self.returncode
    def kill(self):
        self.killed = True


def permitted_test_transport(tmp_path, monkeypatch, process):
    executable = tmp_path / 'tirion'
    executable.write_text('not executed')
    transport = IsolatedTirionTransport(executable, enabled=True)
    # Simulated preflight exercises infrastructure only; it does not establish isolation.
    monkeypatch.setattr(transport, '_preflight', lambda: None)
    monkeypatch.setattr(transport, '_platform_supported', lambda: True)
    monkeypatch.setattr(transport, '_terminate_group', lambda child: setattr(child, 'killed', True))
    calls = []
    monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: calls.append((args, kwargs)) or process)
    return transport, calls


def test_transport_uses_fixed_arguments_and_minimal_environment(tmp_path, monkeypatch):
    monkeypatch.setenv('GROQ_API_KEY', 'must-not-inherit')
    monkeypatch.setenv('HTTPS_PROXY', 'must-not-inherit')
    monkeypatch.setenv('TIRION_BUILD_PROVIDER_PROFILE', 'must-not-inherit')
    process = FakeProcess()
    transport, calls = permitted_test_transport(tmp_path, monkeypatch, process)
    result = transport.propose({'prompt': 'synthetic', 'execution_id': 'exec',
                                'command': ['untrusted']}, timeout=2, cancellation_event=threading.Event())
    assert result == b'{}' and process.killed
    args, options = calls[0]
    assert args[0] == command(str(transport.executable), 2)
    assert options['shell'] is False and options['start_new_session'] is True
    assert set(options['env']) == {'PATH', 'HOME', 'TIRION_HOME', 'TMPDIR'}
    assert 'must-not-inherit' not in str(options['env'])


def test_transport_rejects_oversized_output_and_sanitizes_failure(tmp_path, monkeypatch, capsys):
    process = FakeProcess(stdout=b'x' * 65537, stderr=b'private-secret')
    transport, _ = permitted_test_transport(tmp_path, monkeypatch, process)
    with pytest.raises(WorkerDisabledError) as error:
        transport.propose({'prompt': 'synthetic', 'execution_id': 'exec'}, timeout=2,
                          cancellation_event=threading.Event())
    assert process.killed and 'private-secret' not in str(error.value)
    assert 'private-secret' not in (capsys.readouterr().out + capsys.readouterr().err)


def test_transport_timeout_and_cancellation_terminate_group(tmp_path, monkeypatch):
    process = FakeProcess(returncode=None)
    transport, calls = permitted_test_transport(tmp_path, monkeypatch, process)
    with pytest.raises(WorkerDisabledError, match='timed out'):
        transport.propose({'prompt': 'synthetic', 'execution_id': 'exec'}, timeout=1,
                          cancellation_event=threading.Event())
    assert process.killed
    transport.cancel('other')
    with pytest.raises(WorkerDisabledError, match='cancelled'):
        transport.propose({'prompt': 'synthetic', 'execution_id': 'other'}, timeout=1,
                          cancellation_event=threading.Event())
    assert len(calls) == 1


def test_active_transport_cancellation_stops_process(tmp_path, monkeypatch):
    process = FakeProcess(returncode=None)
    transport, calls = permitted_test_transport(tmp_path, monkeypatch, process)
    started = threading.Event()
    failures = []
    def popen(*args, **kwargs):
        calls.append((args, kwargs))
        started.set()
        return process
    monkeypatch.setattr(subprocess, 'Popen', popen)
    def invoke():
        try:
            transport.propose({'prompt': 'synthetic', 'execution_id': 'active'}, timeout=2,
                              cancellation_event=threading.Event())
        except WorkerDisabledError as error:
            failures.append(str(error))
    thread = threading.Thread(target=invoke)
    thread.start()
    assert started.wait(1)
    transport.cancel('active')
    thread.join(3)
    assert not thread.is_alive() and process.killed
    assert failures == ['Proposal cancelled']


def test_result_json_rejects_duplicate_keys_and_incomplete_output():
    with pytest.raises(ValueError):
        parse_response(b'{"schema_version":1,"schema_version":1}', 'backend/core.py', '0' * 64, 'x')
    with pytest.raises(ValueError):
        parse_response(b'{"schema_version":1,"outcome":{"status":"incomplete"}}', 'backend/core.py', '0' * 64, 'x')
