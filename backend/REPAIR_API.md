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
the coding executor, create a dispatch endpoint, or provide a reviewer.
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
injected reviewer and reanalyzer callbacks; the default server provides neither
and exposes no resume endpoint. Unavailable evidence stays pending. Completed
external evidence cannot be replaced on resume, and stale or invalid evidence
cannot authorize approval. Only explicit failed repair tests can trigger bounded
coding corrections; unavailable checks and infrastructure failures cannot.
The Docker verifier is disabled by default and the reviewer remains unavailable.
No server endpoint dispatches verification or coding work. `active` is a durable integer flag,
not a live process health check. Workspace filesystem paths are not returned.

Each event has `sequence`, `job_id`, `at`, `event` and structured `details`.
Missing jobs return 404, invalid input returns 422, and invalid state, stale
approval or failed revalidation returns 409, with `{ "detail": "..." }`.

## Recovery and isolation

Recovery never redispatches work or clears an active marker after a crash.
An active marker may therefore require externally verified reconciliation;
there is intentionally no API to assert that an unknown executor has stopped.
Cancellation is cooperative and does not itself establish process termination.
Worktrees are not sandboxes. No live executor or isolation verification is
implemented here, and no automated worker dispatch is enabled.
