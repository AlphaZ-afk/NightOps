"""Offline verifier contract tests and opt-in Docker integration tests."""
import hashlib
import os
from pathlib import Path
import subprocess

import pytest

try:
    from backend.patch_verifier import DockerPatchVerifier, is_approved
    from backend.tirion_worker import RepairTask
    from backend.repair_workspace import RepairWorkspace
    from backend.worker_orchestrator import WorkerOrchestrator, StateConflict
except ModuleNotFoundError:
    from patch_verifier import DockerPatchVerifier, is_approved
    from tirion_worker import RepairTask
    from repair_workspace import RepairWorkspace
    from worker_orchestrator import WorkerOrchestrator, StateConflict


IMAGE = 'sha256:' + 'a' * 64
FILES = ['backend/core.py', 'backend/test_core.py']
TASK = RepairTask('issue', ('backend/core.py',), 'Repair', ('backend_pytest',))


def result(snapshot, **overrides):
    value = {'command_id': 'backend_pytest', 'image_id': IMAGE, 'snapshot_digest': snapshot * 64,
             'exit_code': 0, 'duration_seconds': 1.0, 'output': '2 passed', 'status': 'passed',
             'timed_out': False, 'cancelled': False, 'cleanup_ok': True}
    value.update(overrides)
    return value


class WorkspaceDouble:
    base_commit = 'b' * 40
    path = Path('/fake/worktree')
    changed = False
    patch = b'patch'

    def inspect_changes(self):
        return ['backend/core.py'] if self.changed else []

    def validate_patch(self, patch):
        if patch != self.patch:
            raise ValueError('invalid patch')


class RunnerDouble:
    def __init__(self, outcomes):
        self.outcomes = iter(outcomes)
        self.calls = []
        self.cancelled = False

    def image_identity(self):
        return IMAGE

    def run(self, command_id, path, files, **kwargs):
        self.calls.append((command_id, path, tuple(files), kwargs))
        return next(self.outcomes)

    def cancel(self):
        self.cancelled = True


def reviewer(task, workspace, execution_id, patch, baseline, result):
    return {'status': 'passed', 'base_commit': workspace.base_commit,
            'execution_id': execution_id, 'patch_digest': hashlib.sha256(patch).hexdigest()}


def test_baseline_and_repair_bind_identical_image_command_and_independent_review():
    workspace = WorkspaceDouble()
    runner = RunnerDouble([result('1'), result('2')])
    verifier = DockerPatchVerifier(FILES, runner=runner, reviewer=reviewer)
    baseline = verifier.baseline(TASK, workspace, 'exec')
    workspace.changed = True
    value = verifier.verify(TASK, workspace, 'exec', workspace.patch, baseline)
    assert baseline['status'] == 'passed'
    assert value['status'] == 'passed'
    assert is_approved(value, TASK, workspace.base_commit, 'exec', hashlib.sha256(workspace.patch).hexdigest())
    assert len(runner.calls) == 2 and runner.calls[0][:3] == runner.calls[1][:3]
    assert runner.calls[0][3]['timeout'] == runner.calls[1][3]['timeout']
    assert baseline['snapshot_digest'] != value['results'][0]['snapshot_digest']
    assert all(call[3]['image_id'] == IMAGE for call in runner.calls)


def test_docker_success_does_not_replace_review():
    workspace = WorkspaceDouble()
    verifier = DockerPatchVerifier(FILES, runner=RunnerDouble([result('1'), result('2')]))
    baseline = verifier.baseline(TASK, workspace, 'exec')
    workspace.changed = True
    value = verifier.verify(TASK, workspace, 'exec', workspace.patch, baseline)
    assert value['status'] == 'passed'
    assert value['review']['status'] == 'not_executed'
    assert not is_approved(value, TASK, workspace.base_commit, 'exec', hashlib.sha256(workspace.patch).hexdigest())


@pytest.mark.parametrize('override', [
    {'status': 'failed', 'exit_code': 1}, {'timed_out': True}, {'cancelled': True},
    {'cleanup_ok': False}, {'image_id': 'sha256:' + 'b' * 64}, {'snapshot_digest': None},
    {'exit_code': None}, {'output': 'no summary'}, {'output': '1 passed'},
])
def test_repair_rejects_regression_and_incomplete_evidence(override):
    workspace = WorkspaceDouble()
    verifier = DockerPatchVerifier(FILES, runner=RunnerDouble([result('1'), result('2', **override)]), reviewer=reviewer)
    baseline = verifier.baseline(TASK, workspace, 'exec')
    workspace.changed = True
    value = verifier.verify(TASK, workspace, 'exec', workspace.patch, baseline)
    assert value['status'] == 'failed'
    assert not is_approved(value, TASK, workspace.base_commit, 'exec', hashlib.sha256(workspace.patch).hexdigest())


