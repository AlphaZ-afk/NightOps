"""Offline verifier contract tests and opt-in Docker integration tests."""
import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

try:
    from backend.patch_verifier import DockerPatchVerifier, is_approved
    from backend.tirion_worker import RepairTask
    from backend.repair_workspace import RepairWorkspace
    from backend.worker_orchestrator import WorkerOrchestrator, StateConflict, _outcome
except ModuleNotFoundError:
    from patch_verifier import DockerPatchVerifier, is_approved
    from tirion_worker import RepairTask
    from repair_workspace import RepairWorkspace
    from worker_orchestrator import WorkerOrchestrator, StateConflict, _outcome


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
        self.snapshot_value = '2' * 64
        self.snapshot_calls = []
        self.image_value = IMAGE

    def snapshot_digest(self, path, files):
        self.snapshot_calls.append((path, tuple(files)))
        return self.snapshot_value

    def image_identity(self):
        return self.image_value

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



def test_exact_guarded_html_verification_and_unrelated_changes_refused():
    target = 'backend/shift.html'
    contract = 'backend/test_shift_html_contract.py'
    issue = 'AaKJr6N0mly3cZBwKoJb'
    finding = {'key': issue, 'rule': 'css:S4649', 'file': target, 'line': 4}
    task = RepairTask(issue, (target,), 'Generic serif fallback', ('Reanalyse',),
                      ('backend_pytest',), True, json.dumps(finding))
    class HtmlWorkspace(WorkspaceDouble):
        source = '<style>em{font-family:Georgia;color:#bcdbff}</style>'
        current = source
        def baseline_source(self, name):
            return self.source, hashlib.sha256(self.source.encode()).hexdigest()
        def proposal_source(self, name):
            return self.current, hashlib.sha256(self.current.encode()).hexdigest()
        def inspect_changes(self):
            return [target] if self.current != self.source else []
    workspace = HtmlWorkspace()
    runner = RunnerDouble([result('1'), result('2')])
    verifier = DockerPatchVerifier([target, contract], runner=runner, reviewer=reviewer)
    baseline = verifier.baseline(task, workspace, 'exec')
    assert baseline['status'] == 'passed'
    workspace.current = workspace.source.replace('Georgia;', 'Georgia, serif;')
    evidence = verifier.verify(task, workspace, 'exec', workspace.patch, baseline)
    assert evidence['status'] == 'passed' and evidence['review']['status'] == 'passed'
    assert not is_approved(evidence, task, workspace.base_commit, 'exec', hashlib.sha256(workspace.patch).hexdigest())
    assert len(runner.calls) == 2 and runner.calls[0][:3] == runner.calls[1][:3]
    workspace.current += '<script>unexpected()</script>'
    assert verifier.verify(task, workspace, 'exec', workspace.patch, baseline)['status'] == 'failed'
    assert len(runner.calls) == 2
    workspace.current = workspace.source
    for invalid in (
        RepairTask(issue, (target,), 'Repair', ('Reanalyse',), ('backend_pytest',), False, json.dumps(finding)),
        RepairTask(issue, (target,), 'Repair', ('Reanalyse',), ('backend_pytest',), True, json.dumps({**finding, 'line': 5})),
        RepairTask(issue, ('backend/other.html',), 'Repair', ('Reanalyse',), ('backend_pytest',), True, json.dumps(finding)),
    ):
        assert verifier.baseline(invalid, workspace, 'exec')['status'] == 'failed'
    assert DockerPatchVerifier([target], runner=RunnerDouble([])).baseline(task, workspace, 'exec')['status'] == 'failed'
    assert len(runner.calls) == 2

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


@pytest.mark.parametrize('override', [
    {'exit_code': 2, 'output': '1 failed'},
    {'exit_code': 1, 'output': '0 failed'},
    {'exit_code': 1, 'output': '1 failed', 'snapshot_digest': '1' * 64},
    {'exit_code': 1, 'output': '1 failed', 'timed_out': True},
])
def test_non_actionable_docker_failures_do_not_trigger_correction(override):
    workspace = WorkspaceDouble()
    verifier = DockerPatchVerifier(FILES, runner=RunnerDouble([result('1'), result('2', status='failed', **override)]))
    baseline = verifier.baseline(TASK, workspace, 'exec')
    workspace.changed = True
    value = verifier.verify(TASK, workspace, 'exec', workspace.patch, baseline)
    assert _outcome(value, TASK, workspace.base_commit, 'exec', hashlib.sha256(workspace.patch).hexdigest()) == 'failed'


