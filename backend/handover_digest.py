"""Short, evidence-bound handover; never executes repairs, merges or model calls."""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
RUN_ID = re.compile(r"[0-9a-f]{32}")
METRICS = {
    "new_reliability_rating": ("GT", 1),
    "new_security_rating": ("GT", 1),
    "new_maintainability_rating": ("GT", 1),
    "new_coverage": ("LT", 80),
    "new_duplicated_lines_density": ("GT", 3),
    "new_security_hotspots_reviewed": ("LT", 100),
}


def _obj(value):
    return value if isinstance(value, dict) else {}


def _rows(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _stamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo and parsed.utcoffset() is not None else None
    except (TypeError, ValueError, AttributeError):
        return None


def _time(row, key="at_utc"):
    return _stamp(row.get(key))


def _when(value):
    return value.astimezone(IST).strftime("%d %b %Y %H:%M:%S IST") if value else "time unknown"


def _integer(value):
    return type(value) is int and value >= 0


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _duration(seconds):
    hours, remainder = divmod(int(seconds), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}h {minutes}m {seconds}s"


def _metrics(conditions):
    metrics = {}
    for row in _rows(conditions):
        key = row.get("metricKey")
        if not isinstance(key, str) or key not in METRICS or key in metrics:
            return {}
        comparator, threshold = METRICS[key]
        try:
            value = float(row["actualValue"])
            reported_threshold = float(row["errorThreshold"])
        except (ValueError, TypeError, KeyError):
            return {}
        if not 0 <= value <= 100 or reported_threshold != threshold or row.get("comparator") != comparator:
            return {}
        failed = value > threshold if comparator == "GT" else value < threshold
        if row.get("status") != ("ERROR" if failed else "OK"):
            return {}
        metrics[key] = (value, failed)
    return metrics if metrics.keys() == METRICS.keys() else {}


def _gate_description(status, conditions):
    metrics = _metrics(conditions)
    if not metrics or status not in ("OK", "ERROR") or (status == "ERROR") != any(
        failed for _, failed in metrics.values()
    ):
        return None
    rating = metrics["new_reliability_rating"][0]
    if rating not in range(1, 6):
        return None
    coverage = metrics["new_coverage"][0]
    return f"{'PASS' if status == 'OK' else 'FAIL'}; {coverage:g}% new-code coverage, reliability {'ABCDE'[int(rating)-1]}"


def _within(row, start, end):
    at = _time(row)
    return at is not None and start <= at <= end


def _watch(evidence, outcomes, needs):
    start, finish = _time(evidence, "started_utc"), _time(evidence, "finished_utc")
    observed = _time(evidence, "observed_utc")
    if not start or not finish or not observed or not start <= finish <= observed or evidence.get("phase") != "complete":
        needs.append("Watch completion is not established by the export.")
        return None
    seconds = (finish - start).total_seconds()
    if evidence.get("elapsed_wall_seconds") != seconds:
        needs.append("Watch duration evidence is inconsistent.")
        return None
    observations = [row for row in _rows(evidence.get("observations")) if _within(row, start, finish)]
    scans = [row for row in observations if row.get("kind") == "sonar_scan" and _integer(row.get("cycle"))
             and isinstance(row.get("findings"), list)]
    cycle_ids = {row["cycle"] for row in scans}
    outcomes.append(f"Watch completed: {_duration(seconds)} wall time, {len(cycle_ids)} cycles with recorded Sonar scans ({_when(start)} to {_when(finish)}).")
    if scans:
        latest = max(scans, key=_time)
        gate = _obj(latest.get("quality_gate"))
        summary = _gate_description(gate.get("status"), gate.get("conditions"))
        if gate.get("ignoredConditions") is not False or gate != evidence.get("latest_quality_gate"):
            summary = None
        if summary:
            outcomes.append(f"Sonar at watch end: {summary}; {len(latest['findings'])} recorded findings. This is the watch result, not current main.")
        else:
            needs.append("Watch quality gate is missing or inconsistent.")
    usage = _obj(evidence.get("usage"))
    calls = [row for row in observations if row.get("kind") == "model_usage"]
    tokens = [_obj(row.get("usage")) for row in calls]
    if all(_integer(t.get(key)) for t in tokens for key in ("inputTokens", "outputTokens")) and all(
        _integer(usage.get(key)) for key in ("reported_calls", "unknown_calls", "inputTokens", "outputTokens")
    ) and len(calls) == usage["reported_calls"] and all(_integer(t.get("reasoningTokens", 0)) for t in tokens) and sum(
        t["inputTokens"] for t in tokens) == usage["inputTokens"] and sum(
        t["outputTokens"] + t.get("reasoningTokens", 0) for t in tokens) == usage["outputTokens"]:
        outcomes.append(f"Model usage: {len(calls)} recorded calls, {usage['inputTokens']} input / {usage['outputTokens']} output tokens (including reasoning where reported), {usage['unknown_calls']} unknown calls reported.")
    else:
        needs.append("Model usage not reconciled; successful call count is unverified.")
    errors = [row for row in _rows(evidence.get("events")) if _within(row, start, finish)
              and row.get("type") == "error" and row.get("phase") == "scan"]
    recovered = sum(any(scan["cycle"] == err.get("cycle") and _time(scan) > _time(err)
                       for scan in scans) for err in errors)
    if errors:
        outcomes.append(f"Scan errors: {recovered} of {len(errors)} followed by a successful same-cycle scan.")
        if recovered != len(errors):
            needs.append("Inspect scan errors without observed recovery.")
    return finish


def _test_count(result, evidence):
    result = _obj(result)
    if result.get("status") != "passed" or result.get("provider") != "docker" or result.get("base_commit") != evidence.get("base_commit") or result.get("execution_id") != evidence.get("execution_id"):
        return None
    rows = _rows(result.get("results"))
    if len(rows) != 1:
        return None
    row = rows[0]
    if (row.get("criterion") != "backend_pytest" or row.get("status") != "passed"
            or type(row.get("exit_code")) is not int or row["exit_code"] != 0
            or row.get("cancelled") is not False or row.get("timed_out") is not False
            or row.get("cleanup_ok") is not True):
        return None
    text = row.get("output")
    match = re.fullmatch(r"([0-9]{1,7}) passed(?:, [0-9]{1,7} skipped)?(?:, [0-9]{1,7} warnings)?", text) if isinstance(text, str) else None
    return int(match[1]) if match else None


def _repair(receipt, outcomes, needs):
    report = _obj(receipt.get("report"))
    for item in _rows(report.get("repair_verification")):
        evidence = _obj(item.get("verification_evidence"))
        bound = (_matches(DIGEST, item.get("patch_digest")) and _matches(SHA, item.get("base_commit"))
                 and _matches(RUN_ID, item.get("execution_id"))
                 and all(item.get(key) == evidence.get(key) for key in ("patch_digest", "base_commit", "execution_id")))
        if not bound:
            needs.append("Repair candidate evidence is unbound; do not promote.")
            continue
        baseline = _test_count(evidence.get("baseline"), evidence)
        candidate = _test_count(evidence, evidence)
        if baseline is not None and candidate is not None:
            outcomes.append(f"Separate repair candidate: Docker backend tests recorded {baseline} passed before and {candidate} after.")
        else:
            needs.append("Repair test results unavailable or unverified.")
        review = _obj(evidence.get("review"))
        reanalysis = _obj(evidence.get("sonar_reanalysis"))
        binding = ("base_commit", "execution_id", "patch_digest")
        if review.get("status") != "passed" or not all(review.get(k) == evidence.get(k) for k in binding):
            needs.append("Separate candidate held: independent review has not passed.")
        if reanalysis.get("status") != "passed" or not all(reanalysis.get(k) == evidence.get(k) for k in binding):
            needs.append("Separate candidate held: Sonar reanalysis has not passed.")
        if item.get("state") == "awaiting_approval":
            needs.append("Candidate awaits approval; PR identity and live checks are not established by repair evidence.")
        elif item.get("state") in ("awaiting_review", "awaiting_reanalysis"):
            needs.append("Candidate is held, not approved for promotion.")


def _recovery(receipt, outcomes, needs):
    before = _rows(receipt.get("before_events"))
    after = _rows(receipt.get("after_events"))
    stops = _time(receipt, "stopped_utc")
    sequence = before + after
    times = [_time(row, "at") for row in sequence]
    same_checkpoint = (
        _matches(RUN_ID, receipt.get("run_id")) and _matches(SHA, receipt.get("git_revision"))
        and receipt.get("original_event_prefix_preserved") is True and type(receipt.get("scan_dispatch_count")) is int and receipt.get("scan_dispatch_count") == 1
        and _integer(receipt.get("old_pid")) and _integer(receipt.get("new_pid"))
        and receipt["old_pid"] != receipt["new_pid"] and before and after and stops
        and all(times) and times == sorted(times) and times[len(before)-1] <= stops <= times[len(before)]
        and sum(row.get("phase") == "scan" and row.get("type") == "tool_call" for row in sequence) == 1
        and any(row.get("type") == "observation" and isinstance(row.get("message"), str)
                and re.fullmatch(r"SonarQube returned [0-9]+ findings\.", row["message"]) for row in before)
    )
    if same_checkpoint:
        outcomes.append(f"Separate recovery receipt: same mission checkpoint retained across process restart at {_when(stops)}; one recorded scan dispatch, not repeated.")
        if receipt.get("mission_stage") == "blocked" and receipt.get("live_omega_plan") is None:
            needs.append("Recovered mission still blocked at planning; no new Omega result recorded.")
    else:
        needs.append("Recovery checkpoint continuity is unverified.")


def _main(receipt, watch_end, outcomes, needs):
    analysis = _obj(receipt.get("analysis"))
    observed, analysed = _time(receipt, "observed_at_utc"), _time(analysis, "date")
    revision = receipt.get("revision")
    summary = _gate_description(receipt.get("quality_gate"), receipt.get("conditions"))
    checks = _rows(receipt.get("workflows"))
    if (receipt.get("branch") != "main" or not _matches(SHA, revision) or analysis.get("revision") != revision
            or not analysed or not observed or analysed > observed or not summary
            or not watch_end or analysed <= watch_end):
        needs.append("Later main analysis is missing, stale relative to the watch, or unbound.")
        return
    outcomes.append(f"Later main observation ({_when(analysed)}, {revision[:8]}): Sonar {summary}. Historical, not a current status check.")
    required = {"NightOps quality", "Backend offline verification"}
    matching = {row.get("name") for row in checks if row.get("head_sha") == revision
                and row.get("status") == "completed" and row.get("conclusion") == "success"
                and _time(row, "updated_at") and watch_end <= _time(row, "updated_at") <= observed}
    if required <= matching:
        outcomes.append("Both matching main CI workflows recorded success.")
    else:
        needs.append("Both exact-revision main CI passes are not established.")


def generate_digest(watch, *, repair=None, recovery=None, main=None, fixture=False):
    """Render historical receipts; no artifact, even a green gate, grants PR readiness."""
    watch = _obj(watch)
    outcomes, needs = [], []
    mode = "offline fixture" if fixture or watch.get("mode") == "fixture" else "historical export (not a fresh API check)"
    if watch.get("mode") not in ("live", "fixture"):
        needs.append("Watch evidence mode is unknown.")
    end = _watch(watch, outcomes, needs)
    if repair is not None:
        _repair(_obj(repair), outcomes, needs)
    if recovery is not None:
        _recovery(_obj(recovery), outcomes, needs)
    if main is not None:
        _main(_obj(main), end, outcomes, needs)
    needs.append("No PR is ready on historical receipts alone. Verify exact candidate checks and obtain owner approval before promotion.")
    return {"greeting": "Good morning. Here is what happened.", "evidence_mode": mode,
            "outcomes": outcomes, "needs_you": list(dict.fromkeys(needs)), "promotion_ready": False, "pr_ready_for_approval": False}


def verify_for_approval(digest, *, expected, github, sonar, candidate_state, candidate_head_sha):
    """Optional live-only check: use the integrated PR guard, not a cached JSON receipt.

    Invoke with independently known candidate identity and persisted approval state.
    A passing result is ready for human review ONLY, never permission to merge.
    """
    result = {**digest, "needs_you": list(digest["needs_you"])}
    if (digest.get("evidence_mode") == "offline fixture" or candidate_state != "awaiting_approval"
            or not _matches(SHA, candidate_head_sha) or candidate_head_sha != getattr(expected, "head_sha", None)):
        return result
    try:
        try:
            from .pr_gate import verify_pr_gate
        except ImportError:
            from pr_gate import verify_pr_gate
        proof = verify_pr_gate(github, sonar, expected)
        now = datetime.now(timezone.utc)
        observed = _time(proof, "observed_at")
        if (proof.get("status") != "verified" or proof.get("evidence_mode") != "live_read_only_api"
                or proof.get("head_sha") != candidate_head_sha or proof.get("base_sha") != expected.base_sha
                or proof.get("repository") != expected.repository or proof.get("pr_number") != expected.number
                or proof.get("sonar_gate") != "OK" or proof.get("merge_performed") is not False
                or not observed or not timedelta(0) <= now - observed <= timedelta(minutes=5)):
            return result
    except Exception:
        # Network, schema, stale identity, or unavailable guard cannot clear a candidate.
        return result
    if type(expected.number) is not int or expected.number <= 0:
        return result
    result["pr_ready_for_approval"] = True
    result["needs_you"][-1] = (
        f"PR #{expected.number} ({candidate_head_sha[:8]}) has fresh exact-revision checks. "
        "Review and approve before promotion; recheck before merging."
    )
    return result


def markdown(digest):
    return ("# " + digest["greeting"] + "\n\nEvidence: " + digest["evidence_mode"] + "\n\n"
            + "\n".join("- " + line for line in digest["outcomes"])
            + "\n\n## Needs you\n\n" + "\n".join("- " + line for line in digest["needs_you"]) + "\n")


def read_envelope(stream):
    limit = 2 * 1024 * 1024
    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Evidence envelope exceeds limit")
    payload = json.loads(raw.decode("utf-8-sig"))
    if (not isinstance(payload, dict) or "watch" not in payload or
            set(payload) - {"watch", "repair", "recovery", "main"} or
            any(value is not None and not isinstance(value, dict) for value in payload.values()) or
            not isinstance(payload["watch"], dict)):
        raise ValueError("Invalid evidence envelope")
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", action="store_true")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args()
    # Accept data only. The operator, not an agent-controlled argument, chooses
    # which artifacts to pipe into stdin. Never open an arbitrary file path.
    payload = read_envelope(sys.stdin.buffer)
    result = generate_digest(payload["watch"], repair=payload.get("repair"), recovery=payload.get("recovery"),
                             main=payload.get("main"), fixture=args.fixture)
    print(json.dumps(result, indent=2) if args.format == "json" else markdown(result), end="\n")


if __name__ == "__main__":
    main()
