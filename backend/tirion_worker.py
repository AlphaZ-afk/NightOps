"""Fail-closed boundary for a future isolated Tirion headless worker.

No subprocess, network access, workspace repair, or worker execution is provided.
The output validator is usable offline; it does not authenticate worker output.
"""
import json
import math
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

MAX_OUTPUT_BYTES = 1_048_576
MAX_TIMEOUT_SECONDS = 3600.0


class WorkerDisabledError(RuntimeError):
    """Execution is unavailable until secure isolation is implemented."""


class InvalidWorkerOutput(ValueError):
    """The proposed worker response does not satisfy the offline contract."""


@dataclass(frozen=True)
class RepairTask:
    """Untrusted planning input, not authorization to execute a repair."""

    issue_id: str
    permitted_paths: tuple[str, ...]
    repair_instructions: str
    verification_criteria: tuple[str, ...]
    executable_checks: tuple[str, ...] = ()
    require_sonar_reanalysis: bool = False
    sonar_issue_json: str = ''

    def __post_init__(self):
        for value in (self.issue_id, self.repair_instructions):
            if not isinstance(value, str) or not value.strip() or len(value) > 4096:
                raise ValueError("Task text must be non-empty and bounded")
        if not isinstance(self.permitted_paths, tuple) or not 0 < len(self.permitted_paths) <= 100:
            raise ValueError("Task must specify permitted paths")
        for value in self.permitted_paths:
            if not isinstance(value, str) or not value or len(value) > 1024 or "\\" in value or "\x00" in value:
                raise ValueError("Invalid permitted path")
            path = PurePosixPath(value)
            if path.is_absolute() or str(path) != value or any(
                part in {"", ".", ".."} or part.startswith(".") or ":" in part for part in path.parts
            ):
                raise ValueError("Unsafe permitted path")
        if (not isinstance(self.verification_criteria, tuple) or not 0 < len(self.verification_criteria) <= 100
                or any(not isinstance(item, str) or not item.strip() or len(item) > 4096
                       for item in self.verification_criteria)):
            raise ValueError("Task must specify bounded verification criteria")
        if (not isinstance(self.executable_checks, tuple)
                or any(check != 'backend_pytest' for check in self.executable_checks)
                or len(self.executable_checks) > 1
                or type(self.require_sonar_reanalysis) is not bool):
            raise ValueError("Invalid executable checks or reanalysis requirement")
        if not isinstance(self.sonar_issue_json, str) or len(self.sonar_issue_json.encode('utf-8')) > 8192:
            raise ValueError("Invalid Sonar issue data")
        if self.sonar_issue_json:
            try:
                issue = json.loads(self.sonar_issue_json)
                if not isinstance(issue, dict) or issue.get('key') != self.issue_id:
                    raise ValueError()
            except (ValueError, RecursionError):
                raise ValueError("Invalid Sonar issue data") from None


@dataclass(frozen=True)
class WorkerRequest:
    """Future execution request; timeout is a finite, positive wall-clock bound."""
    prompt: str
    timeout_seconds: float = 60.0

    def __post_init__(self):
        if not isinstance(self.prompt, str) or not self.prompt.strip():
            raise ValueError("prompt must be a non-empty string")
        t = self.timeout_seconds
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or not 0 < t <= MAX_TIMEOUT_SECONDS:
            raise ValueError("timeout_seconds must be finite and within (0, 3600]")


def execute(request: WorkerRequest) -> dict[str, Any]:
    """Always fail closed, regardless of request, environment, or configuration.

    Future implementations must enforce the wall-clock timeout by terminating the
    entire isolated process tree and draining bounded output before returning.
    This interface intentionally does not implement that unsafe placeholder.
    """
    raise WorkerDisabledError("Tirion execution is disabled pending secure isolation")


def validate_output(raw: bytes) -> dict[str, Any]:
    """Validate bounded UTF-8 JSON: exactly {status: 'ok', result: string}.

    Reject duplicate keys, nonstandard numeric constants and extra fields. This
    validates structure only; callers must treat result as untrusted content.
    """
    if not isinstance(raw, bytes) or len(raw) > MAX_OUTPUT_BYTES:
        raise InvalidWorkerOutput("output must be bounded bytes")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise InvalidWorkerOutput("duplicate key")
            result[key] = value
        return result

    def reject_constant(value):
        raise InvalidWorkerOutput("invalid JSON constant")

    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise InvalidWorkerOutput("invalid UTF-8 JSON output") from exc
    if not isinstance(obj, dict) or set(obj) != {"status", "result"} or obj["status"] != "ok" or not isinstance(obj["result"], str):
        raise InvalidWorkerOutput("output does not match worker response schema")
    return obj