def test_semantic_failure_causes_bounded_correction_with_safe_case_feedback(tmp_path):
    workspace = WorkspaceDouble()
    workspace.directory = tmp_path / 'workspace'
    workspace.create_workspace = lambda: workspace.path
    workspace.generate_patch = lambda: workspace.patch
    class Executor:
        def __init__(self):
            self.tasks = []
        def execute(self, task, candidate, execution_id):
            self.tasks.append(task)
            candidate.changed = True
            candidate.patch = f'patch-{len(self.tasks)}'.encode()
        def cancel(self, execution_id):
            pass
    executor = Executor()
    failure = result('2', status='failed', exit_code=1,
                     output='1 failed, 7 passed; failed fixture cases: two')
    runner = RunnerDouble([result('1'), failure, result('3', output='8 passed')])
    verifier = DockerPatchVerifier(FILES, runner=runner)
    orchestrator = WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace, executor,
                                      verifier=verifier, workspace_recover=lambda directory: workspace)
    job_id = orchestrator.submit(TASK)
    orchestrator.dispatch(job_id)
    assert orchestrator.get(job_id)['state'] == 'awaiting_review'
    assert len(executor.tasks) == 2 and len(runner.calls) == 3
    assert 'failed fixture cases: two' in executor.tasks[1].repair_instructions
    assert '1 failed, 7 passed' in executor.tasks[1].repair_instructions


def test_correction_feedback_reaches_proposal_prompt_without_raw_evidence(tmp_path):
    import json
    try:
        from backend.tirion_proposal import TirionProposalExecutor
        from backend.docker_runner import _sanitized_output
    except ModuleNotFoundError:
        from tirion_proposal import TirionProposalExecutor
        from docker_runner import _sanitized_output

    workspace = WorkspaceDouble()
    workspace.directory = tmp_path / 'workspace'
    workspace.source = 'original'
    workspace.create_workspace = lambda: workspace.path
    workspace.generate_patch = lambda: workspace.patch
    workspace.proposal_source = lambda target: (workspace.source, hashlib.sha256(workspace.source.encode()).hexdigest())
    workspace.baseline_source = lambda target: ('original', hashlib.sha256(b'original').hexdigest())
    def apply(target, original, replacement, digest):
        assert original == workspace.source
        assert digest == hashlib.sha256(workspace.source.encode()).hexdigest()
        workspace.source = replacement
        workspace.patch = replacement.encode()
        workspace.changed = True
    workspace.apply_proposal = apply

    class Transport:
        def __init__(self):
            self.prompts = []
        def propose(self, request, *, timeout, cancellation_event):
            self.prompts.append(request['prompt'])
            data = json.loads(request['prompt'].split('\n', 1)[1])
            proposal = {'target_file': data['target_file'], 'source_sha256': data['source_sha256'],
                        'original_text': data['source'],
                        'replacement_text': 'candidate' if len(self.prompts) == 1 else 'corrected',
                        'repair_explanation': 'adjust', 'expected_outcome': 'preserve behavior'}
            return json.dumps({'schema_version': 1, 'exit_code': 0, 'exit_classification': 'success',
                               'outcome': {'status': 'completed'}, 'structured_output': proposal}).encode()
        def cancel(self, execution_id):
            pass
    transport = Transport()
    raw_output = (b'FAILED backend/test_core.py::test_eligible[two] - do-not-disclose\n'
                  b'private output do-not-disclose\n1 failed, 7 passed in 0.01s\n')
    failure = result('2', status='failed', exit_code=1,
                     output=_sanitized_output(raw_output), private='do-not-disclose')
    runner = RunnerDouble([result('1'), failure, result('3', output='8 passed')])
    verifier = DockerPatchVerifier(FILES, runner=runner)
    task = RepairTask('issue', ('backend/core.py',), 'Repair', ('backend_pytest',),
                      sonar_issue_json=json.dumps({'key': 'issue', 'file': 'backend/core.py'}))
    orchestrator = WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace,
                                      TirionProposalExecutor(transport), verifier=verifier)
    job_id = orchestrator.submit(task)
    orchestrator.dispatch(job_id)
    assert orchestrator.get(job_id)['state'] == 'awaiting_review'
    assert len(transport.prompts) == 2
    assert all('preserve the original behavior and exact return types' in prompt for prompt in transport.prompts)
    first = json.loads(transport.prompts[0].split('\n', 1)[1])
    second = json.loads(transport.prompts[1].split('\n', 1)[1])
    assert 'Verification failure evidence:' not in first['task']['repair_instructions']
    assert second['task']['repair_instructions'] == first['task']['repair_instructions']
    assert second['baseline_source'] == 'original'
    assert second['verification_feedback']['failed_checks'][0]['summary'] == '1 failed, 7 passed; failed fixture cases: two'
    assert 'do-not-disclose' not in transport.prompts[1]
    assert second['source'] == 'candidate'


