"""Offline proposal integration tests; Git only touches temporary fixture repositories."""
import hashlib
import io
import json
import subprocess
import threading

import pytest

try:
    from backend.tirion_proposal import IsolatedTirionTransport, TirionProposalExecutor, NoChangeProposal, command, parse_response
    from backend.tirion_worker import RepairTask, WorkerDisabledError
    from backend.repair_workspace import RepairWorkspace, WorkspaceError
    from backend.worker_orchestrator import WorkerOrchestrator, StateConflict
    from backend.patch_verifier import DockerPatchVerifier
    from backend.test_patch_verifier import RunnerDouble, result, reviewer
except ModuleNotFoundError:
    from tirion_proposal import IsolatedTirionTransport, TirionProposalExecutor, NoChangeProposal, command, parse_response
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
        explanation = next(e['details'] for e in orchestrator.events(job_id) if e['event'] == 'proposal_explanation')
        assert explanation['repair_explanation'] == 'Update value'
        assert explanation['expected_outcome'] == 'Correct value'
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


@pytest.mark.parametrize('persistent_lock', [False, True])
def test_v4_identity_proposal_real_worktree_and_checkpoint_sharing_violation(tmp_path, monkeypatch, persistent_lock):
    try:
        from backend import repair_demo as demo, repair_workspace as workspace_module
    except ModuleNotFoundError:
        import repair_demo as demo
        import repair_workspace as workspace_module
    repo = tmp_path / 'fixture'
    (repo / 'backend').mkdir(parents=True)
    (repo / 'backend/core.py').write_bytes(demo.SOURCE)
    (repo / 'backend/test_core.py').write_bytes(demo.TEST)
    git(repo, 'init')
    git(repo, 'add', 'backend/core.py', 'backend/test_core.py')
    git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'fixture')
    base = git(repo, 'rev-parse', 'HEAD')
    workspaces = []
    flag = {'validating': False, 'locks': 0}
    replace = workspace_module.os.replace
    def locking_replace(source, destination):
        if flag['validating'] and (persistent_lock or flag['locks'] == 0):
            flag['locks'] += 1
            error = PermissionError(13, 'private lock details')
            error.winerror = 32
            raise error
        return replace(source, destination)
    monkeypatch.setattr(workspace_module.os, 'replace', locking_replace)
    monkeypatch.setattr(workspace_module.time, 'sleep', lambda delay: None)
    def factory(task):
        workspace = RepairWorkspace(repo, base, list(task.permitted_paths), parent=tmp_path)
        save = workspace._save
        def checkpoint(event):
            flag['validating'] = event == 'patch_validated'
            try:
                return save(event)
            finally:
                flag['validating'] = False
        workspace._save = checkpoint
        workspaces.append(workspace)
        return workspace
    class V4Transport:
        def __init__(self):
            self.calls = []
        def propose(self, request, *, timeout, cancellation_event):
            self.calls.append(request)
            data = json.loads(request['prompt'].split('\n', 1)[1])
            replacement = ('def eligible(flag):\n    return flag is True\n' if len(self.calls) == 1
                           else 'def eligible(flag):\n    return flag == 1\n')
            return envelope({'target_file': data['target_file'], 'source_sha256': data['source_sha256'],
                             'original_text': data['source'], 'replacement_text': replacement,
                             'repair_explanation': 'Adjust fixture', 'expected_outcome': 'Preserve behavior'})
        def cancel(self, execution_id):
            pass
    transport = V4Transport()
    failed = result('2', status='failed', exit_code=1, output='1 failed, 7 passed; failed fixture cases: one')
    runner = RunnerDouble([result('1', output='8 passed'), failed, result('3', output='8 passed')])
    verifier = DockerPatchVerifier(demo.FILES, runner=runner)
    orchestrator = WorkerOrchestrator(tmp_path / 'jobs.sqlite', factory, TirionProposalExecutor(transport), verifier=verifier)
    finding = dict(demo.FINDING)
    repair_task = RepairTask(finding['key'], ('backend/core.py',), finding['message'],
                             ('Reanalyse',), ('backend_pytest',), True, json.dumps(finding))
    job_id = orchestrator.submit(repair_task)
    try:
        if persistent_lock:
            with pytest.raises(WorkspaceError):
                orchestrator.dispatch(job_id)
            events = orchestrator.events(job_id)
            diagnostic = next(e['details'] for e in events if e['event'] == 'failure_diagnostic')
            assert diagnostic['stage'] == 'checkpoint_persistence' and diagnostic['category'] == 'sharing_violation'
            assert diagnostic['context_stage'] == 'patch_validation'
            assert 'private lock details' not in json.dumps(events)
            assert orchestrator.get(job_id)['state'] == 'failed'
            assert len(transport.calls) == 1 and len(runner.calls) == 1 and flag['locks'] == 3
            state = json.loads((workspaces[0].directory / 'state.json').read_text())
            assert sum(e['event'] == 'patch_generated' for e in state['events']) == 2
            assert not any(e['event'] == 'patch_validated' for e in state['events'])
        else:
            orchestrator.dispatch(job_id)
            assert orchestrator.get(job_id)['state'] == 'awaiting_review'
            assert len(transport.calls) == 2 and len(runner.calls) == 3 and flag['locks'] == 1
            feedback = json.loads(transport.calls[1]['prompt'].split('\n', 1)[1])['verification_feedback']
            assert 'failed fixture cases: one' in feedback['failed_checks'][0]['summary']
            assert any(e['event'] == 'patch_validated' for e in workspaces[0].events)
        assert (repo / 'backend/core.py').read_bytes() == demo.SOURCE
    finally:
        if workspaces and workspaces[0].path is not None:
            workspaces[0].cleanup_workspace()


