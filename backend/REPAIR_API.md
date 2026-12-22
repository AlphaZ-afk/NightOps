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
reported token usage and unknown usage are recorded separately. Where Omega
reports `reasoningTokens`, the existing `output_tokens` counter includes both
visible output and reasoning, once each. A separate `<budget database>.reasoning.sqlite`
sidecar records the reported reasoning subtotal and number of reports without
migrating the existing budget database. Missing sidecar history is not evidence
that older calls used no reasoning tokens. Per-call usage retains the separate
fields, and a reported total must reconcile with their sum. Token limits are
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

## Synthetic end-to-end demonstration

The demo creates a **separate synthetic Git repository**, with an initial fixture
commit only, under the supplied initially empty directory. It never commits the
repair. It selects a clearly labeled synthetic Sonar-style maintainability issue
(`if flag == True`). By default it is synthetic, not a live SonarQube finding.
Both modes require the local
`nightops-backend-test` Docker image and run genuine baseline and post-repair
Docker checks. No image is pulled; build it in advance as described in
`backend/README.md`. Missing Docker or failed tests fails closed.

From the repository root in PowerShell, with Python dependencies installed:

```powershell
python backend/repair_demo.py --directory .\repair-demo-run --mode offline
```

New fixtures test `True`, `False`, `None`, `0`, `1`, `2`, empty strings and
non-empty strings, including exact `bool` return types. An actual pytest
assertion failure can trigger bounded correction. Correction prompts include the
bounded, secret-checked source from the immutable base commit alongside the
current source and retain the original task instructions. Feedback contains only
sanitized summary counts and allowlisted fixture case names, never raw test
output. For the exact controlled fixture, trusted expectations cover all eight
cases. Expected versus actual values for failed cases are included only when a
static, non-executing check recognizes the simple `return bool(flag)` function;
otherwise actual values are withheld rather than inferred from untrusted output.
Infrastructure errors, timeouts and missing evidence do not trigger coding
corrections. From the first proposal the fixture supplies concrete JSON inputs,
expected values and exact return types, and requires equality rather than truthiness.

Each `candidate_tested` event binds the source and patch digests to the job,
execution, base commit, test counts and allowlisted failed cases. Corrections see
at most two rejected summaries, not rejected code or logs. Repeating an exact
failed source for the same base stops the job with `correction_cycle` before
applying it or running Docker again. This does not detect semantic equivalents
with different source bytes. `best_tested_candidate` records improvements by
passing status, then more passes and fewer failures. Its patch is stored privately
in the local event database, omitted from public events and reports, and never
restored or authorized for delivery by this ranking. A 7/8 result still fails.
Historical checkpoints without candidate metadata are not backfilled.

Workspace failures now emit closed `failure_diagnostic` stage/category values in
job events and the demo's `dispatch_error`; raw exception text, paths, Git output
and credentials are excluded. Diagnostics distinguish worktree modification,
patch generation, validation, Git operations and checkpoint persistence. If the
job database itself is unavailable, persisting the diagnostic or transitioning
the job may fail; the original exception is retained and the active marker may
require external reconciliation. Historical events cannot identify a cause that
was not recorded.

Atomic source and checkpoint replacement retries at most twice, and only for
Windows error 32 (sharing violation) or 33 (lock violation). Before a retry the
source and temporary file are revalidated. Generic access denied, Git failures,
SQLite lock errors, provider calls and uncertain outcomes are not retried.
Checkpoint writes use a unique temporary file, check for intervening changes,
and update in-memory events only after successful replacement. These checks are
not an interprocess lock; operators must still avoid concurrent workspace writers. A missing `patch_validated` event after two
`patch_generated` events is consistent with reverse-Git validation or its
following checkpoint failing; it does not prove which happened or that Windows
locking was responsible.

Offline mode deterministically replaces the fixture's Boolean literal comparison
with an equality operation and Boolean conversion, preserving its original
behavior and return type. It does not call an AI provider or claim a successful
SonarQube reanalysis. Independent review and SonarQube reanalysis remain
`not_executed`, so approval is blocked.

