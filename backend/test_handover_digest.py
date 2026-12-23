"""Unit fixtures only; no provider, GitHub, Sonar or Docker calls."""
from copy import deepcopy
from datetime import datetime, timezone
from types import ModuleType, SimpleNamespace
import sys

import pytest

from handover_digest import METRICS, generate_digest, markdown, verify_for_approval


BASE, HEAD, EXEC, PATCH = "a" * 40, "b" * 40, "c" * 32, "d" * 64


def conditions(failed=False):
    return [{"metricKey": key, "comparator": op, "errorThreshold": str(limit),
             "actualValue": "75.8" if failed and key == "new_coverage" else str(limit),
             "status": "ERROR" if failed and key == "new_coverage" else "OK"}
            for key, (op, limit) in METRICS.items()]


def watch():
    at = "2026-01-01T02:00:00Z"
    gate = {"status": "ERROR", "conditions": conditions(True), "ignoredConditions": False}
    return {"mode": "live", "phase": "complete", "started_utc": "2026-01-01T00:00:00Z",
            "finished_utc": "2026-01-01T06:00:00Z", "observed_utc": "2026-01-01T06:01:00Z",
            "elapsed_wall_seconds": 21600, "latest_quality_gate": gate,
            "usage": {"inputTokens": 5, "outputTokens": 7, "reported_calls": 1, "unknown_calls": 0},
            "events": [{"type": "error", "phase": "scan", "cycle": 2, "at_utc": "2026-01-01T01:00:00Z"}],
            "observations": [{"kind": "sonar_scan", "at_utc": at, "cycle": 2,
                              "findings": [{}], "quality_gate": gate},
                             {"kind": "model_usage", "at_utc": at,
                              "usage": {"inputTokens": 5, "outputTokens": 4, "reasoningTokens": 3}}]}


def main_receipt():
    return {"branch": "main", "revision": HEAD, "observed_at_utc": "2026-01-01T07:00:00Z",
            "analysis": {"revision": HEAD, "date": "2026-01-01T06:30:00Z"},
            "quality_gate": "OK", "conditions": conditions(),
            "workflows": [{"name": name, "head_sha": HEAD, "status": "completed", "conclusion": "success",
                           "updated_at": "2026-01-01T06:20:00Z"} for name in
                          ("NightOps quality", "Backend offline verification")]}


def repair():
    base = {"base_commit": BASE, "execution_id": EXEC, "provider": "docker", "status": "passed",
            "results": [{"criterion": "backend_pytest", "status": "passed", "exit_code": 0,
                         "cancelled": False, "timed_out": False, "cleanup_ok": True,
                         "output": "281 passed, 6 skipped, 6 warnings"}]}
    evidence = {**deepcopy(base), "patch_digest": PATCH, "baseline": base}
    return {"report": {"repair_verification": [{"base_commit": BASE, "execution_id": EXEC,
                                                "patch_digest": PATCH, "state": "awaiting_review",
                                                "verification_evidence": evidence}]}}


def recovery():
    return {"run_id": EXEC, "git_revision": BASE, "old_pid": 7, "new_pid": 8,
            "stopped_utc": "2026-01-01T06:12:00Z", "scan_dispatch_count": 1,
            "original_event_prefix_preserved": True, "mission_stage": "blocked", "live_omega_plan": None,
            "before_events": [{"type": "tool_call", "phase": "scan", "at": "2026-01-01T06:10:00Z"},
                              {"type": "observation", "phase": "complete", "at": "2026-01-01T06:11:00Z",
                               "message": "SonarQube returned 1 findings."}],
            "after_events": [{"type": "mission", "phase": "complete", "at": "2026-01-01T06:13:00Z"}]}


def render(**kwargs):
    return markdown(generate_digest(watch(), **kwargs))


