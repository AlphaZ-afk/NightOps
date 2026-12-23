# Morning handover digest

Generate a short Markdown or JSON digest from persisted artifacts, without new
API/model calls or actions. The export schema is the one from
`execution_evidence.export`; the optional separate repair receipt wraps
`repair_reports.render_morning_report` as `report`. Pass the recovery proof
and later revision-bound main analysis receipt separately.

```powershell
$envelope = @{
  watch = (Get-Content -Raw -LiteralPath evidence.json | ConvertFrom-Json -AsHashtable)
  repair = (Get-Content -Raw -LiteralPath repair.json | ConvertFrom-Json -AsHashtable)
  recovery = (Get-Content -Raw -LiteralPath recovery-proof.json | ConvertFrom-Json -AsHashtable)
  main = (Get-Content -Raw -LiteralPath later-main-proof.json | ConvertFrom-Json -AsHashtable)
}
$envelope | ConvertTo-Json -Depth 100 -Compress | python -B backend/handover_digest.py --format markdown
```

Use `--format json` for a UI integration, or `--fixture` for a demonstration
using historical exports in offline tests. Historical timestamps are converted
to IST; a later main analysis never rewrites a historical watch outcome.
Use PowerShell 7 for this example; the CLI accepts a bounded JSON envelope on stdin,
not file path arguments. Omit unavailable optional keys. It does not overwrite
the original report.

A completed watch is not necessarily a passed quality gate. Recorded model
usage is reconciled to individual usage receipts, and a failed scan is
considered recovered only when a subsequent same-cycle scan is present.
Separate Docker evidence cannot establish independent review, Sonar
reanalysis or promotion. Green main checks are never a green PR.

After integration with `pr_gate.py`, the server may call
`verify_for_approval(digest, expected=..., github=..., sonar=...,
candidate_state=..., candidate_head_sha=...)` with independently known exact
candidate identity, the persisted candidate's approval state, and live
read-only clients. It calls the actual PR verifier, not a JSON proof file.
Any error, fixture, mismatch, or stale check leaves readiness false. A fresh
verified result changes only `pr_ready_for_approval`; it never changes
`promotion_ready`, merges, or approves anything. Recheck exact PR identity
and CI immediately before any separately authorized promotion.

Tests are offline fixtures. They include rejecting stale, unbound, partial,
or contradictory evidence, and the rendering contract for a live check.