def test_invalid_proposal_notifies_diagnostic_transport(repository, tmp_path):
    repo, base = repository
    workspace = RepairWorkspace(repo, base, ['backend/core.py'], parent=tmp_path)
    workspace.create_workspace()
    class NotingTransport(FakeTransport):
        def __init__(self):
            super().__init__(lambda proposal: proposal.update(target_file='wrong.py'))
            self.rejected = []
        def note_invalid_response(self, request):
            self.rejected.append(request['execution_id'])
    transport = NotingTransport()
    try:
        with pytest.raises(ValueError):
            TirionProposalExecutor(transport).execute(task(), workspace, 'exec')
        assert transport.rejected == ['exec']
        assert workspace.inspect_changes() == []
    finally:
        workspace.cleanup_workspace()


def test_fixture_actual_outcomes_are_only_reported_for_recognized_source():
    try:
        from backend.tirion_proposal import _fixture_behavior
        from backend.repair_demo import SOURCE
    except ModuleNotFoundError:
        from tirion_proposal import _fixture_behavior
        from repair_demo import SOURCE
    feedback = {'failed_checks': [{'summary': '2 failed, 6 passed; failed fixture cases: two, nonempty_string'}]}
    result = _fixture_behavior(SOURCE.decode(), 'def eligible(flag):\n    return arbitrary(flag)\n', feedback)
    assert len(result['requirements']) == 8 and result['failed_case_outcomes'] == []
    assert _fixture_behavior('different original', 'def eligible(flag):\n    return bool(flag)\n', feedback) is None


def test_no_change_is_distinct_but_other_validation_still_applies():
    source = 'value = 1'
    digest = hashlib.sha256(source.encode()).hexdigest()
    proposal = {'target_file': 'backend/core.py', 'source_sha256': digest,
                'original_text': source, 'replacement_text': source,
                'repair_explanation': 'No change', 'expected_outcome': 'No change'}
    with pytest.raises(NoChangeProposal):
        parse_response(envelope(proposal), 'backend/core.py', digest, source)
    proposal['target_file'] = 'backend/other.py'
    with pytest.raises(ValueError) as caught:
        parse_response(envelope(proposal), 'backend/core.py', digest, source)
    assert not isinstance(caught.value, NoChangeProposal)


def test_baseline_source_stays_immutable_after_worktree_edit(repository, tmp_path):
    repo, base = repository
    workspace = RepairWorkspace(repo, base, ['backend/core.py'], parent=tmp_path)
    workspace.create_workspace()
    try:
        source, digest = workspace.proposal_source('backend/core.py')
        workspace.apply_proposal('backend/core.py', 'value = 1', 'value = 2', digest)
        baseline, baseline_digest = workspace.baseline_source('backend/core.py')
        assert baseline == source == 'value = 1\n'
        assert baseline_digest == digest
        assert workspace.proposal_source('backend/core.py')[0] == 'value = 2\n'
        with pytest.raises(WorkspaceError):
            workspace.baseline_source('backend/test_core.py')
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