For a **fresh** live Omega demonstration, use an initially empty new directory;
do not delete or alter an existing demo's databases. The following configuration
allows one initial proposal, up to two bounded corrections, and one independent
review (four requests and up to 16,384 locally reserved tokens). A correction is
only attempted after qualifying failed test evidence; it is not guaranteed to
succeed. A validated identical replacement is classified as `no_change_proposal`;
on a correction, one additional distinct prompt may be attempted within the
three-proposal ceiling. Proposal reservations protect one remaining request and
its token (and, in paid mode, monetary) allowance for independent review. They do
not guarantee that review succeeds or bypass a provider quota. Verify your account's actual available quota and billing controls first,
and explicitly enable free-tier-only mode:

```powershell
$env:GROQ_API_KEY = '<your Groq API key>'
$env:NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED = '1'
$env:NIGHTOPS_DEMO_LIVE = '1'
$env:NIGHTOPS_FREE_TIER_ONLY = '1'
$env:NIGHTOPS_REVIEW_MODEL = 'groq:openai/gpt-oss-20b'
$env:NIGHTOPS_REVIEW_MAX_REQUESTS = '4'
$env:NIGHTOPS_REVIEW_DAILY_TOKENS = '16384'
$env:NIGHTOPS_REVIEW_CALL_TOKENS = '4096'
python backend/repair_demo.py --directory .\repair-demo-live\fresh-2b7 --mode live
Remove-Item Env:NIGHTOPS_DEMO_LIVE
```

Free-tier mode requires `NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED=1` and permits only
`groq:` models. It pins the selected model and limits to the demo database and
never falls back to another model or provider. The hard ceilings are 10 requests
per UTC day, 40,000 reserved tokens per UTC day, and 4,096 tokens per request;
the variables above can set lower ceilings. Proposal and review share the same
reservations. Four requests leave no extra reservation for a failed review or
other additional call after two corrections; quota exhaustion is not reset to
make room. Only one request may be in flight, and a crash while it is in
flight requires reconciliation rather than a retry. Exhausting a local limit,
provider rate limiting or reported quota exhaustion stops subsequent requests
in that demo, including after restart. Missing or excessive provider token
usage also stops calls and does not accept that response as review or proposal
evidence. Stop reasons and token usage are recorded in the local report. Both
proposal and reviewer request up to 1,536 output tokens within the existing
per-call reservation; the allowance shrinks for smaller budgets or larger inputs.
Both request `low` reasoning effort only for `groq:openai/gpt-oss-20b`, supported
by the installed Omega run-model settings and Groq adapter. Other models are not
given an unverified effort value. Reasoning tokens reported by Omega count toward
the per-call limit, in addition to input and visible output; they are not added a
second time from `totalTokens`.

Free-tier mode does **not** require monetary budget or token-rate variables. Its
local token accounting is not a provider billing record: the confirmation is an
operator assertion, not proof that Groq enforces zero billing. Independently
verify your account's billing and quota controls before making any live call.
Limits are per demo directory, not account-wide; creating another directory
does not reset the provider's quota and must not be used to evade limits.

To explicitly resume **only** an existing pending independent review, retain the
original model, mode and pinned limits, configure the same required confirmation
and credentials, and run:

```powershell
$env:NIGHTOPS_DEMO_LIVE = '1'
python backend/repair_demo.py --directory .\repair-demo-live\fresh-2b7 --mode live --resume-review
Remove-Item Env:NIGHTOPS_DEMO_LIVE
```

The existing job must be inactive and awaiting review. The verifier recomputes
the tracked-file snapshot digest and checks the immutable Docker image, base,
patch, original baseline and post-repair evidence both before and after review;
it does not rerun coding, Docker tests or SonarQube analysis. Every new review
requires another normal budget reservation. Exhausted, rate-limited, uncertain,
or in-flight budgets remain blocked; this command does not reset or increase
limits or authorize a provider charge. Missing SonarQube reanalysis and human
approval still block delivery. Review-only resumption of a historical fixture
retains its historical test evidence: it does **not** retroactively run the new
non-boolean tests or claim that they passed. Use a new fixture run to obtain
that stronger test evidence. Existing runtime databases are not migrated by
this feature.

The morning report's `repair_lifecycle` distinguishes a persisted generated
patch, rejected verification checkpoints, a subsequent correction checkpoint,
passing patch verification, a bound independent review (including rejection),
and the separate `awaiting_approval` state. `verified` means the recorded repair
tests passed; it does not by itself mean that review, SonarQube reanalysis or
human approval passed. Correction classifications describe observed checkpoints,
not proposals that failed before a checkpoint; unavailable history is reported
as unknown rather than guessed. An unobserved patch is likewise not asserted to
have never been generated.