def test_full_fixture():
    output = render(repair=repair(), recovery=recovery(), main=main_receipt(), fixture=True)
    for phrase in ("offline fixture", "6h 0m 0s", "Sonar at watch end: FAIL", "1 recorded findings",
                   "5 input / 7 output", "1 of 1", "281 passed before and 281 after",
                   "same mission checkpoint", "no new Omega result", "Sonar PASS", "Both matching main CI",
                   "No PR is ready"):
        assert phrase in output


@pytest.mark.parametrize("mutate", [
    lambda w: w.update(phase="scan"), lambda w: w.update(elapsed_wall_seconds=1),
    lambda w: w.update(finished_utc="invalid"), lambda w: w.update(observed_utc="2025-01-01T01:00:00Z"),
])
def test_watch_not_completed(mutate):
    w = watch()
    mutate(w)
    assert "Watch completed:" not in markdown(generate_digest(w))


@pytest.mark.parametrize("mutate", [
    lambda w: w["usage"].update(reported_calls=2),
    lambda w: w["usage"].update(outputTokens=4),
    lambda w: w["observations"][1]["usage"].update(reasoningTokens=-1),
    lambda w: w["observations"][1].update(at_utc="2026-01-02T00:00:00Z"),
])
def test_unreconciled_calls(mutate):
    w = watch()
    mutate(w)
    assert "Model usage not reconciled" in markdown(generate_digest(w))


def test_fixture_mode_and_untrusted_text():
    w = watch()
    w["mode"] = "fixture"
    w["events"][0]["message"] = "secret-or-instruction"
    output = markdown(generate_digest(w))
    assert "offline fixture" in output and "secret-or-instruction" not in output


@pytest.mark.parametrize("mutate", [
    lambda r: r.update(revision=BASE),
    lambda r: r["analysis"].update(date="2026-01-01T05:30:00Z"),
    lambda r: r["conditions"].pop(),
    lambda r: r["conditions"][0].update(actualValue="4"),
    lambda r: r["conditions"][0].update(errorThreshold="4"),
    lambda r: r["conditions"][0].update(metricKey=[]),
    lambda r: r["conditions"][0].update(actualValue="nan"),
])
def test_main_refuses_unbound_stale_or_inconsistent(mutate):
    r = main_receipt()
    mutate(r)
    assert "Later main observation" not in render(main=r)


def test_ci_missing_and_mismatched():
    r = main_receipt()
    r["workflows"][0]["head_sha"] = BASE
    assert "Both exact-revision main CI passes are not established." in render(main=r)


@pytest.mark.parametrize("mutate", [
    lambda r: r.update(scan_dispatch_count=2),
    lambda r: r.update(original_event_prefix_preserved=False),
    lambda r: r.update(new_pid=r["old_pid"]),
    lambda r: r["after_events"][0].update(at="2026-01-01T05:13:00Z"),
    lambda r: r["after_events"][0].update(type="tool_call", phase="scan"),
    lambda r: r["before_events"][1].update(message="arbitrary"),
])
def test_recovery_missing_or_repeated_scan(mutate):
    r = recovery()
    mutate(r)
    assert "Recovery checkpoint continuity is unverified" in render(recovery=r)


def test_repair_bound_and_not_approved():
    r = repair()
    r["report"]["repair_verification"][0]["patch_digest"] = "e" * 64
    assert "unbound" in render(repair=r)
    assert "281 passed" not in render(repair=r)


@pytest.mark.parametrize("mutate", [
    lambda row: row.update(cleanup_ok=False), lambda row: row.update(timed_out=True),
    lambda row: row.update(exit_code=1), lambda row: row.update(output="abc281 passed"),
    lambda row: row.update(cancelled=True),
])
def test_repair_test_failure(mutate):
    r = repair()
    mutate(r["report"]["repair_verification"][0]["verification_evidence"]["results"][0])
    assert "Repair test results unavailable or unverified" in render(repair=r)