def test_failed_or_stale_baseline_blocks_repair_and_cancellation_forwarded():
    workspace = WorkspaceDouble()
    runner = RunnerDouble([result('1', timed_out=True)])
    verifier = DockerPatchVerifier(FILES, runner=runner)
    baseline = verifier.baseline(TASK, workspace, 'exec')
    assert baseline['status'] == 'failed'
    workspace.changed = True
    assert verifier.verify(TASK, workspace, 'exec', workspace.patch, baseline)['status'] == 'failed'
    assert len(runner.calls) == 1
    verifier.cancel('exec')
    assert not runner.cancelled  # no active container to cancel


def test_missing_docker_binding_and_stale_baseline_are_rejected():
    workspace = WorkspaceDouble()
    runner = RunnerDouble([result('1'), result('2')])
    verifier = DockerPatchVerifier(FILES, runner=runner, reviewer=reviewer)
    baseline = verifier.baseline(TASK, workspace, 'exec')
    workspace.changed = True
    stale = dict(baseline, execution_id='previous')
    assert verifier.verify(TASK, workspace, 'exec', workspace.patch, stale)['status'] == 'failed'
    value = verifier.verify(TASK, workspace, 'exec', workspace.patch, baseline)
    value.pop('provider')
    assert not is_approved(value, TASK, workspace.base_commit, 'exec', hashlib.sha256(workspace.patch).hexdigest())


def test_unrecognized_criteria_and_dirty_baseline_fail_closed():
    workspace = WorkspaceDouble()
    runner = RunnerDouble([])
    verifier = DockerPatchVerifier(FILES, runner=runner)
    other = RepairTask('issue', ('backend/core.py',), 'Repair', ('Run tests',))
    assert verifier.baseline(other, workspace, 'exec')['status'] == 'failed'
    workspace.changed = True
    assert verifier.baseline(TASK, workspace, 'exec')['status'] == 'failed'
    assert not runner.calls


def test_frontend_task_cannot_use_backend_pytest():
    runner = RunnerDouble([])
    verifier = DockerPatchVerifier(FILES, runner=runner)
    task = RepairTask('issue', ('app/page.tsx',), 'Repair', ('Check UI',),
                      ('backend_pytest',), True)
    assert verifier.baseline(task, WorkspaceDouble(), 'exec')['status'] == 'failed'
    assert not runner.calls


def test_sonar_reanalysis_is_independent_of_passing_tests_and_review():
    task = RepairTask('issue', ('backend/core.py',), 'Repair', ('Reanalyse issue',),
                      ('backend_pytest',), True)
    workspace = WorkspaceDouble()
    verifier = DockerPatchVerifier(FILES, runner=RunnerDouble([result('1'), result('2')]), reviewer=reviewer)
    baseline = verifier.baseline(task, workspace, 'exec')
    workspace.changed = True
    value = verifier.verify(task, workspace, 'exec', workspace.patch, baseline)
    digest = hashlib.sha256(workspace.patch).hexdigest()
    assert value['review']['status'] == 'passed'
    assert not is_approved(value, task, workspace.base_commit, 'exec', digest)
    value['sonar_reanalysis'] = {'status': 'passed', 'issue_id': task.issue_id,
                                 'base_commit': workspace.base_commit,
                                 'execution_id': 'exec', 'patch_digest': digest}
    assert is_approved(value, task, workspace.base_commit, 'exec', digest)
    value['sonar_reanalysis']['patch_digest'] = '0' * 64
    assert not is_approved(value, task, workspace.base_commit, 'exec', digest)


@pytest.mark.parametrize('missing', ['review', 'sonar_reanalysis'])
def test_pending_external_checks_resume_without_reexecuting_worker(tmp_path, missing):
    import json
    workspace = WorkspaceDouble()
    workspace.changed = False
    workspace.directory = tmp_path / 'workspace'
    workspace.create_workspace = lambda: workspace.path
    workspace.generate_patch = lambda: workspace.patch
    task = RepairTask('issue', ('backend/core.py',), 'Repair', ('Reanalyse issue',),
                      ('backend_pytest',), True)
    class Executor:
        calls = 0
        def execute(self, task, candidate, execution_id):
            self.calls += 1
            candidate.changed = True
        def cancel(self, execution_id):
            pass
    def reanalyzer(task, candidate, execution_id, patch, previous):
        return {'status': 'passed', 'issue_id': task.issue_id, 'base_commit': candidate.base_commit,
                'execution_id': execution_id, 'patch_digest': hashlib.sha256(patch).hexdigest()}

    executor = Executor()
    runner = RunnerDouble([result('1'), result('2')])
    verifier = DockerPatchVerifier(FILES, runner=runner,
                                   reviewer=None if missing == 'review' else reviewer,
                                   reanalyzer=reanalyzer)
    orchestrator = WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace, executor,
                                      verifier=verifier, workspace_recover=lambda directory: workspace)
    job_id = orchestrator.submit(task)
    orchestrator.dispatch(job_id)
    job = orchestrator.get(job_id)
    assert job['state'] == ('awaiting_review' if missing == 'review' else 'awaiting_reanalysis')
    assert executor.calls == 1
    assert json.loads(job['verification_evidence'])['sonar_reanalysis']['status'] == 'not_executed'
    with pytest.raises(StateConflict):
        orchestrator.approve(job_id, job['patch_digest'], job['execution_id'])
    if missing == 'review':
        verifier.reviewer = reviewer
    reopened = WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace, executor,
                                  verifier=verifier, workspace_recover=lambda directory: workspace)
    reopened.resume_verification(job_id)
    resumed = reopened.get(job_id)
    assert resumed['state'] == 'awaiting_approval'
    assert resumed['patch_digest'] == job['patch_digest']
    assert resumed['execution_id'] == job['execution_id']
    assert executor.calls == 1 and len(runner.calls) == 2
    reopened.approve(job_id, resumed['patch_digest'], resumed['execution_id'])
    assert reopened.delivery(job_id) == workspace.patch


