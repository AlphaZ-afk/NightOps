# NightOps

**AI software reliability engineer for the Night Shift.** NightOps turns repository quality findings into an evidence-backed repair and handover workflow. Built for the WeMakeDevs Night Shift hackathon with Tirion, Omega and SonarQube Cloud.

## What the tools do together

- **SonarQube Cloud:** supplies real repository findings and quality-gate results; those results drive the investigation.
- **Omega:** coordinates scanning, prioritization, planning and repair review using distinct agent roles. Persisted checkpoints and timestamped events preserve completed work across supported restarts.
- **Tirion:** used to develop NightOps and address real SonarQube findings. A guarded Tirion worker/proposal pilot is included; unrestricted live CLI execution is disabled pending isolation verification. The recorded Tirion repair and Omega run are separate evidence unless a live handoff is explicitly shown.
- **Docker:** compares baseline and patched test outcomes in an isolated test container. Passing tests are not a substitute for independent review or a fresh Sonar quality gate.

```mermaid
flowchart LR
  S[SonarQube findings] --> O[Omega scan and plan]
  O --> P[Approved repair proposal]
  T[Tirion development and targeted repair] -. guarded pilot .-> P
  P --> D[Docker baseline and patch tests]
  D --> R[Omega independent review]
  R --> Q[Fresh Sonar analysis]
  Q --> H[Human review and approved delivery]
  O --> L[Durable run log and morning report]
```

## Start locally

Requirements: Node.js 24, Python 3.13, Git, and Docker Desktop for Docker verification. Use a trusted repository only. This is a local single-user service; do not expose it publicly.

From the checkout root in PowerShell:

```powershell
npm.cmd install
npm.cmd ci --prefix backend --ignore-scripts
python -m pip install -r backend/requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Configure the local `.env` using the example and backend documentation. Never commit credentials. For live free-tier Omega mode, set the appropriate Groq key, pinned supported model and the free-tier confirmations only after verifying your provider's billing protections. Use a private run directory outside the checkout; never reset shared quota state to retry an uncertain call.

Start the backend and frontend in separate terminals:

```powershell
python -B start_workspace.py
```

```powershell
npm.cmd run dev
```

Open [NightOps workspace](http://127.0.0.1:3000/#workspace). Keep both terminals and the computer awake during an unattended watch. Choose a trusted repository and objective. Approve actions only after reviewing their proposed scope. For the repository's connection profile and repair settings, see [backend setup](backend/README.md) and [repair API](backend/REPAIR_API.md).

### Offline verification

Run the offline test suite without provider credentials:

```powershell
python -m pytest -q backend -m "not docker_integration"
```

The GitHub Actions backend workflow also verifies offline tests. Docker verification can be configured using the documented test image and snapshot allowlist. A scripted fixture demonstrates the workflow without a live AI call; it must not be presented as live execution.

## Evidence and safeguards

- SQLite checkpoints and timestamped evidence exports capture observed actions and decisions. The six-hour watch is designed to monitor findings over time and avoid repeated identical model calls.
- Uncertain provider calls are not blindly replayed. Unknown outcomes, quota limits and incomplete verification remain explicit blockers.
- Repairs are restricted to trusted, permitted files; tests and review bind evidence to the actual patch. No automatic merge is enabled.
- Review logs and reports for sensitive source metadata before making them public. Never publish API tokens.

## Submission

- [GitHub source](https://github.com/AlphaZ-afk/NightOps)
- [SonarQube Cloud main branch](https://sonarcloud.io/dashboard?id=AlphaZ-afk_NightOps)
- [Night Shift rules and judging](https://www.wemakedevs.org/hackathons/nightshift/rules)
- Evidence: attach the final uninterrupted run log, current main-branch quality-gate result, genuine recovery recording, and demo video with the submitted project. Do not claim a passing gate, completed watch, or live handoff without those verified records.

Development tools: Tirion and OpenAI Codex. Runtime agent framework: Omega. Code-quality platform: SonarQube Cloud.

See LICENSE for project licensing.
