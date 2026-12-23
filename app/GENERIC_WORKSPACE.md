# Generic repository workspace UI

The ordinary NightOps workspace (`/#workspace`) includes a repository
onboarding card, saved-run selector, activity timeline, verification receipts
and explicit controls. Existing scripted checks remain separate. There is no
new tab, timed-run-specific UI, local path, or automatic model call.

The generic runner API must be configured by the operator. Enter an exact
GitHub HTTPS repository URL and 40-character commit, then explicitly approve
read-only inspection. The API admits only its configured repository and
revision. A held or unknown checkpoint never enables tests automatically.

After supported discovery, the user may explicitly approve fixed,
network-disabled baseline tests. Only a bound successful baseline enables a
single-file structured replacement using one admitted source path and hash.
The candidate is operator-supplied, not AI output. Verification uses a disposable
snapshot. An independent exact remote PR check is optional and requires the
actual tested candidate, verified repository/Sonar binding, existing PR
number and head commit, and explicit read-only approval. No PR creation,
publication, merge, or independent model review is inferred by this UI.

The timeline displays actual persisted times and sanitized details. Test
results show recorded profile IDs, actual counts, exit codes, timing, and
isolation receipts. If a shell command was not persisted the UI says it was
not recorded. A running or stale checkpoint is not a successful result.
Reloading restores the saved run without replaying any action. Fixture
snapshots are labeled and cannot enable real controls.

Offline fixture tests:

```sh
node --test --experimental-test-coverage app/test-generic-activity.mjs
```

The optional browser contract uses a locally installed Chromium/Edge executable
specified by `NIGHTOPS_UI_BROWSER`, and the normal static export (`npm run build`).
It intercepts every request with a synthetic API and local static bundle; all
other origins are blocked. It tests consent, saved checkpoints and no POST
replay; it is **not** evidence of actual repository repair, GitHub or Sonar
execution.

```sh
node --test app/test-generic-activity-browser.mjs
```

Without a configured browser executable the optional browser contract is
skipped. The integrated backend and real PR quality gate require separate
verification.