def test_resume_rejects_changed_patch_without_executing_worker(tmp_path):
    workspace = WorkspaceDouble()
    workspace.changed = False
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
    verifier = DockerPatchVerifier(FILES, runner=RunnerDouble([result('1'), result('2')]))
    orchestrator = WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace, executor,
                                      verifier=verifier, workspace_recover=lambda directory: workspace)
    job_id = orchestrator.submit(TASK)
    orchestrator.dispatch(job_id)
    assert orchestrator.get(job_id)['state'] == 'awaiting_review'
    workspace.patch = b'tampered'
    with pytest.raises(StateConflict):
        orchestrator.resume_verification(job_id)
    assert orchestrator.get(job_id)['state'] == 'failed'
    assert executor.calls == 1


def test_injected_verifier_persists_evidence_and_requires_review_for_delivery(tmp_path):
    import json
    workspace = WorkspaceDouble()
    workspace.directory = tmp_path / 'workspace'
    workspace.create_workspace = lambda: workspace.path
    workspace.generate_patch = lambda: workspace.patch

    class Executor:
        def execute(self, task, candidate, execution_id):
            candidate.changed = True
        def cancel(self, execution_id):
            pass

    verifier = DockerPatchVerifier(FILES, runner=RunnerDouble([result('1'), result('2')]), reviewer=reviewer)
    orchestrator = WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace, Executor(),
                                      verifier=verifier, workspace_recover=lambda directory: workspace)
    job_id = orchestrator.submit(TASK)
    orchestrator.dispatch(job_id)
    job = orchestrator.get(job_id)
    assert job['state'] == 'awaiting_approval'
    stored = json.loads(job['verification_evidence'])
    assert stored['baseline']['snapshot_digest'] == '1' * 64
    assert stored['results'][0]['snapshot_digest'] == '2' * 64
    assert stored['baseline']['image_id'] == IMAGE
    orchestrator.approve(job_id, job['patch_digest'], job['execution_id'])
    assert orchestrator.delivery(job_id) == workspace.patch


@pytest.mark.docker_integration
@pytest.mark.skipif(os.environ.get('NIGHTOPS_DOCKER_INTEGRATION') != '1', reason='Docker integration is opt-in')
@pytest.mark.parametrize('new_value,expected', [('return 2', 'passed'), ('return 3', 'failed')])
def test_real_docker_baseline_and_repair(tmp_path, new_value, expected):
    repo = tmp_path / 'repo'
    (repo / 'backend').mkdir(parents=True)
    (repo / 'backend' / 'core.py').write_text('def value():\n    return 1\n', encoding='utf-8')
    (repo / 'backend' / 'test_core.py').write_text(
        'from core import value\ndef test_value():\n    assert value() in (1, 2)\n', encoding='utf-8')
    def git(*args):
        return subprocess.run(['git', '-C', str(repo), *args], check=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=30).stdout.decode().strip()
    git('init')
    git('add', 'backend/core.py', 'backend/test_core.py')
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'fixture')
    workspace = RepairWorkspace(repo, git('rev-parse', 'HEAD'), ['backend/core.py'], parent=tmp_path)
    workspace.create_workspace()
    try:
        verifier = DockerPatchVerifier(FILES)
        baseline = verifier.baseline(TASK, workspace, 'integration')
        assert baseline['status'] == 'passed', baseline
        (workspace.path / 'backend' / 'core.py').write_text('def value():\n    ' + new_value + '\n', encoding='utf-8')
        patch = workspace.generate_patch()
        value = verifier.verify(TASK, workspace, 'integration', patch, baseline)
        assert value['status'] == expected, value
        assert value['review']['status'] == 'not_executed'
    finally:
        workspace.cleanup_workspace()
