"""Offline orchestration tests using explicitly named workspace and executor doubles."""
import json
import tempfile
import unittest
from pathlib import Path

try:
    from backend import worker_orchestrator as worker
    from backend import patch_verifier
except ModuleNotFoundError:
    import worker_orchestrator as worker
    import patch_verifier


class FakeWorkspace:
    """In-memory behavior double: never creates a worktree or invokes Git."""
    def __init__(self, task):
        self.task = task
        self.directory = Path('/fake/workspace')
        self.validated = False
        self.base_commit = 'a' * 40
        self.patch = b'fake patch'

    def create_workspace(self):
        return self.directory / 'worktree'

    def generate_patch(self):
        return self.patch

    def validate_patch(self, patch):
        if patch != self.patch:
            raise ValueError('unexpected patch')
        self.validated = True


class FakeExecutor:
    """Synchronous executor double; no CLI or external processes are started."""
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []
        self.cancelled = []

    def execute(self, task, workspace, execution_id):
        self.calls.append((task, workspace, execution_id))
        if self.fail:
            raise RuntimeError('simulated failure')

    def cancel(self, execution_id):
        self.cancelled.append(execution_id)


class FakeVerifier:
    def __init__(self, statuses=None):
        self.statuses = list(statuses or ['passed'])
        self.calls = 0

    def baseline(self, task, workspace, execution_id):
        return {'status': 'passed', 'base_commit': workspace.base_commit, 'execution_id': execution_id,
                'criteria': list(task.verification_criteria),
                'results': [{'criterion': c, 'status': 'passed'} for c in task.verification_criteria]}

    def verify(self, task, workspace, execution_id, patch, baseline):
        status = self.statuses[min(self.calls, len(self.statuses) - 1)]
        self.calls += 1
        result = patch_verifier.evidence(task, workspace.base_commit, execution_id, patch, baseline,
            [{'criterion': c, 'status': status} for c in task.verification_criteria], {}, status=status)
        result['review'] = {'status': status, 'base_commit': workspace.base_commit,
                            'execution_id': execution_id, 'patch_digest': result['patch_digest']}
        return result


class WorkerOrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / 'jobs.sqlite'
        self.executor = FakeExecutor()
        self.worker = worker.WorkerOrchestrator(self.database, FakeWorkspace, self.executor, max_attempts=2,
                                                workspace_recover=lambda directory: self.executor.calls[-1][1],
                                                verifier=FakeVerifier())
        self.task = worker.RepairTask('issue-1', ('src/main.py',), 'Repair', ('Run tests',))

    def test_success_approval_and_duplicate_dispatch(self):
        job = self.worker.submit(self.task)
        self.worker.dispatch(job)
        self.assertEqual(self.worker.get(job)['state'], 'awaiting_approval')
        self.assertTrue(self.executor.calls[0][1].validated)
        self.assertEqual(self.executor.calls[0][0], self.task)
        with self.assertRaises(worker.StateConflict):
            self.worker.dispatch(job)
        verified = self.worker.get(job)
        self.worker.approve(job, verified['patch_digest'], verified['execution_id'])
        self.assertEqual(self.worker.delivery(job), b'fake patch')
        self.assertEqual(self.worker.get(job)['state'], 'completed')
        self.assertEqual([event['details'].get('to') for event in self.worker.events(job)
                          if event['event'] == 'transition'],
                         ['preparing', 'running', 'verifying', 'awaiting_approval', 'completed'])

    def test_failure_retry_limit_and_unique_execution_ids(self):
        self.executor.fail = True
        job = self.worker.submit(self.task)
        with self.assertRaises(RuntimeError):
            self.worker.dispatch(job)
        self.assertEqual(self.worker.get(job)['state'], 'failed')
        first = self.worker.get(job)['execution_id']
        self.worker.retry(job)
        with self.assertRaises(RuntimeError):
            self.worker.dispatch(job)
        self.assertNotEqual(first, self.worker.get(job)['execution_id'])
        with self.assertRaises(worker.StateConflict):
            self.worker.retry(job)
        self.assertEqual(self.worker.get(job)['state'], 'failed')

    def test_recovery_and_cancellation_survive_reopen(self):
        job = self.worker.submit(self.task)
        self.worker._transition(job, 'queued', 'preparing')
        reopened = worker.WorkerOrchestrator(self.database, FakeWorkspace, self.executor)
        self.assertEqual(reopened.recover_interrupted(), 0)
        self.assertEqual(reopened.get(job)['state'], 'preparing')
        reopened.cancel(job)
        self.assertEqual(self.executor.cancelled, [reopened.get(job)['execution_id']])
        with self.assertRaises(worker.StateConflict):
            reopened.dispatch(job)
        self.assertEqual(self.worker.get(job)['state'], 'cancelled')

    def test_cancellation_during_execution_is_not_overwritten(self):
        job = self.worker.submit(self.task)
        orchestrator = self.worker

        class CancellingExecutor:
            def execute(self, task, workspace, execution_id):
                orchestrator.cancel(job)

            def cancel(self, execution_id):
                self.cancelled = execution_id

        orchestrator.executor = CancellingExecutor()
        with self.assertRaises(worker.StateConflict):
            orchestrator.dispatch(job)
        self.assertEqual(orchestrator.get(job)['state'], 'cancelled')

    def test_stale_approval_and_changed_patch_are_rejected(self):
        job = self.worker.submit(self.task)
        self.worker.dispatch(job)
        verified = self.worker.get(job)
        digest, execution = verified['patch_digest'], verified['execution_id']
        for stale_digest, stale_execution in ((digest, 'stale'), ('0' * 64, execution)):
            with self.assertRaises(worker.StateConflict):
                self.worker.approve(job, stale_digest, stale_execution)
        workspace = self.executor.calls[-1][1]
        workspace.patch = b'modified'
        with self.assertRaises(worker.StateConflict):
            self.worker.approve(job, digest, execution)
        workspace.patch = b'fake patch'
        self.worker.approve(job, digest, execution)
        workspace.patch = b'modified'
        with self.assertRaises(worker.StateConflict):
            self.worker.delivery(job)

    def test_regression_and_timeout_exhaust_retries_with_durable_evidence(self):
        for status in ('failed', 'timeout'):
            self.worker.verifier = FakeVerifier([status])
            job = self.worker.submit(self.task)
            self.worker.dispatch(job)
            self.assertEqual(self.worker.get(job)['state'], 'failed')
            checkpoints = [e for e in self.worker.events(job) if e['event'] == 'verification_checkpoint']
            expected = 3 if status == 'failed' else 1
            self.assertEqual(len(checkpoints), expected)
            self.assertEqual(checkpoints[-1]['details']['evidence']['results'][0]['status'], status)
            reopened = worker.WorkerOrchestrator(self.database, FakeWorkspace)
            self.assertEqual(len([e for e in reopened.events(job) if e['event'] == 'verification_checkpoint']), expected)

    def test_no_change_correction_retry_is_bounded(self):
        class NoChangeExecutor(FakeExecutor):
            def execute_correction(self, task, workspace, execution_id, *, feedback, no_change_retry=False):
                self.calls.append((task, workspace, execution_id))
                raise worker.NoChangeProposal('no change')
        self.worker.executor = NoChangeExecutor()
        self.worker.verifier = FakeVerifier(['failed'])
        job = self.worker.submit(self.task)
        with self.assertRaises(worker.NoChangeProposal):
            self.worker.dispatch(job)
        self.assertEqual(self.worker.get(job)['state'], 'failed')
        self.assertEqual(len(self.worker.executor.calls), 3)
        self.assertEqual(len([e for e in self.worker.events(job) if e['event'] == 'verification_checkpoint']), 1)
        self.assertEqual(len([e for e in self.worker.events(job) if e['event'] == 'proposal_no_change']), 1)

    def test_correction_and_stale_or_missing_evidence(self):
        self.worker.verifier = FakeVerifier(['failed', 'passed'])
        job = self.worker.submit(self.task)
        self.worker.dispatch(job)
        record = self.worker.get(job)
        self.assertEqual(record['state'], 'awaiting_approval')
        evidence = json.loads(record['verification_evidence'])
        for alteration in ('stale', 'not_executed', 'missing'):
            changed = json.loads(record['verification_evidence'])
            if alteration == 'stale':
                changed['baseline']['execution_id'] = 'old'
            elif alteration == 'not_executed':
                changed['results'][0]['status'] = 'not_executed'
            else:
                changed['review'] = None
            self.assertFalse(patch_verifier.is_approved(changed, self.task, record['base_commit'],
                                                        record['execution_id'], record['patch_digest']))
        self.assertTrue(patch_verifier.is_approved(evidence, self.task, record['base_commit'],
                                                   record['execution_id'], record['patch_digest']))

    def test_all_evidence_statuses_must_explicitly_pass(self):
        job = self.worker.submit(self.task)
        self.worker.dispatch(job)
        record = self.worker.get(job)
        original = json.loads(record['verification_evidence'])
        for section in ('overall', 'baseline', 'baseline_result', 'result', 'review'):
            for status in ('failed', 'timeout', 'timed_out', 'incomplete', 'cancelled', 'not_executed', None):
                with self.subTest(section=section, status=status):
                    changed = json.loads(record['verification_evidence'])
                    target = {'overall': changed, 'baseline': changed['baseline'],
                              'baseline_result': changed['baseline']['results'][0],
                              'result': changed['results'][0], 'review': changed['review']}[section]
                    if status is None:
                        target.pop('status')
                    else:
                        target['status'] = status
                    self.assertFalse(patch_verifier.is_approved(changed, self.task, record['base_commit'],
                                                               record['execution_id'], record['patch_digest']))
        self.assertTrue(patch_verifier.is_approved(original, self.task, record['base_commit'],
                                                  record['execution_id'], record['patch_digest']))

    def test_failed_baseline_and_overall_block_approval_and_delivery(self):
        for section in ('baseline', 'overall'):
            with self.subTest(section=section):
                job = self.worker.submit(self.task)
                self.worker.dispatch(job)
                record = self.worker.get(job)
                original = json.loads(record['verification_evidence'])
                changed = json.loads(record['verification_evidence'])
                (changed['baseline'] if section == 'baseline' else changed)['status'] = 'failed'
                with self.worker._connect() as db:
                    db.execute('UPDATE worker_jobs SET verification_evidence=? WHERE id=?',
                               (json.dumps(changed), job))
                with self.assertRaises(worker.StateConflict):
                    self.worker.approve(job, record['patch_digest'], record['execution_id'])
                with self.worker._connect() as db:
                    db.execute('UPDATE worker_jobs SET verification_evidence=? WHERE id=?',
                               (json.dumps(original), job))
                self.worker.approve(job, record['patch_digest'], record['execution_id'])
                with self.worker._connect() as db:
                    db.execute('UPDATE worker_jobs SET verification_evidence=? WHERE id=?',
                               (json.dumps(changed), job))
                with self.assertRaises(worker.StateConflict):
                    self.worker.delivery(job)

    def test_disabled_verifier_never_fabricates_success(self):
        workspace = FakeWorkspace(self.task)
        verifier = patch_verifier.DisabledVerifier()
        baseline = verifier.baseline(self.task, workspace, 'execution')
        result = verifier.verify(self.task, workspace, 'execution', workspace.patch, baseline)
        self.assertEqual(result['status'], 'not_executed')
        self.assertEqual(result['baseline']['status'], 'not_executed')
        self.assertEqual(result['review']['status'], 'not_executed')
        self.assertFalse(patch_verifier.is_approved(result, self.task, workspace.base_commit,
                                                    'execution', result['patch_digest']))

    def test_default_executor_is_disabled(self):
        orchestrator = worker.WorkerOrchestrator(self.database, FakeWorkspace)
        job = orchestrator.submit(self.task)
        orchestrator.dispatch(job)
        self.assertEqual(orchestrator.get(job)['state'], 'failed')
        with self.assertRaises(worker.WorkerDisabledError):
            worker.DisabledExecutor().execute(self.task, FakeWorkspace(self.task), 'exec')
        baseline = json.loads(orchestrator.get(job)['verification_evidence'])['baseline']
        self.assertEqual(baseline['status'], 'not_executed')

    def test_failed_baseline_blocks_executor_and_is_durable(self):
        class FailedBaseline(FakeVerifier):
            def baseline(self, task, workspace, execution_id):
                value = super().baseline(task, workspace, execution_id)
                value['status'] = 'failed'
                value['results'][0]['status'] = 'failed'
                return value
        self.worker.verifier = FailedBaseline()
        job = self.worker.submit(self.task)
        self.worker.dispatch(job)
        self.assertEqual(self.worker.get(job)['state'], 'failed')
        self.assertEqual(self.executor.calls, [])
        reopened = worker.WorkerOrchestrator(self.database, FakeWorkspace)
        value = json.loads(reopened.get(job)['verification_evidence'])
        self.assertEqual(value['baseline']['status'], 'failed')
        self.assertEqual(reopened.events(job)[-2]['event'], 'verification_baseline')

    def test_command_builder_does_not_execute_or_invent_modes(self):
        self.assertEqual(worker.build_tirion_command('do work'), ['tirion', '--prompt', 'do work'])
        with self.assertRaises(ValueError):
            worker.build_tirion_command(' ')


if __name__ == '__main__':
    unittest.main()
