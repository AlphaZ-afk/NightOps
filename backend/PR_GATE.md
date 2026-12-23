# Exact PR quality and promotion verification

NightOps verifies, but never automatically merges, a trusted same-repository PR targeting `main`. The human operator must retain the independently approved **base SHA**, **candidate head SHA** and **candidate branch**; do not derive the intended candidate from whatever happens to be on the PR when verifying.

## CI contract

- `NightOps quality` runs on `pull_request` targeting `main`, regular pushes to `main`, and a manual main run. Forks or untrusted PR author associations fail admission before checkout. Only the exact same-repository trusted PR scanner step gets the Sonar token. No `pull_request_target`, credential persistence, or altered coverage threshold/exclusion is used.
- Both workflows check out and verify the exact PR head commit rather than the synthetic PR merge ref. The PR quality workflow also requires the exact event base commit to still be `origin/main`.
- Sonar gets explicit PR number/head branch/base/SCM revision and waits for the real gate. A failed or unavailable scan is not a success. The separate backend Docker workflow must pass its network-disabled tests.

## Read-only verifier

From the repository root, with the existing Python requirements installed:

```powershell
python -B backend/pr_gate.py --repository AlphaZ-afk/NightOps --pr <NUMBER> --base-sha <APPROVED_BASE_SHA> --head-sha <APPROVED_CANDIDATE_SHA> --head-ref <APPROVED_CANDIDATE_BRANCH> --sonar-project AlphaZ-afk_NightOps
```

The PR must be open, same-repository, trusted, ready for review, mergeable and clean. If transitioning a draft to ready triggers a new workflow run, wait for the *latest* PR checks; earlier green runs are insufficient. Supply `NIGHTOPS_GITHUB_READ_TOKEN` and `SONAR_TOKEN` through the environment only if required. Prefer limited read access; no token is printed and the verifier makes GET requests only to the fixed GitHub and SonarCloud HTTPS origins. Public unauthenticated access may be rate-limited; errors stop verification.

A live result is explicitly labeled `evidence_mode: live_read_only_api`. It binds both workflow IDs/paths, exact run attempts, successful real job/required step conclusions and GitHub Actions check-suite/check-run identities. SonarCloud's documented PR listing supplies `commit.sha`, branch, base, PR number and analysis date. This metadata must agree before and after the exact PR quality-gate read; the scan has to fall within the successful quality job and be no older than 24 hours. The existing six new-code thresholds must all be present, unignored and green. Repeated GitHub/Sonar reads reject changed evidence.

If the provider omits, ignores or changes a required condition, SHA, status, PR association or timestamp, or returns a rate limit/error, stop. Do not replace it with a main-branch result or relax the gate. The tool does not alter the PR, trigger scans or merge. Its result is point-in-time evidence only: re-run immediately before the independently approved promotion and use the expected head SHA as a merge precondition; stop if main has advanced. Actual workflow execution and exact PR analysis must still be verified live; fixture results are labeled `injected_fixture_or_adapter` and never establish real PR eligibility.

## Official API references

- [GitHub pull requests](https://docs.github.com/en/rest/pulls/pulls)
- [GitHub Actions workflow runs](https://docs.github.com/en/rest/actions/workflow-runs) and [workflow jobs](https://docs.github.com/en/rest/actions/workflow-jobs)
- [GitHub check suites](https://docs.github.com/en/rest/checks/suites) and [check runs](https://docs.github.com/en/rest/checks/runs)
- [GitHub pull_request event and head SHA](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows)
- [SonarCloud Web API](https://sonarcloud.io/web_api) (`api/project_pull_requests/list`, `api/qualitygates/project_status`)
- [SonarCloud analysis parameters](https://docs.sonarsource.com/sonarqube-cloud/analyzing-source-code/analysis-parameters/parameters-not-settable-in-ui)

Offline fixtures: `python -B -m pytest -q backend/test_pr_gate.py`; they use injected readers, not live GitHub/Sonar checks.
