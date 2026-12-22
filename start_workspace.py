"""Start the local NightOps workspace using this checkout's settings only."""
import os
from pathlib import Path
import sys
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent

def configure():
    os.chdir(ROOT)
    project = dotenv_values(ROOT / ".env", interpolate=False)
    for name in ("GROQ_API_KEY", "SONAR_TOKEN", "SONAR_PROJECT_KEY", "SONAR_BRANCH",
                 "OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
        os.environ.pop(name, None)
    for name in ("GROQ_API_KEY", "SONAR_TOKEN", "SONAR_PROJECT_KEY", "SONAR_BRANCH"):
        if project.get(name):
            os.environ[name] = project[name]
    # Local reservation estimates only. These settings cannot change provider billing.
    os.environ.update(OMEGA_MODEL="groq:openai/gpt-oss-20b",
                      NIGHTOPS_CALL_TOKENS="4096", NIGHTOPS_TOKEN_BUDGET="16384",
                      NIGHTOPS_INPUT_USD_PER_MILLION="0.17", NIGHTOPS_OUTPUT_USD_PER_MILLION="0.36",
                      NIGHTOPS_COST_BUDGET_USD="0.00589824",
                      DO_NOT_TRACK="1", OTEL_SDK_DISABLED="true", OMEGA_TELEMETRY="0",
                      OMEGA_TRACE_EXPORT_MODE="off", OMEGA_NO_UPDATE_CHECK="1")
    if os.getenv("HTTPS_PROXY") and os.getenv("NODE_USE_ENV_PROXY") == "1":
        os.environ.setdefault("NIGHTOPS_REVIEW_INHERIT_PROXY", "1")
    sys.path.insert(0, str(ROOT / "backend"))

def check_groq(server):
    """Only query the Groq model catalog. Never upload source or request inference."""
    import subprocess
    if not server.provider_health()["configured"]:
        return "not_configured"
    probe = """
    fetch("https://api.groq.com/openai/v1/models", {
      headers:{Authorization:"Bearer "+process.env.GROQ_API_KEY},
      redirect:"error", signal:AbortSignal.timeout(8000)
    }).then(async response => {
      if(!response.ok) return console.log("http_"+response.status)
      const models = await response.json()
      console.log(models.data.some(m=>m.id==="openai/gpt-oss-20b")?"verified":"model_missing")
    }).catch(()=>console.log("unreachable"))
    """
    try:
        result = subprocess.run(["node", "-e", probe], capture_output=True, timeout=12,
            env=server.worker_env({"mode":"live","phase":"analysis"}))
        value = result.stdout.strip().decode("ascii", errors="ignore")
        if value in {"verified","model_missing","http_401","http_403","http_429"}:
            return value
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "unreachable"


if __name__ == "__main__":
    configure()
    import uvicorn
    import server
    from datetime import datetime, timezone

    # Use the same restricted Node environment as the workspace agents.
    connection = {"status": check_groq(server), "checked": datetime.now(timezone.utc).isoformat()}
    print("Groq model access:", connection["status"], flush=True)

    @server.app.get("/api/workspace/connection")
    async def workspace_connection():
        return connection

    # Keep the static export mount last.
    server.app.router.routes.insert(-1, server.app.router.routes.pop())
    uvicorn.run(server.app, host="127.0.0.1", port=8472, access_log=False)
