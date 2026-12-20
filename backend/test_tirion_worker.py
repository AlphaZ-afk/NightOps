"""Offline tests: no worker, subprocess, network, or repair is invoked."""
import math
import unittest
from unittest.mock import patch

try:
    from backend import tirion_worker as worker
except ModuleNotFoundError:
    import tirion_worker as worker


class TirionWorkerTests(unittest.TestCase):
    def test_execution_always_disabled(self):
        request = worker.WorkerRequest("analyze", 1)
        with patch.dict("os.environ", {"TIRION_ENABLED": "1"}):
            with self.assertRaises(worker.WorkerDisabledError):
                worker.execute(request)
            with self.assertRaises(worker.WorkerDisabledError):
                worker.execute(None)

    def test_structured_task_validation(self):
        task = worker.RepairTask("issue-1", ("src/main.py",), "Repair the issue", ("Run tests",))
        self.assertEqual(task.issue_id, "issue-1")
        for path in ("../secret", "/absolute", ".git/config", "src\\file.py", "src//file.py"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                worker.RepairTask("issue-1", (path,), "Repair", ("Run tests",))
        for criteria in ((), ("",), (None,)):
            with self.subTest(criteria=criteria), self.assertRaises(ValueError):
                worker.RepairTask("issue-1", ("src/main.py",), "Repair", criteria)

    def test_timeout_validation(self):
        for timeout in (0, -1, math.inf, math.nan, True, "1", 3601):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                worker.WorkerRequest("analyze", timeout)
        self.assertEqual(worker.WorkerRequest("analyze", 3600).timeout_seconds, 3600)
        with self.assertRaises(ValueError):
            worker.WorkerRequest(" ")

    def test_valid_output(self):
        self.assertEqual(worker.validate_output(b'{"status":"ok","result":"done"}'),
                         {"status": "ok", "result": "done"})

    def test_invalid_output(self):
        cases = [b'', b'\xff', b'{}', b'[]', b'{"status":"ok","result":1}',
                 b'{"status":"failed","result":"x"}',
                 b'{"status":"ok","result":"x","extra":1}',
                 b'{"status":"ok","status":"ok","result":"x"}',
                 b'{"status":"ok","result":NaN}',
                 b'{} trailing', b'x' * (worker.MAX_OUTPUT_BYTES + 1), '{}']
        for raw in cases:
            with self.subTest(raw=str(raw)[:100]), self.assertRaises(worker.InvalidWorkerOutput):
                worker.validate_output(raw)


if __name__ == "__main__":
    unittest.main()
