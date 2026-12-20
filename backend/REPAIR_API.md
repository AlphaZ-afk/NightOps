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
criteria and single permitted path from that persisted plan.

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
`repair_instructions`, `verification_criteria`), `state`, `execution_id`,
`attempts`, `max_attempts`, `patch_digest`, `base_commit`,
`verification_evidence`, `active`, `created_at`, and `updated_at`. Nullable
verification fields are populated after a verification checkpoint. Evidence binds
baseline, per-criterion results and review to the execution, base and patch.
Missing, failed, stale or unexecuted evidence cannot authorize approval or delivery.
The production verifier and reviewer are disabled pending operational isolation;
no verification command is currently executed. `active` is a durable integer flag,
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
