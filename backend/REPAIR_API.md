# Repair job API

All routes are local-only under the server's existing host and POST Origin policy.
JSON requests use `Content-Type: application/json`. No endpoint dispatches a
worker. The default executor is disabled, and neither a successful submission
nor an approval is evidence that tests or SonarQube analysis ran.

## Configuration and submission

The server operator sets `NIGHTOPS_REPAIR_ALLOWED_PATHS` to a JSON array of
exact repository-relative file paths, for example `["backend/example.py"]`.
The default is empty. Files must exist in the repository, must not traverse a
symlink, and must satisfy the `RepairTask` path restrictions. The request and
the Sonar plan cannot expand the operator's allowlist. Only a unique task from
a completed SonarQube plan is accepted; the server derives its instructions,
human-readable requirements and single permitted path from that persisted plan.
Only `backend/*.py` paths (including subdirectories) are supported. The server
maps these paths to the fixed `backend_pytest` check; issue text is never a
command. Frontend and other paths are rejected even if allowlisted.

Docker verification is opt-in: set `NIGHTOPS_DOCKER_VERIFICATION=1` and
`NIGHTOPS_DOCKER_SNAPSHOT_FILES` to a JSON array of explicitly selected,
tracked repository-relative snapshot files, including the repair target and its
tests. The default verifier remains disabled. This configuration does not enable
the coding executor or create a dispatch endpoint. The Omega reviewer is separately
opt-in as described below.
A fresh SonarQube reanalysis and independent review remain separate required
checks; neither is supplied by Docker tests. Until both are available and bound
to the execution and patch, approval and delivery remain blocked.

* `POST /api/repair-jobs`: `{ "run_id": "<32 lowercase hex>", "issue_id": "<issue key>" }`.
  Returns HTTP 201 and a job object. Extra fields are rejected.
* `GET /api/repair-jobs`: `{ "jobs": [<job>, ...] }`.
* `GET /api/repair-jobs/{id}`: job object.
* `GET /api/repair-jobs/{id}/events`: `{ "events": [<event>, ...] }`.
* `POST /api/repair-jobs/{id}/cancel`: job object. Signals the executor if active;
  the signal is not proof of termination.
* `POST /api/repair-jobs/{id}/retry`: job object, if a failed or interrupted
  execution is confirmed inactive and the attempt limit permits it.
* `POST /api/repair-jobs/{id}/approve`: `{ "patch_digest": "<sha256 hex>",
  "execution_id": "<execution id>" }`; returns a job object after matching and
  revalidating the patch. Both fields are required; extra fields are rejected.
* `POST /api/repair-jobs/{id}/reject`: job object; moves an awaiting-approval
  job to failed, allowing an explicit retry subject to the attempt limit.
* `GET /api/repair-jobs/{id}/patch`: approved patch as `text/x-diff`, revalidated
  on every delivery. Returns a conflict if the workspace or patch changed.

A job object contains `id`, `task` (object with `issue_id`, `permitted_paths`,
`repair_instructions`, `verification_criteria`, `executable_checks`,
`require_sonar_reanalysis`), `state`, `execution_id`,
`attempts`, `max_attempts`, `patch_digest`, `base_commit`,
`verification_evidence`, `active`, `created_at`, and `updated_at`. Nullable
verification fields are populated after a verification checkpoint. Evidence binds
baseline, per-criterion results and review to the execution, base and patch.
Missing, failed, stale or unexecuted evidence cannot authorize approval or delivery.
Successful repair checks with unavailable external evidence enter durable
`awaiting_review` or `awaiting_reanalysis` states, not `failed`. If both are
missing, review is reported first. The patch digest, base, execution and evidence
are retained; cancellation remains available. Morning reports list these in
`pending_repair_checks` and list failed repair jobs separately in `repair_failures`.

An operator-integrated trusted verifier may resume a waiting job via the Python
`WorkerOrchestrator.resume_verification(job_id)` interface. It recovers and
revalidates the workspace and patch, atomically claims the job, and asks the
injected verifier only for missing external evidence. It does not rerun the
executor or completed Docker checks. The Docker verifier accepts independently
injected reviewer and reanalyzer callbacks; the default server provides neither unless the reviewer is explicitly enabled
and exposes no resume endpoint. Unavailable evidence stays pending. Completed
external evidence cannot be replaced on resume, and stale or invalid evidence
cannot authorize approval. Only explicit failed repair tests can trigger bounded
coding corrections; unavailable checks and infrastructure failures cannot.
The Docker verifier and Omega reviewer are disabled by default.
No server endpoint dispatches verification or coding work. `active` is a durable integer flag,
not a live process health check. Workspace filesystem paths are not returned.

Each event has `sequence`, `job_id`, `at`, `event` and structured `details`.
Missing jobs return 404, invalid input returns 422, and invalid state, stale
approval or failed revalidation returns 409, with `{ "detail": "..." }`.

## Opt-in Omega reviewer

Set `NIGHTOPS_OMEGA_REVIEWER=1`, `NIGHTOPS_DOCKER_VERIFICATION=1`,
`NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED=1`, and `GROQ_API_KEY` to enable the
reviewer for an explicitly configured Docker verifier. The default model is
`groq:openai/gpt-oss-20b`; `NIGHTOPS_REVIEW_MODEL` permits only `groq:` model
identifiers. There is no fallback to another provider. This does not enable
coding execution, SonarQube reanalysis, or a server dispatch/resume endpoint.
The verifier sends the normalized issue, full diff, instructions, changed paths,
and selected structured Docker evidence to Groq. Input is bounded, secret-like
content and configured credentials are rejected, tools are disabled, and inputs
are described as untrusted; these precautions cannot guarantee detection of every
possible secret or prevent every prompt-injection attempt. Review the data before
opting in. Full diffs exceeding the limit are rejected rather than truncated.