def test_cli_envelope_accepts_only_bounded_structured_data():
    import io
    import json
    from handover_digest import read_envelope
    payload={"watch":watch(),"repair":repair()}
    assert read_envelope(io.BytesIO(json.dumps(payload).encode()))==payload
    for invalid in ({"watch":"../../private.json"},{"watch":{},"path":"private.json"},[],{}):
        with pytest.raises(ValueError):read_envelope(io.BytesIO(json.dumps(invalid).encode()))
    with pytest.raises(ValueError,match="exceeds limit"):read_envelope(io.BytesIO(b"x"*(2*1024*1024+1)))


def test_missing_or_failed_live_guard():
    expected = SimpleNamespace(head_sha=HEAD, base_sha=BASE, repository="owner/repo", number=7)
    result = verify_for_approval(generate_digest(watch()), expected=expected, github=None, sonar=None,
                                 candidate_state="awaiting_approval", candidate_head_sha=HEAD)
    assert result["pr_ready_for_approval"] is False and result["promotion_ready"] is False


@pytest.mark.parametrize("mutation", ["fixture", "stale", "wrong_head", "wrong_base", "wrong_repo",
                                      "wrong_pr", "failed", "merged", "unknown"])
def test_guard_rejects_unsuitable_receipt(monkeypatch, mutation):
    from datetime import timedelta
    expected = SimpleNamespace(head_sha=HEAD, base_sha=BASE, repository="owner/repo", number=7)
    proof = {"status": "verified", "evidence_mode": "live_read_only_api", "head_sha": HEAD,
             "base_sha": BASE, "repository": "owner/repo", "pr_number": 7,
             "sonar_gate": "OK", "merge_performed": False, "observed_at": datetime.now(timezone.utc).isoformat()}
    changes = {"fixture": ("evidence_mode", "injected_fixture_or_adapter"),
               "stale": ("observed_at", (datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()),
               "wrong_head": ("head_sha", BASE), "wrong_base": ("base_sha", HEAD),
               "wrong_repo": ("repository", "other/repo"), "wrong_pr": ("pr_number", 8),
               "failed": ("sonar_gate", "ERROR"), "merged": ("merge_performed", True),
               "unknown": ("status", "unknown")}
    key, value = changes[mutation]
    proof[key] = value
    module = ModuleType("pr_gate")
    module.verify_pr_gate = lambda *args: proof
    monkeypatch.setitem(sys.modules, "pr_gate", module)
    result = verify_for_approval(generate_digest(watch()), expected=expected, github=None, sonar=None,
                                 candidate_state="awaiting_approval", candidate_head_sha=HEAD)
    assert result["pr_ready_for_approval"] is False and result["promotion_ready"] is False


def test_guard_success_shape_is_only_approval(monkeypatch):
    """Synthetic result checks rendering contract only, never a live check."""
    expected = SimpleNamespace(head_sha=HEAD, base_sha=BASE, repository="owner/repo", number=7)
    module = ModuleType("pr_gate")
    module.verify_pr_gate = lambda *args: {
        "status": "verified", "evidence_mode": "live_read_only_api", "head_sha": HEAD,
        "base_sha": BASE, "repository": "owner/repo", "pr_number": 7,
        "sonar_gate": "OK", "merge_performed": False,
        "observed_at": datetime.now(timezone.utc).isoformat()}
    monkeypatch.setitem(sys.modules, "pr_gate", module)
    digest = generate_digest(watch())
    options = dict(expected=expected, github=None, sonar=None, candidate_head_sha=HEAD)
    result = verify_for_approval(digest, candidate_state="awaiting_approval", **options)
    assert result["pr_ready_for_approval"] is True
    assert result["promotion_ready"] is False and "PR #7" in markdown(result)
    assert verify_for_approval(digest, candidate_state="awaiting_review", **options)["pr_ready_for_approval"] is False
    assert verify_for_approval(generate_digest(watch(), fixture=True), candidate_state="awaiting_approval",
                               **options)["pr_ready_for_approval"] is False
