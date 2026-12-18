# NightOps | Night Shift

A local, single-user TypeScript maintenance worker. It finds unused named imports, uses Omega Scanner and Planner agents to analyze and prioritize candidates, checks proposed edits with TypeScript, and asks an Omega Reviewer to evaluate the evidence. The operator can approve a patch for download. No commits, pushes, installs in the target checkout or merges are performed.

## Run locally

Use Node 24 and Python 3.13. From the project root in PowerShell run

```powershell
npm.cmd install
npm.cmd ci --prefix backend --ignore-scripts
python -m pip install -r backend/requirements.txt
npm.cmd run build
.\NightShift.cmd
```

Open http://127.0.0.1:8472/shift. On Linux use `python -m uvicorn server:app --app-dir backend --host 127.0.0.1 --port 8472` with environment variables set. Use one worker. Leave the machine awake. Closing the browser is fine. The ordinary chat and standalone HTML previews remain scripted demos. The served workspace links to Night Shift on port 8472.

The default scan covers the local app directory. To use another trusted checkout, set NIGHTOPS_ROOT to its absolute source directory. Use a local private NIGHTOPS_RUNS directory outside OneDrive for sensitive projects. Never expose this unauthenticated service to the network. Do not point it at untrusted projects. TypeScript module resolution can read dependencies outside the selected root.

## Two modes

- Scripted test runs the real scanner, compiler and Omega runtime with predetermined provider responses. No API key needed. It is not a live AI run.
- Live scan uses the provider specified by OMEGA_MODEL. Copy .env.example to .env and set a vendor:model supported by your provider and Omega, and the matching key in the local file. For example, use an available OpenAI model and OPENAI_API_KEY. Do not commit credentials. Model calls can incur costs. Review provider privacy settings before sending any source metadata. The worker passes import declarations, paths, hashes, selected edits and compiler counts to the configured model. Model tools are disabled. Telemetry opt-outs are set in the worker. Validate outbound network policy before running live.

Watch mode requires a live model. It scans immediately, then checks every 15 minutes until at least 6 hours and 1 minute after start. Agents run on changed candidates instead of billing repeatedly for identical input. Use a repository with actual ongoing maintenance work. Idle time and empty scans alone do not demonstrate six hours of agent work. Each cycle retains at most 40 candidates and selects at most 10. Only the latest eligible patch is offered. Review can wait until morning. A server interruption counts toward wall time, so use a separate uninterrupted watch for submission evidence.

## Evidence and recovery

Each completed phase is stored in SQLite under backend/runs, along with UTC event logs exported as JSON Lines. The app manages persistence around Omega runAgent calls. In-flight work can repeat after interruption. No repository writes occur on retries. Pause and stop discard a pending result but do not cancel an already submitted provider call. After three failures the run stops. Logs include filenames and may contain sensitive data. Review before sharing.

Start a short run, wait until triage is saved, stop the process, then restart with the same settings and database. The restarted worker resumes the pending phase. Capture both processes and the history in the video. Use a separate live watch without intervening for the six-hour log. Download the log and report from /shift. A digest and per-file hashes prevent stale export approvals. Inspect the patch and run git apply --check relative to the chosen source folder before applying manually. Verification compares a fixed TypeScript compiler profile before and after, not the repository's own tests or a Sonar quality gate.

Run `python -m pytest -q backend/test_server.py`. The crash test deliberately exits a child process using a synthetic checkpoint. It does not substitute for the live recovery demo.

## Submission status

[WeMakeDevs Night Shift](https://www.wemakedevs.org/hackathons/nightshift)

Development tools used include OpenAI Codex and Tirion. See [backend documentation](backend/README.md) for agent configuration and budgets. No live six-hour run or passing quality gate is claimed here.

For CI, configure GitHub repository variables SONAR_PROJECT_KEY and SONAR_ORGANIZATION and the repository secret SONAR_TOKEN. Run the NightOps quality workflow on main.