def test_review_only_resumption_reuses_tests_and_leaves_sonar_pending(tmp_path):
    import json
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
    sonar_calls = []
    verifier = DockerPatchVerifier(FILES, runner=runner, reanalyzer=lambda *args: sonar_calls.append(args))
    orchestrator = WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace, executor,
                                      verifier=verifier, workspace_recover=lambda directory: workspace)
    task = RepairTask('issue', ('backend/core.py',), 'Repair', ('Reanalyse',), ('backend_pytest',), True)
    job_id = orchestrator.submit(task)
    orchestrator.dispatch(job_id)
    first = orchestrator.get(job_id)
    assert first['state'] == 'awaiting_review'
    verifier.reviewer = reviewer
    orchestrator.resume_verification(job_id, review_only=True)
    resumed = orchestrator.get(job_id)
    evidence = json.loads(resumed['verification_evidence'])
    assert resumed['state'] == 'awaiting_reanalysis'
    assert evidence['review']['status'] == 'passed' and evidence['sonar_reanalysis']['status'] == 'not_executed'
    assert resumed['patch_digest'] == first['patch_digest'] and resumed['execution_id'] == first['execution_id']
    assert executor.calls == 1 and len(runner.calls) == 2 and len(runner.snapshot_calls) == 2
    assert sonar_calls == []
    with pytest.raises(StateConflict):
        orchestrator.approve(job_id, resumed['patch_digest'], resumed['execution_id'])


@pytest.mark.parametrize('changed', ['snapshot', 'image'])
def test_review_only_rejects_changed_verification_inputs_before_review(tmp_path, changed):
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
    reviews = []
    verifier = DockerPatchVerifier(FILES, runner=runner)
    orchestrator = WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace, Executor(),
                                      verifier=verifier, workspace_recover=lambda directory: workspace)
    job_id = orchestrator.submit(TASK)
    orchestrator.dispatch(job_id)
    verifier.reviewer = lambda *args: reviews.append(args)
    if changed == 'snapshot':
        runner.snapshot_value = 'f' * 64
    else:
        runner.image_value = 'sha256:' + 'f' * 64
    with pytest.raises(ValueError):
        orchestrator.resume_verification(job_id, review_only=True)
    assert reviews == [] and len(runner.calls) == 2
    assert orchestrator.get(job_id)['state'] == 'failed'


def test_review_only_detects_input_change_during_review(tmp_path):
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
    verifier = DockerPatchVerifier(FILES, runner=runner)
    orchestrator = WorkerOrchestrator(tmp_path / 'jobs.sqlite', lambda task: workspace, Executor(),
                                      verifier=verifier, workspace_recover=lambda directory: workspace)
    job_id = orchestrator.submit(TASK)
    orchestrator.dispatch(job_id)
    original = orchestrator.get(job_id)['verification_evidence']
    def changing_reviewer(*args):
        runner.snapshot_value = 'f' * 64
        return reviewer(*args)
    verifier.reviewer = changing_reviewer
    with pytest.raises(ValueError):
        orchestrator.resume_verification(job_id, review_only=True)
    assert orchestrator.get(job_id)['state'] == 'failed'
    assert orchestrator.get(job_id)['verification_evidence'] == original
    assert len(runner.calls) == 2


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