For the existing paid-budget path, set `NIGHTOPS_FREE_TIER_ONLY=0` and configure
positive `NIGHTOPS_COST_BUDGET_USD`, `NIGHTOPS_INPUT_USD_PER_MILLION`, and
`NIGHTOPS_OUTPUT_USD_PER_MILLION` with independently verified values. Existing
paid-mode reservations and approval safeguards remain in force.

To select a real issue instead, first analyze the same fixture source in your
SonarQube project and identify its `python:S1125` issue at line 2 of
`backend/core.py`. Configure the existing read-only SonarQube client and pass
its exact issue key (the branch is optional):

```powershell
$env:NIGHTOPS_DEMO_LIVE = '1'
$env:SONAR_TOKEN = '<your read-only SonarQube token>'
$env:SONAR_PROJECT_KEY = '<your fixture project key>'
$env:SONAR_BRANCH = '<your analyzed branch>'
python backend/repair_demo.py --directory .\repair-demo-sonar --mode live --sonar-issue '<issue key>'
```

The same live-mode Groq and budget variables above must also be set. The
read-only selection requires a unique matching issue, path, rule and line; it
does not prove that the remote analysis corresponds to the fixture commit. The
operator must verify that correspondence. A first live invocation can create
the fixture before selection fails; analyze the generated `fixture` directory,
then rerun with the actual issue key. The selected finding is checkpointed
and not re-fetched on restart. This selection does not perform reanalysis after
repair and does not satisfy that approval gate.

Proposal diagnostics are persisted as closed, sanitized category names in a
separate `proposal_calls.sqlite.diagnostics.sqlite` database and included in `morning-report.json` under
`proposal_diagnostics`. Categories distinguish network connectivity,
authentication, rate limiting, quota exhaustion, model availability, missing
usage, invalid or incomplete responses, output-token exhaustion, provider or
subprocess timeout, and unavailable budget. A category is a best-effort
classification of available error metadata, not proof of a root cause. Model
output, credentials, proxy values and provider error messages are not included
in diagnostics. The optional `NIGHTOPS_REVIEW_INHERIT_PROXY=1` setting applies
to both proposal and review calls through the same restricted subprocess
environment. Provider usage and budget reservations are accounted separately;
reported usage is preserved even when an incomplete response is rejected.

Older pending checkpoints did not store an execution ID or diagnostic category.
A crash between checkpoint creation and its diagnostic sidecar can have the same
appearance. The report counts these as `legacy_pending_without_execution_id`; it cannot
infer their individual cause from `unknown_usage` or retrospectively attribute
them to an execution. They remain pending and are not retried automatically.

The proposal and reviewer share the persistent `NIGHTOPS_REVIEW_*` request and
token reservations. Only paid-budget mode additionally reserves an estimated
amount at the higher configured token rate. Neither local accounting mode is a
provider billing record. The proposal
call stores an at-most-once reservation before sending: a crash, cancellation,
rate limit, or ambiguous response leaves the call pending and prevents replay.
`jobs.sqlite`, `proposal_calls.sqlite`, `budget.sqlite`, `demo.json`,
`proposed.patch`, and `morning-report.json` retain checkpoints and evidence.
The demo report embeds the same morning-report format used by the server endpoint.
Re-running the same command reads the saved job and never redispatches a job
that has already started. `.demo.lock` is a persistent file with an OS-held lock;
the OS releases the lock on process exit. A crash may leave an active job marker;
never clear that marker until an operator has confirmed every previous process is
stopped and reconciled uncertain provider calls. Such jobs are not
automatically resumed. Inactive preparing/running/verifying checkpoints are
marked interrupted on restart; completed jobs and queued jobs are recovered
without replaying a started provider call. This conservative recovery does not
reconstruct a lost provider response or run a live SonarQube reanalysis. Human approval remains
blocked until all real evidence is present and independently validated.

## Recovery and isolation

Recovery never redispatches work or clears an active marker after a crash.
An active marker may therefore require externally verified reconciliation;
there is intentionally no API to assert that an unknown executor has stopped.
Cancellation is cooperative and does not itself establish process termination.
Worktrees are not sandboxes. No live executor or isolation verification is
implemented here, and no automated worker dispatch is enabled.
