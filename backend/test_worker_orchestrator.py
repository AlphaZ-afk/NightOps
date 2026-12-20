"""Offline orchestration tests using explicitly named workspace and executor doubles."""
import tempfile
import unittest
from pathlib import Path

try:
    from backend import worker_orchestrator as worker
except ModuleNotFoundError:
    import worker_orchestrator as worker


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


class WorkerOrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / 'jobs.sqlite'
        self.executor = FakeExecutor()
        self.worker = worker.WorkerOrchestrator(self.database, FakeWorkspace, self.executor, max_attempts=2,
                                                workspace_recover=lambda directory: self.executor.calls[-1][1])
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

    def test_default_executor_is_disabled(self):
        orchestrator = worker.WorkerOrchestrator(self.database, FakeWorkspace)
        job = orchestrator.submit(self.task)
        with self.assertRaises(worker.WorkerDisabledError):
            orchestrator.dispatch(job)
        self.assertEqual(orchestrator.get(job)['state'], 'failed')

    def test_command_builder_does_not_execute_or_invent_modes(self):
        self.assertEqual(worker.build_tirion_command('do work'), ['tirion', '--prompt', 'do work'])
        with self.assertRaises(ValueError):
            worker.build_tirion_command(' ')


if __name__ == '__main__':
    unittest.main()