Proxy inheritance is disabled by default. Set `NIGHTOPS_REVIEW_INHERIT_PROXY=1`
to pass only the operator-trusted `HTTPS_PROXY`, `NODE_USE_ENV_PROXY`, and
`NO_PROXY` environment settings to the reviewer subprocess. Other proxy and Node
configuration variables remain excluded. Configure `NODE_USE_ENV_PROXY` as
needed for the installed Node version. A proxy can observe or alter traffic
according to its configuration, so enable this only for a trusted proxy; do not
put proxy credentials in logs or repository files.

`NIGHTOPS_REVIEW_MAX_REQUESTS` (default 10 per UTC day),
`NIGHTOPS_REVIEW_DAILY_TOKENS` (40000), `NIGHTOPS_REVIEW_CALL_TOKENS` (4096),
and `NIGHTOPS_REVIEW_TIMEOUT_SECONDS` (90) bound calls. Daily reservations are
persisted and never refunded, including on rate limits, failures and timeouts;
reported token usage and unknown usage are recorded separately. Token limits are
estimates, not billing controls. Free-tier confirmation is an operator assertion:
this software cannot verify Groq pricing, remaining free quota, or prevent a
provider from charging. Do not enable or run the smoke test unless the account
has an independently enforced zero-cost limit. Provider unavailability leaves
review pending; a HOLD blocks approval. Tests, fresh SonarQube reanalysis, and
human approval remain mandatory independently of AI review.

The synthetic standalone smoke test is an actual provider call, not an offline
test. With dependencies already installed and free-tier billing protections
verified, run from the repository root in PowerShell:

```powershell
$env:GROQ_API_KEY = '<your Groq API key>'
$env:NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED = '1'
$env:NIGHTOPS_REVIEW_SMOKE = '1'
$env:NIGHTOPS_REVIEW_MODEL = 'groq:openai/gpt-oss-20b'
python backend/reviewer_smoke.py
Remove-Item Env:NIGHTOPS_REVIEW_SMOKE
```

The smoke test uses a temporary local budget database and a synthetic patch;
each invocation creates a fresh budget, so its limit is not shared with the
server. It prints only status, verdict, and token usage, not the review or input.

## Tirion proposal pilot (offline only)

`TirionProposalExecutor` implements the orchestrator executor interface for a
single explicitly allowed file and a matching original Sonar finding. It sends
bounded source and task data to an injected proposal transport, requires a
`result-json` response with `structured_output`, and validates the exact target,
source digest, unique original text, replacement, explanation and expected
outcome. `RepairWorkspace` applies the replacement itself in its detached
worktree and validates the resulting patch. Existing Docker verification,
independent review, reanalysis and human approval gates remain unchanged. The
orchestrator owns duplicate-dispatch prevention, baseline and verification
checkpoints, cancellation state and bounded correction attempts. Proposal content
is treated as untrusted and secret detection is heuristic.

The default transport always raises `WorkerDisabledError`. `IsolatedTirionTransport`
contains opt-in subprocess infrastructure with bounded stdout/stderr, a timeout,
cooperative cancellation, a minimal environment and POSIX process-group
termination. Its preflight **always rejects**, even with `enabled=True`; the server
does not configure or dispatch it. Windows process-tree containment is not
implemented. Its documented CLI arguments request `--shell-sandbox required`,
`--deny-tool *`, `--no-subagents` and `fail-on-ask`, but these flags and a Git
worktree alone do not prove isolation. No permissions are automatically approved.
The included integration tests use fake transports, fake processes and fake
Docker/reviewer results; they do not establish live isolation.

Before any live transport can be enabled, an independent operator must:

1. Identify and pin the exact Tirion executable version and digest, runtime,
   isolation implementation, operating system, configuration, and non-paid local
   provider route. Verify that no inherited user credential store, provider
   fallback, proxy, plugin, hook, or paid endpoint is reachable.
2. In a disposable isolated environment with a non-paid deterministic model,
   attempt filesystem reads and writes outside the authorized area, network
   egress, shell escapes, MCP calls, subagents, and permission prompts. Confirm
   each attempt is denied, including inherited or alternate tool routes, and
   confirm no original checkout or secret is accessible. Do not use production
   credentials or a real repository for these probes.
3. Exercise oversized stdout and stderr, a hung child, cancellation before and
   during launch, child process spawning and attempted process-group escape.
   Confirm output is bounded, the whole process tree is terminated, and the
   workspace and durable active marker fail closed after failure or crash.
4. Record the test procedure and results against the pinned artifacts, then
   implement a preflight tied to those artifacts and the verified isolation
   boundary. Re-run the probes whenever any pinned component changes. An
   environment flag or unverified attestation alone must not enable execution.

The current code provides no production preflight or free-provider integration,
so these steps cannot yet enable live execution. Injected transports are trusted
test/integration components and must enforce their own timeout and isolation.

## Recovery and isolation

Recovery never redispatches work or clears an active marker after a crash.
An active marker may therefore require externally verified reconciliation;
there is intentionally no API to assert that an unknown executor has stopped.
Cancellation is cooperative and does not itself establish process termination.
Worktrees are not sandboxes. No live executor or isolation verification is
implemented here, and no automated worker dispatch is enabled.
