# Guarded Omega → Tirion worker

This route is deliberately **off by default**. The normal Python repair route is unchanged. Guarded mode admits only the real SonarCloud issue `AaKJr6N0mly3cZBwKoJb` (`css:S4649`, `backend/shift.html`, line 4) under the operator's exact file allowlist. The server re-fetches the current Sonar main analysis revision and finding, requires the analyzed commit to be an ancestor of the checkout, and compares the actual target blob to that revision.

## Isolation, without an unrestricted local shell

The host's actual Omega 1.5.0 `SubagentSupervisor`, `CommandSubagentRunner`, and file session store dispatch a fixed Tirion profile to a trusted Docker adapter. Docker receives only the verified public declaration and task metadata over stdin, not the host checkout, Git metadata, credentials or Docker socket. The worker is non-root, has a read-only root, bounded tmpfs, no network, dropped capabilities, no-new-privileges, CPU/memory/PID limits and no host mounts. Actual Tirion runs with no tools, fail-on-ask, one model request, 1,024 maximum output tokens, no subagents, and bounded wall time.

Before forwarding any provider request the host runs an independent conformance container from the exact immutable image. It verifies Docker inspect settings, then checks the worker's non-root identity, read-only root and absence of a network route, and the actual pinned CLI version. Failure means no live dispatch. The container's loopback-only HTTP gateway relays one bounded request through a stdio protocol to the host; the host permits only Groq's fixed HTTPS chat-completions endpoint, pinned `openai/gpt-oss-20b` model, no tools, and exact existing free-tier ledger reservation with a review slot preserved. The credential never enters the worker or supervisor. Missing usage, timeout, cancellation, duplicate, or uncertain execution is not automatically retried.

The validated structured response must change precisely the unique Georgia font declaration to add a generic serif fallback, preserving all other source. The existing workspace validates the patch and binds its SHA-256 and candidate digest to the durable delegation receipt; the existing Docker baseline/post-change verification and independent Omega reviewer remain required. A pending Sonar reanalysis/PR gate is not a passed gate or permission to merge.

## Offline preparation (no model calls)

Start Docker Desktop normally and wait for its engine; don't use a worktree as a substitute for OS containment. The Linux x86_64 vendor archive is pinned to official Tirion `v0.5.0.983` and the public SHA-256 in the Dockerfile. The download is approximately 288 MB. Build from the isolated directory, not from the user's source or configuration:

```powershell
docker build --platform linux/amd64 -t nightops-tirion:0.5.0.983 backend/tirion-container
$env:NIGHTOPS_TIRION_IMAGE_ID = docker image inspect nightops-tirion:0.5.0.983 --format '{{.Id}}'
python -B -c "import os,sys,json; sys.path.insert(0,'backend'); from tirion_container_boundary import DockerTirionBoundary; print(json.dumps(DockerTirionBoundary(os.environ['NIGHTOPS_TIRION_IMAGE_ID'],None,'').preflight()))"
```

Only after that real no-model probe passes may an authorized operator explicitly choose live mode. Set `NIGHTOPS_TIRION_INTEGRATION=1`, and `NIGHTOPS_SHARED_FREE_TIER_DB` to the existing reviewed shared SQLite ledger outside the checkout. Do not point it to a new empty DB or clear pending/stop reasons. Existing free-tier and Docker verification configuration is required. The file allowlist must include only the admitted HTML target; the tracked Docker snapshot must include that file and `backend/test_shift_html_contract.py` plus the normal backend test dependencies. The user's existing Groq credential is supplied to the trusted host process only; never copy it to the repo, Docker build arguments, Docker environment, console or browser. Set `NIGHTOPS_TIRION_LIVE_APPROVED=1` only with explicit live authorization and current free-tier capacity. No automatic fallback.

In the existing workspace, validate the actual Sonar issue, prioritize with Omega, then start guarded Tirion repair. The API and existing workspace show observed receipt and test states. A noncompleted receipt, unavailable Docker daemon or unavailable shared budget is a blocker, not a successful live run. The candidate quality gate must be independently verified before human approval/merge. Historical run logs are immutable.

The automated contract tests use synthetic mocked worker/provider responses and real Omega supervision; they are not evidence of a live Tirion model call. The conformance probe is a real, but no-model, test only when executed on an actual Docker daemon.
