"""Fail-closed boundary for a future isolated Tirion headless worker.

No subprocess, network access, workspace repair, or worker execution is provided.
The output validator is usable offline; it does not authenticate worker output.
"""
import json
import math
from dataclasses import dataclass
from typing import Any

MAX_OUTPUT_BYTES = 1_048_576
MAX_TIMEOUT_SECONDS = 3600.0


class WorkerDisabledError(RuntimeError):
    """Execution is unavailable until secure isolation is implemented."""


class InvalidWorkerOutput(ValueError):
    """The proposed worker response does not satisfy the offline contract."""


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
