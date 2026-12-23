"""Offline tests of the explicit live-review smoke harness; no actual provider calls."""
import json

import pytest

import reviewer_smoke as smoke


def test_synthetic_workspace_binds_expected_patch():
    workspace = smoke.SyntheticWorkspace()
    assert workspace.inspect_changes() == ["backend/example.py"]
    assert workspace.generate_patch() == workspace.patch
    workspace.validate_patch(workspace.patch)
    with pytest.raises(ValueError, match="Unexpected synthetic patch"):
        workspace.validate_patch(b"unexpected")


def test_smoke_requires_explicit_opt_in(monkeypatch):
    monkeypatch.delenv("NIGHTOPS_REVIEW_SMOKE", raising=False)
    def forbidden(*args, **kwargs):
        raise AssertionError("provider must never be constructed")
    monkeypatch.setattr(smoke.OmegaReviewer, "from_environment", forbidden)
    with pytest.raises(SystemExit, match="permit one real provider call"):
        smoke.main()


@pytest.mark.parametrize("status,expected_exit", [("passed", None), ("failed", None), ("pending", 1)])
def test_smoke_constructs_bound_review_and_reports_verdict(monkeypatch, capsys, status, expected_exit):
    monkeypatch.setenv("NIGHTOPS_REVIEW_SMOKE", "1")
    calls = []
    class FakeReviewer:
        @classmethod
        def from_environment(cls, budget_path):
            assert budget_path.name == "budget.sqlite"
            assert budget_path.parent.is_dir()
            return cls()

        def __call__(self, task, workspace, execution_id, patch, baseline, result):
            calls.append(execution_id)
            assert task.issue_id == "synthetic-1"
            assert task.permitted_paths == ("backend/example.py",)
            assert execution_id == baseline["execution_id"]
            assert baseline["base_commit"] == workspace.base_commit
            assert baseline["results"] == [result]
            assert patch == workspace.generate_patch()
            workspace.validate_patch(patch)
            return {"status": status, "verdict": "APPROVE" if status == "passed" else "HOLD", "usage": {"input": 1}}

    monkeypatch.setattr(smoke, "OmegaReviewer", FakeReviewer)
    if expected_exit is None:
        smoke.main()
    else:
        with pytest.raises(SystemExit) as exc:
            smoke.main()
        assert exc.value.code == expected_exit
    assert calls == ["synthetic-execution"]
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == status
    assert output["usage"] == {"input": 1}
