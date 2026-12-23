# Generic repository runner (guarded beta)

This separate local path can onboard a **judge-provided public GitHub repository at an exact approved main commit**, discover deterministic supported test profiles, run real offline baseline tests, and verify an explicitly approved one-file replacement without modifying the original repository. It does not turn arbitrary repository instructions into commands, automatically access private repositories, run generic live AI inference, publish a branch, or merge.

## Supported scope

- Python stdlib projects with pytest tests and no external dependencies/custom pytest hooks.
- Node JavaScript/MJS/CJS with builtin `node:test`; no package installation or npm scripts.
- Other languages, missing test files, custom test configuration, dependency-heavy projects, huge trees, binary/sensitive-looking source, symlinks/submodules, and unverified GitHub/Sonar configurations are held explicitly.
- The application never executes code directly on the host. Tests run in a trusted operator-pinned local Linux image in a nonroot, read-only, network-none container, with dropped capabilities, bounded resources and a private tmpfs. It sends only the bounded approved committed snapshot over stdin. No checkout, host bind mounts, Git metadata, Docker socket, user credentials, or network access inside the worker.
- Repository code/test assertions remain untrusted. Passing tests does not prove absence of bugs or replace independent review.
- No generic Tirion model dispatch is enabled. The existing specific guarded NightOps issue still has its separate Omega/Tirion/Docker/review path; this runner labels a manually provided candidate `operator-supplied structured replacement; not AI output`. An AI-generated patch should never be represented as a user-supplied one.

## Operator setup

1. Verify the exact repository URL and approved 40-character main SHA. Only canonical HTTPS `https://github.com/owner/repository` is allowed. No token in the URL, no arbitrary clone command, no redirect to another host.
2. Use an existing independent local Git checkout with matching origin, or explicitly import a public repository:
   ```powershell
   $env:NIGHTOPS_GENERIC_IMPORT_ROOT = 'C:\Users\you\NightOpsData\imports'
   # Create this private directory yourself first.
   python -B backend/generic_import.py --repository-url https://github.com/owner/repository --base-commit <APPROVED_SHA> --candidate-branch nightops/judge-repair --sonar-project <APPROVED_SONAR_KEY> --candidate-path src/example.py --approve-public-import
   ```
   This imports only public main with no checkout, no Git hooks/credentials, and emits a grant for operator review. It stops if main differs. It does not install or run anything. Keep the grant private. A preexisting trusted clone is also valid.
3. Configure a private external `NIGHTOPS_GENERIC_STORE` (absolute path outside NightOps) and `NIGHTOPS_GENERIC_REPOSITORIES` as a JSON array of explicit operator grants. Exact schema:
   ```json
   [{"repository_url":"https://github.com/owner/repository","checkout":"C:\\Users\\you\\NightOpsData\\imports\\repo","base_commit":"<exact SHA>","candidate_branch":"nightops/judge-repair","sonar_project":"<exact project>","candidate_paths":["src/example.py"],"approve_tests":true,"image_id":"sha256:<trusted existing local Linux image ID>"}]
   ```
   Set `approve_tests:false` and `image_id:null` for discovery-only access. Permit only reviewed production source paths, not test files, scripts, hooks or config files. The operator—not repo content or a model—selects permissions. The existing trusted NightOps backend test image has Python, pytest and Node, but a generic repo requiring other dependencies is held; no automatic download/install.
4. Run the normal local single-user NightOps server, with these environment variables inherited by the trusted backend. Do not expose the service publicly. The generic routes are disabled without an explicit grant/store. Do not change an active work session's configuration or reuse its run store.

## Local API

Requests are JSON. The existing server only accepts localhost and same-origin POSTs. Use `Origin: http://127.0.0.1:<port>` when operating via CLI.

- `POST /api/generic/discover`: `{repository_url,base_commit,read_only_confirmed:true}`. Discovers actual committed regular text blobs, normalized stack/test profiles, candidate file/source SHA allowlist and immutable manifest SHA. Held profiles describe why.
- `GET /api/generic/runs`, `GET /api/generic/runs/{id}`: durable snapshots, timestamps and actual outcomes (no hidden command output). Discovery is read-only.
- `POST /api/generic/runs/{id}/baseline`: `{manifest_sha256,approve_tests:true}`. Runs only supported fixed test profiles with explicit operator permission. A durable claim prevents silent replay. Test failures, timeout, missing tools/image, dependency errors and failed cleanup hold the run.
- `POST /api/generic/runs/{id}/verify-patch`: `{manifest_sha256,approve_patch:true,target_path,original_text,replacement_text,source_sha256}`. Requires a successful baseline, unchanged grant/manifest, unique exact fragment, one approved source path, and no secret-like data. Generates its own canonical bounded diff from immutable source and candidate. Runs identical fixed test profiles and checks nondecreasing passed count, exact image and distinct snapshots. Original Git repository is never modified. Candidate receipt binds target path, full source/candidate/patch SHA256, actual baseline and candidate results. No automatic publication or merge.
- `POST /api/generic/runs/{id}/binding`: `{manifest_sha256,approve_binding:true}`. Optional exact GitHub and Sonar project binding, via fixed-origin read-only GETs. Use separate limited `NIGHTOPS_GENERIC_GITHUB_READ_TOKEN` (optional for public repo), `NIGHTOPS_GENERIC_SONAR_READ_TOKEN` (required) in trusted process environment, never source/UI/arguments. Main must still be the exact approved SHA; Sonar project binding and last analyzed revision must agree. Cloud binding uses the read-only project navigation metadata validated against the exact ALM URL; this internal endpoint can evolve, so unavailable or changed schema is held rather than guessed.
- `POST /api/generic/runs/{id}/pr-gate`: `{manifest_sha256,approve_pr_read:true,pr_number,head_sha}`. Optional, only after verified candidate tests and repository binding. The operator must independently create/upload an explicitly authorized candidate PR. The read-only verifier checks exact one-file remote tree change, actual remote blob SHA256 equals tested candidate, the exact configured head branch and approved base, and NightOps-compatible required GitHub checks plus actual fresh Sonar PR gate using existing strict verifier. Repositories without compatible workflows or proof are held. No merge, push, workflow changes or branch protection edits.

The generic flow is deliberately independent of the existing specific live Omega/Tirion route. If the operator wants a generic AI-generated patch, a separate reviewed isolation/admission/receipt extension is required, with an independently approved issue, bounded model budget and actual provider evidence. Do not bypass the exact existing Tirion allowlist. Every failed or interrupted execution remains a durable hold; no automatic retry.

## Verification

`python -B -m pytest -q backend/test_generic_repository.py -m "not docker_integration"` runs local fixture repository tests and adversarial contract checks without network or model calls. The API fixture runner is explicitly synthetic. To run actual isolated tests against the two fixture repositories using a currently available, trusted immutable test image, set `NIGHTOPS_GENERIC_DOCKER_TEST=1` and run `python -B -m pytest -q backend/test_generic_repository.py -m docker_integration`. These are deterministic fixtures with genuine Docker baseline/candidate tests, not live model proposals.
