"""Single-worker, local Night Shift API. Never executes checkout scripts."""
import asyncio, difflib, hashlib, json, math, os, re, sqlite3, time, uuid, threading
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Literal
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StrictStr
from sonar_client import SonarClient, SonarError
from worker_orchestrator import WorkerOrchestrator, StateConflict as WorkerStateConflict
from tirion_worker import RepairTask, WorkerDisabledError
from repair_workspace import RepairWorkspace, WorkspaceError, _git as workspace_git
from patch_verifier import DockerPatchVerifier
from omega_reviewer import OmegaReviewer
from repair_reports import render_morning_report, render_guarded_handover
from windows_execution import filesystem_path
from real_planner import plan_findings, PlanningUnavailable
from repair_demo import FreeTierDemoBudget, write_json
from tirion_proposal import TirionProposalExecutor
from omega_tirion_transport import OmegaTirionTransport, is_admitted_html, read_delegation, TARGET as TIRION_TARGET
from tirion_container_boundary import DockerTirionBoundary, BoundaryRefusal
from omega_proposal import OmegaProposalTransport
from omega_reviewer import _check_values

BASE = Path(__file__).resolve().parent
ROOT = Path(os.getenv("NIGHTOPS_ROOT", BASE.parent / "app")).resolve(strict=True)
STORE = Path(os.getenv("NIGHTOPS_RUNS", BASE / "runs")).resolve()
STORE.mkdir(parents=True, exist_ok=True)
DB = STORE / "jobs.db"
MODEL = os.getenv("OMEGA_MODEL", "")
TOKEN_BUDGET = int(os.getenv("NIGHTOPS_TOKEN_BUDGET", "120000"))
EXECUTION_BUDGET = int(os.getenv("NIGHTOPS_EXECUTION_SECONDS", "21660"))
CALL_TOKENS = int(os.getenv("NIGHTOPS_CALL_TOKENS", "4096"))
PROVIDERS = {"openai": ("OPENAI_API_KEY",), "anthropic": ("ANTHROPIC_API_KEY",), "groq": ("GROQ_API_KEY",), "google": ("GOOGLE_API_KEY", "GEMINI_API_KEY")}
PROVIDER_ENV = {key for keys in PROVIDERS.values() for key in keys}
ACTIVE = {}

def provider_health():
    vendor, separator, name = MODEL.partition(":")
    if not separator or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", name) or vendor not in PROVIDERS:
        return {"configured": False, "status": "invalid_model", "detail": "Set OMEGA_MODEL to a supported vendor:model."}
    if not any(os.getenv(key) for key in PROVIDERS[vendor]):
        return {"configured": False, "status": "missing_credential", "detail": "Set the corresponding provider credential."}
    try:
        budget = float(os.getenv("NIGHTOPS_COST_BUDGET_USD", ""))
        input_rate = float(os.getenv("NIGHTOPS_INPUT_USD_PER_MILLION", ""))
        output_rate = float(os.getenv("NIGHTOPS_OUTPUT_USD_PER_MILLION", ""))
        if not all(math.isfinite(x) and x > 0 for x in (budget, input_rate, output_rate)):
            raise ValueError()
    except ValueError:
        return {"configured": False, "status": "invalid_budget", "detail": "Set positive cost budget and input/output token rates."}
    return {"configured": True, "status": "configuration_ready", "detail": "Configuration only; provider connectivity has not been checked."}

def cost_reservation():
    return CALL_TOKENS * max(float(os.environ["NIGHTOPS_INPUT_USD_PER_MILLION"]), float(os.environ["NIGHTOPS_OUTPUT_USD_PER_MILLION"])) / 1_000_000

TERMINAL = {"complete","failed","stopped","declined","approved"}
def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def init():
    with closing(sqlite3.connect(DB)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, body TEXT NOT NULL)")
        db.commit()

def jobs():
    with closing(sqlite3.connect(DB)) as db:
        return [json.loads(row[0]) for row in db.execute("SELECT body FROM jobs ORDER BY rowid DESC")]

def get(uid):
    with closing(sqlite3.connect(DB)) as db:
        row = db.execute("SELECT body FROM jobs WHERE id=?", (uid,)).fetchone()
    if not row:
        raise HTTPException(404, "Unknown run")
    return json.loads(row[0])

class StateConflict(Exception):
    pass

def record(j, message, kind="progress", require_idle=False):
    j["events"].append({"at":now(),"cycle":j["cycle"],"type":kind,"phase":j["phase"],"message":message})
    with closing(sqlite3.connect(DB)) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT body FROM jobs WHERE id=?", (j["id"],)).fetchone()
        previous = json.loads(row[0]) if row else None
        if require_idle:
            for (body,) in db.execute("SELECT body FROM jobs"):
                existing = json.loads(body)
                if existing["phase"] not in TERMINAL | {"approval"}:
                    db.rollback()
                    raise StateConflict("Another run is active")
        if previous is not None and len(previous["events"]) != len(j["events"])-1:
            db.rollback()
            raise StateConflict("Run changed concurrently")
        db.execute("INSERT OR REPLACE INTO jobs VALUES (?,?)",(j["id"],json.dumps(j)))
        db.commit()
    # SQLite is authoritative; JSONL is a best-effort derived artifact.
    try:
        log = STORE / (j["id"]+".jsonl")
        tmp = log.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(e)+"\n" for e in j["events"]),encoding="utf8")
        tmp.replace(log)
    except OSError:
        pass

def patch(selected):
    chunks=[]
    for name in sorted({c["file"] for c in selected}):
        f=(ROOT/name).resolve(strict=True)
        if not f.is_relative_to(ROOT):
            raise ValueError("Unsafe path")
        raw=f.read_bytes()
        old=raw.decode("utf8").splitlines(keepends=True)
        new=old.copy()
        for c in selected:
            if hashlib.sha256(raw).hexdigest()!=c["sha"]:
                raise ValueError("Stale snapshot")
            n=c["line"]-1
            new[n]=new[n].replace(c["old"],c["replacement"],1)
        chunks.extend(difflib.unified_diff(old,new,"a/"+name,"b/"+name))
    return "".join(chunks)

def worker_env(j):
    allowed = {"PATH","SYSTEMROOT","WINDIR","TEMP","TMP","HOME","USERPROFILE","LOCALAPPDATA","APPDATA"}
    if j["mode"]=="live" and j["phase"] in {"analysis","triage","review"}:
        allowed.update({"OMEGA_MODEL"} | PROVIDER_ENV)
        if MODEL.startswith("groq:") and os.getenv("NIGHTOPS_REVIEW_INHERIT_PROXY") == "1":
            allowed.update({"HTTPS_PROXY", "NODE_USE_ENV_PROXY", "NO_PROXY"})
    env={k:v for k,v in os.environ.items() if k.upper() in allowed}
    env.update(OMEGA_TELEMETRY="0",DO_NOT_TRACK="1",OTEL_SDK_DISABLED="true",OMEGA_NO_UPDATE_CHECK="1",OMEGA_TRACE_EXPORT_MODE="off")
    return env

def sonar_scan():
    token = os.getenv("SONAR_TOKEN", "")
    project = os.getenv("SONAR_PROJECT_KEY", "AlphaZ-afk_NightOps")
    branch = os.getenv("SONAR_BRANCH", "main")
    with SonarClient(token) as client:
        findings = client.fetch_findings(project, branch=branch)
        gate = client.fetch_quality_gate(project, branch=branch)
    severity = {"BLOCKER": 0, "CRITICAL": 1, "MAJOR": 2, "MINOR": 3, "INFO": 4}
    findings.sort(key=lambda item: (severity.get(item.get("severity"), 5), item["key"]))
    return {"candidates": findings, "quality_gate": gate, "project": project, "branch": branch}

async def invoke(j):
    phase=j["phase"]
    if phase == "scan" and j.get("source") == "sonarqube":
        return await asyncio.to_thread(sonar_scan)
    data=dict(root=str(ROOT),phase=phase,mode=j["mode"],selected=j.get("selected",[]),source=j.get("source"))
    if phase in {"analysis", "triage"}:
        candidates = j["scan"]["candidates"]
        if j.get("source") == "sonarqube":
            # Bound model input; the remainder are retained in the deterministic task list.
            candidates = [{k: (v[:300] if isinstance(v, str) else v) for k, v in row.items()
                           if k in {"key", "file", "line", "severity", "rule", "message", "type"}}
                          for row in candidates[:10]]
        data["payload"]={"candidates":candidates, "analysis":j.get("analysis")}
    if phase=="review":
        data["payload"]={"selected":data["selected"],"analysis":j.get("analysis"),"plan":j.get("plan"),"compiler":j["verification"]}
    data["maxTokens"]=min(CALL_TOKENS, j.get("token_budget", TOKEN_BUDGET))
    p=await asyncio.create_subprocess_exec("node",str(BASE/"crew.mjs"),cwd=BASE,env=worker_env(j),
        stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
    ACTIVE[j["id"]] = p
    try:
        timeout=min(150, max(0.01, j.get("deadline", time.time()+150)-time.time()))
        out,err=await asyncio.wait_for(p.communicate(json.dumps(data).encode()),timeout)
    finally:
        if p.returncode is None:
            p.kill()
            await p.wait()
        ACTIVE.pop(j["id"], None)
    if p.returncode:
        if err.decode(errors="replace").strip().endswith("RATE_LIMIT"):
            raise RateLimitError("Provider rate limit")
        raise RuntimeError("Worker failed at "+phase+" (check model, provider credentials and Node installation)")
    result=json.loads(out.decode().strip().splitlines()[-1])
    # Provider responses may echo environment credentials; redact before persistence.
    def redact(value):
        if isinstance(value,str):
            for key in PROVIDER_ENV:
                secret=os.environ.get(key, "")
                if secret:
                    value=value.replace(secret,"[REDACTED]")
            return value
        if isinstance(value,list):
            return [redact(item) for item in value]
        if isinstance(value,dict):
            return {key:redact(item) for key,item in value.items()}
        return value
    return redact(result)

class RateLimitError(RuntimeError):
    pass

def repair_priority(issue):
    """Rank actionable code smells ahead of issues requiring human assessment."""
    name = issue.get("file")
    line = issue.get("line")
    actionable = (isinstance(name, str) and bool(name) and not name.startswith(('/', '\\'))
                  and '\\' not in name and all(part not in {'', '.', '..'} and not part.startswith('.')
                                                for part in name.split('/'))
                  and type(line) is int and line > 0)
    low_risk = actionable and issue.get("type") == "CODE_SMELL"
    return 0 if low_risk else 1 if actionable else 2


def cycle_end(j, result):
    j["results"].append(dict(at=now(),cycle=j["cycle"],outcome=result,
                             verification=j.get("verification"),review=j.get("review")))
    if time.time()<j["until"]:
        j.update(phase="waiting",due=min(j["until"],time.time()+900))
    else:
        j.update(phase="approval" if j.get("diff") else "complete")
    return result

def transition(j,out):
    phase=j["phase"]
    if phase=="scan" and j.get("source") == "sonarqube":
        j["scan"] = out
        j["quality_gate"] = out["quality_gate"]
        if not out["candidates"]:
            j["tasks"] = []
            j["phase"] = "complete"
            return "SonarQube scan completed with no unresolved issues."
        j["phase"] = "analysis"
        return f"SonarQube scan retrieved {len(out['candidates'])} unresolved issues."
    if phase=="scan":
        j["scan"]=out
        rows=out["candidates"]
        msg=f"Compiler scanned {out['files']} files. {len(rows)} candidate imports."
        if rows==j.get("last") and out["issues"]==j.get("previousIssues"):
            return cycle_end(j,msg+" No changed findings.")
        j.update(last=rows,previousIssues=out["issues"],diff="",review="",verification=None,selected=[])
        if not rows:
            return cycle_end(j,msg)
        j["phase"]="analysis"
        return msg
    if phase=="analysis":
        analysis=out["result"]
        if not isinstance(analysis,dict) or not isinstance(analysis.get("summary"),str):
            raise ValueError("Invalid scanner output")
        j["analysis"]=analysis
        j["phase"]="triage"
        return "Scanner analysis completed."
    if phase=="triage":
        plan=out.get("result")
        ids=plan.get("indices") if isinstance(plan,dict) else json.loads(out["text"])
        if isinstance(plan,dict):
            j["plan"]=plan
        rows=j["scan"]["candidates"]
        limit = min(10, len(rows)) if j.get("source") == "sonarqube" else len(rows)
        if not isinstance(ids,list) or len(ids)>10 or not all(type(i)==int and 0<=i<limit for i in ids):
            raise ValueError("Invalid selection")
        j["selected"]=[rows[i] for i in dict.fromkeys(ids)]
        if j.get("source") == "sonarqube":
            selected = {i for i in ids}
            ordered = sorted(range(len(rows)), key=lambda i: (repair_priority(rows[i]), i not in selected, i))
            j["tasks"] = [dict(issue_id=rows[i]["key"], file=rows[i].get("file"),
                line=rows[i].get("line"), severity=rows[i].get("severity"), rule=rows[i].get("rule"),
                message=rows[i].get("message"), priority=rank + 1,
                risk="low_candidate" if repair_priority(rows[i]) == 0 else "requires_assessment",
                status="execution_disabled",
                permitted_paths=[rows[i]["file"]] if repair_priority(rows[i]) < 2 else [],
                repair_instructions=rows[i].get("message") or "Review the finding and determine an appropriate repair.",
                verification=["Confirm issue " + rows[i]["key"] + " is resolved in a fresh SonarQube analysis",
                              "Run relevant project tests and verify the quality gate"])
                for rank, i in enumerate(ordered)]
            j["phase"] = "complete"
            return f"Planner prioritized {len(j['tasks'])} repair tasks; execution disabled."
        if not ids:
            return cycle_end(j,"Triage deferred all findings.")
        j["phase"]="verify"
        return "Omega triage selected "+", ".join(c["file"]+" · "+", ".join(c["symbols"]) for c in j["selected"])
    if phase=="verify":
        j["verification"]=out
        msg=f"Compiler diagnostics {out['before']} → {out['after']}. New diagnostics {out['newErrors']}."
        if not out["ok"]:
            return cycle_end(j,msg+" Patch held.")
        j["phase"]="review"
        return msg
    review=out.get("result")
    j["review"]=(review["verdict"]+" "+review["summary"]) if isinstance(review,dict) else out["text"]
    if j["review"].split()[:1]==["PASS"] and j["verification"]["ok"]:
        j["diff"]=patch(j["selected"])
        j["digest"]=hashlib.sha256(j["diff"].encode()).hexdigest()
    return cycle_end(j,"Omega review completed · "+("PASS" if j["review"].split()[:1]==["PASS"] else "HOLD"))

async def tick(j):
    phase=j["phase"]
    if phase=="waiting":
        j.update(phase="scan",cycle=j["cycle"]+1)
        record(j,"Scheduled rescan")
        return
    try:
        if j.get("in_flight"):
            return
        if time.time() >= j.get("deadline", float("inf")):
            j["phase"]="failed"
            record(j,"Execution budget exhausted.")
            return
        if phase in {"analysis","triage","review"} and j["mode"]=="live":
            # Reserve a conservative per-call allowance before dispatch, including retries.
            remaining=j.get("tokens_remaining", TOKEN_BUDGET)
            if remaining < CALL_TOKENS:
                j["phase"]="failed"
                record(j,"Token budget exhausted.")
                return
            j["tokens_remaining"]=remaining-CALL_TOKENS
            record(j,"Reserved token allowance for "+phase)
        if phase in {"analysis", "triage", "review"} and j["mode"] == "live":
            reserve = cost_reservation()
            if j.get("cost_reserved_usd", 0) + reserve > j["cost_budget_usd"]:
                j["phase"] = "failed"
                record(j, "Cost budget exhausted.", "error")
                return
            j["cost_reserved_usd"] = j.get("cost_reserved_usd", 0) + reserve
        j["in_flight"] = phase
        record(j, "Phase dispatched.", "tool_call")
        out=await invoke(j)
        current=get(j["id"])
        if current["phase"]!=phase or current["paused"] or len(current["events"])!=len(j["events"]):
            return
        j.pop("in_flight", None)
        usage = out.get("usage")
        if phase in {"analysis", "triage", "review"} and j["mode"] == "live":
            if isinstance(usage, dict) and all(type(usage.get(k)) == int and usage[k] >= 0 for k in ("inputTokens", "outputTokens")):
                j["usage"]["inputTokens"] += usage["inputTokens"]
                j["usage"]["outputTokens"] += usage["outputTokens"]
                j["usage"]["reported_calls"] += 1
            else:
                j["usage"]["unknown_calls"] += 1
        message=transition(j,out)
        j["attempt"]=0
        kind = "planning_summary" if phase == "triage" else "observation" if phase in {"scan", "verify", "review"} else "progress"
        record(j,message,kind)
        if j["phase"] in TERMINAL | {"approval"}:
            record(j, "Run finished or awaiting export approval.", "final_report")
    except StateConflict:
        return
    except (RuntimeError,ValueError,OSError,TimeoutError,IndexError,KeyError,TypeError) as exc:
        j=get(j["id"])
        if j["phase"]!=phase or j["paused"]:
            return
        j.pop("in_flight", None)
        if phase in {"analysis", "triage", "review"} and j["mode"] == "live":
            j.setdefault("usage", {"inputTokens":0,"outputTokens":0,"reported_calls":0,"unknown_calls":0})["unknown_calls"] += 1
        j["attempt"]+=1
        j["due"]=time.time()+(min(300, 5 * 2 ** (j["attempt"]-1)) if isinstance(exc, RateLimitError) else 5*j["attempt"])
        if j["attempt"]>=3:
            j["phase"]="failed"
        record(j,f"{phase} attempt {j['attempt']} failed ({type(exc).__name__}).", "error")

async def worker():
    while True:
        for j in jobs():
            if j["phase"] in TERMINAL|{"approval"} or j["paused"] or j.get("in_flight") or j["due"]>time.time():
                continue
            if j["root"]!=str(ROOT) or j["model"]!=(MODEL if j["mode"]=="live" else "scripted"):
                j["paused"]=True
                record(j,"Configuration changed. Restore original configuration before resuming.")
                continue
            await tick(j)
        await asyncio.sleep(1)

@asynccontextmanager
async def lifespan(app):
    init()
    for j in jobs():
        if j.get("in_flight") and j["phase"] not in TERMINAL:
            phase = j.pop("in_flight")
            if j["mode"] == "live" and phase in {"analysis", "triage", "review"}:
                j["phase"] = "failed"
                record(j, "Interrupted provider call has unknown outcome; not replayed.", "error")
            else:
                record(j, "Server restart · resuming read-only checkpoint " + phase)
        elif j["phase"] not in TERMINAL|{"approval"} and not j["paused"]:
            record(j,"Server restart · resuming checkpoint "+j["phase"])
    task=asyncio.create_task(worker())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)

app=FastAPI(lifespan=lifespan)
@app.middleware("http")
async def local(request:Request,call_next):
    host=request.headers.get("host","")
    if host.split(":")[0] not in {"127.0.0.1","localhost","testserver"} or (request.method=="POST" and request.headers.get("origin")!="http://"+host):
        return JSONResponse({"detail":"Local requests only"},403)
    return await call_next(request)

class Start(BaseModel):
    mode:Literal["fixture","live"]
    overnight:bool=False
    source:Literal["compiler","sonarqube"]="compiler"

@app.get("/api/provider/health")
async def health():
    return provider_health()

@app.get("/api/runs")
async def listing():
    return dict(root=ROOT.name,model=MODEL,runs=[public(j) for j in jobs()[:30]])

def morning_report(j):
    """Describe persisted evidence only; planning is not a verified repair."""
    orchestrator = repair_orchestrator()
    repair_jobs = [repair_public(job) for job in orchestrator.list_jobs() if job.get('run_id') == j['id']]
    events = getattr(orchestrator, 'events', None)
    histories = {job['id']: events(job['id']) for job in repair_jobs} if callable(events) else None
    return render_morning_report(j, repair_jobs, repair_events=histories)


def public(j):
    result = {k:v for k,v in j.items() if k not in {"root","scan","selected","last","analysis","plan","review","results"}}
    result["results"] = [{k:entry[k] for k in ("at", "cycle") if k in entry} for entry in j.get("results", [])]
    return result

@app.post("/api/runs")
async def start(body:Start):
    if body.mode=="live" and not provider_health()["configured"]:
        raise HTTPException(409,provider_health()["detail"])
    if body.source == "sonarqube" and (body.overnight or not os.getenv("SONAR_TOKEN")):
        raise HTTPException(409, "SonarQube requires SONAR_TOKEN and does not support overnight mode")
    if body.overnight and body.mode!="live":
        raise HTTPException(409,"Overnight requires a live provider")
    if any(j["phase"] not in TERMINAL|{"approval"} for j in jobs()):
        raise HTTPException(409,"Finish the current scan first")
    j=dict(id=uuid.uuid4().hex,root=str(ROOT),mode=body.mode,source=body.source,model=MODEL if body.mode=="live" else "scripted",
           phase="scan",cycle=1,until=time.time()+(21660 if body.overnight else 0),due=0,
           paused=False,events=[],results=[],attempt=0,diff="",token_budget=TOKEN_BUDGET,
           tokens_remaining=TOKEN_BUDGET,deadline=time.time()+EXECUTION_BUDGET,
           policy="read_only_patch_export",cost_budget_usd=float(os.environ["NIGHTOPS_COST_BUDGET_USD"]) if body.mode=="live" else 0,
           cost_reserved_usd=0,usage={"inputTokens":0,"outputTokens":0,"reported_calls":0,"unknown_calls":0})
    try:
        record(j,"Started · "+j["model"]+" · "+ROOT.name, require_idle=True)
    except StateConflict:
        raise HTTPException(409,"Finish the current scan first")
    return public(j)

class Action(BaseModel):
    action:Literal["pause","resume","stop","approve","decline"]
    digest:str=""

@app.post("/api/runs/{uid}")
async def control(uid:str,body:Action):
    j=get(uid)
    action=body.action
    if j["phase"] in TERMINAL:
        raise HTTPException(409,"Already finished")
    if action=="stop":
        j.update(phase="stopped",paused=False)
        j.pop("in_flight", None)
    elif j["phase"]=="approval" and action in {"approve","decline"}:
        if action=="approve":
            try:
                fresh=patch(j["selected"])==j["diff"] and j["root"]==str(ROOT)
            except (ValueError,OSError):
                fresh=False
            if not fresh or body.digest!=j["digest"]:
                raise HTTPException(409,"Stale patch. Start a new scan.")
        j["phase"]="approved" if action=="approve" else "declined"
    elif action in {"pause","resume"} and j["phase"]!="approval":
        if action=="pause" and j.get("in_flight"):
            phase=j.pop("in_flight")
            if j["mode"]=="live" and phase in {"analysis","triage","review"}:
                j["phase"]="failed"
                j["usage"]["unknown_calls"]+=1
            else:
                j["paused"]=True
        else:
            j["paused"]=action=="pause"
    else:
        raise HTTPException(409,"Invalid action")
    try:
        record(j,"Operator · "+action)
    except StateConflict:
        raise HTTPException(409,"Run changed concurrently; refresh and retry")
    if action in {"pause","stop"}:
        process=ACTIVE.get(uid)
        if process and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
    return public(j)

@app.get("/api/runs/{uid}/{artifact}")
async def artifact(uid:str,artifact:str):
    j=get(uid)
    if artifact == "sonar" and j.get("source") == "sonarqube":
        return JSONResponse({"phase": j["phase"], "quality_gate": j.get("quality_gate"), "tasks": j.get("tasks", [])})
    if artifact=="patch" and j["phase"]=="approved":
        return PlainTextResponse(j["diff"])
    if artifact=="log":
        return PlainTextResponse("".join(json.dumps(e)+"\n" for e in j["events"]))
    if artifact == "report.json":
        return JSONResponse(morning_report(j))
    if artifact=="report":
        report = morning_report(j)
        # JSON fenced blocks preserve actual structured evidence rather than inferred results.
        sections = ["# NightOps morning report", "Run: " + j["id"], "Phase: " + j["phase"], report["execution"]]
        for title, key in (("Findings", "findings"), ("Proposed fixes", "proposed_fixes"),
                           ("Verification", "verification"), ("Repair verification", "repair_verification"),
                           ("Repair lifecycle", "repair_lifecycle"), ("Quality gate", "quality_gate"),
                           ("Pending repair checks", "pending_repair_checks"), ("Repair failures", "repair_failures"),
                           ("Failures", "failures"), ("Costs", "costs"),
                           ("Pending approvals", "pending_approvals"), ("Events", "events")):
            sections.append("## " + title + "\n\n```json\n" + json.dumps(report[key], indent=2, ensure_ascii=True).replace("`", "\\u0060") + "\n```")
        return PlainTextResponse("\n\n".join(sections) + "\n")
    raise HTTPException(404)

# Repair jobs are deliberately not dispatched by the server. Enabling a real
# executor requires a separately reviewed isolation boundary and lifecycle.
def repair_orchestrator():
    def unavailable_workspace(task):
        raise WorkerDisabledError('Repair execution is disabled')
    verifier = None
    if os.getenv('NIGHTOPS_DOCKER_VERIFICATION') == '1':
        files = json.loads(os.getenv('NIGHTOPS_DOCKER_SNAPSHOT_FILES', '[]'))
        reviewer = None
        if os.getenv('NIGHTOPS_OMEGA_REVIEWER') == '1':
            reviewer = OmegaReviewer.from_environment(STORE / 'review_budget.db')
        verifier = DockerPatchVerifier(files, reviewer=reviewer)
    return WorkerOrchestrator(STORE / 'repair_jobs.db', unavailable_workspace, verifier=verifier,
                              workspace_recover=lambda directory: RepairWorkspace.recover(directory, BASE.parent))


# Demo runs have their own store; existing runtime databases are not reused or migrated.
DEMO_ACTIVE = set()
DEMO_LOCK = threading.Lock()


def demo_root():
    root = filesystem_path(STORE / 'workspace-demos')
    root.mkdir(parents=True, exist_ok=True)
    return root


def readonly_sqlite_uri(path):
    """Build a read-only URI from a resolved local file, including Windows drives."""
    resolved = Path(path).resolve(strict=True)
    if os.name == 'nt':
        value = str(resolved)
        if value.startswith('\\\\?\\UNC\\') or (value.startswith('\\\\') and not value.startswith('\\\\?\\')):
            raise ValueError('Network SQLite paths are not supported')
        if value.startswith('\\\\?\\'):
            value = value[4:]
        windows = PureWindowsPath(value)
        if not re.fullmatch(r'[A-Za-z]:', windows.drive) or not windows.is_absolute():
            raise ValueError('SQLite database requires an absolute local drive path')
        uri = windows.as_uri()
    else:
        uri = resolved.as_uri()
    return uri + '?mode=ro'


def demo_directory(uid):
    if not re.fullmatch(r'[0-9a-f]{32}', uid):
        raise HTTPException(404, 'Unknown demo')
    root = demo_root().resolve(strict=True)
    directory = root / uid
    if directory.is_symlink() or not directory.is_dir() or directory.resolve(strict=True) != directory:
        raise HTTPException(404, 'Unknown demo')
    return directory


def demo_file(directory, name):
    path = directory / name
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.resolve(strict=True) != path)):
        raise HTTPException(409, 'Demo artifact is unavailable or unsafe')
    return path


def demo_metadata(uid):
    path = demo_file(demo_directory(uid), 'workspace.json')
    if not path.is_file():
        raise HTTPException(404, 'Unknown demo')
    return json.loads(path.read_text(encoding='utf-8'))


def demo_snapshot(uid):
    meta = demo_metadata(uid)
    directory = demo_directory(uid)
    report_path = demo_file(directory, 'morning-report.json')
    report = json.loads(report_path.read_text(encoding='utf-8')) if report_path.is_file() else None
    job, events = None, []
    state_path = demo_file(directory, 'demo.json')
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding='utf-8'))
        job_id = state.get('job_id')
        db_path = demo_file(directory, 'jobs.sqlite')
        if job_id and db_path.is_file():
            # Read-only connections never initialize or migrate an existing database.
            with closing(sqlite3.connect(readonly_sqlite_uri(db_path), uri=True)) as db:
                db.row_factory = sqlite3.Row
                row = db.execute('SELECT * FROM worker_jobs WHERE id=?', (job_id,)).fetchone()
                if row:
                    job = repair_public(dict(row))
                    for event in db.execute('SELECT * FROM worker_events WHERE job_id=? ORDER BY sequence', (job_id,)):
                        item = dict(event)
                        item['details'] = json.loads(item['details'])
                        item['details'].pop('private_patch', None)
                        events.append(item)
    with DEMO_LOCK:
        active = uid in DEMO_ACTIVE
    error_path = demo_file(directory, 'workspace-error.json')
    error = json.loads(error_path.read_text(encoding='utf-8'))['detail'] if error_path.is_file() else None
    return {'id': uid, **meta, 'active': active, 'job': job, 'events': events,
            'report': report, 'error': error, 'interrupted': not active and report is None}


def execute_demo(uid, mode):
    from repair_demo import run
    directory = demo_root() / uid
    try:
        run(directory, mode, budget_database=demo_root() / 'free-tier-budget.sqlite' if mode == 'live' else None)
    except Exception:
        # Exception text can contain secrets; provide bounded operational guidance.
        (directory / 'workspace-error.json').write_text(json.dumps({'detail':
            'Demo could not finish. Check Docker Desktop, the nightops-backend-test image, Git, and free-tier Groq configuration. No automatic retry was attempted.'}), encoding='utf-8')
    finally:
        with DEMO_LOCK:
            DEMO_ACTIVE.discard(uid)


class DemoStart(BaseModel):
    mode: Literal['offline', 'live']
    class Config:
        extra = 'forbid'


@app.post('/api/repair-demos', status_code=201)
def start_demo(body: DemoStart):
    if body.mode == 'live' and (os.getenv('NIGHTOPS_DEMO_LIVE') != '1'
            or os.getenv('NIGHTOPS_FREE_TIER_ONLY') != '1'
            or os.getenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED') != '1'
            or not os.getenv('GROQ_API_KEY')):
        raise HTTPException(409, 'Live demos require NIGHTOPS_DEMO_LIVE=1, NIGHTOPS_FREE_TIER_ONLY=1, NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED=1 and GROQ_API_KEY. No provider fallback is used.')
    uid = uuid.uuid4().hex
    directory = demo_root() / uid
    directory.mkdir()
    # _run requires an initially empty demo directory, so keep API metadata outside it.
    (directory / 'workspace.json').write_text(json.dumps({'mode': body.mode, 'created_at': now()}), encoding='utf-8')
    with DEMO_LOCK:
        DEMO_ACTIVE.add(uid)
    threading.Thread(target=execute_demo, args=(uid, body.mode), daemon=True).start()
    return {'id': uid}


@app.get('/api/repair-demos')
def list_demos():
    return {'demos': [demo_snapshot(p.name) for p in sorted(demo_root().iterdir(), reverse=True)
                      if p.is_dir() and re.fullmatch(r'[0-9a-f]{32}', p.name) and (p / 'workspace.json').is_file()]}


@app.get('/api/repair-demos/{uid}')
def get_demo(uid: str):
    result = demo_snapshot(uid)
    error = demo_file(demo_directory(uid), 'workspace-error.json')
    if error.is_file():
        result['error'] = json.loads(error.read_text(encoding='utf-8'))['detail']
    return result


@app.get('/api/repair-demos/{uid}/report')
def demo_report(uid: str):
    demo_metadata(uid)
    path = demo_file(demo_directory(uid), 'morning-report.json')
    if not path.is_file():
        raise HTTPException(409, 'Morning report is not yet available')
    return FileResponse(path, media_type='application/json', filename='morning-report.json')


class RepairSubmission(BaseModel):
    run_id: StrictStr
    issue_id: StrictStr

    class Config:
        extra = 'forbid'


class InvestigationSubmission(BaseModel):
    issue_id: StrictStr

    class Config:
        extra = 'forbid'


class RepairApproval(BaseModel):
    patch_digest: StrictStr
    execution_id: StrictStr

    class Config:
        extra = 'forbid'


def repair_public(job):
    result = dict(job)
    result['task'] = json.loads(result['task'])
    if result['verification_evidence'] is not None:
        result['verification_evidence'] = json.loads(result['verification_evidence'])
    result.pop('workspace_directory', None)
    return result


def repair_call(operation):
    try:
        return operation()
    except KeyError:
        raise HTTPException(404, 'Unknown repair job') from None
    except (WorkerStateConflict, WorkspaceError, WorkerDisabledError, ValueError, OSError):
        raise HTTPException(409, 'Repair job conflict or validation failure') from None


def planned_repair(body):
    if not re.fullmatch(r'[0-9a-f]{32}', body.run_id) or not 1 <= len(body.issue_id) <= 4096:
        raise HTTPException(422, 'Invalid run or issue identifier')
    run = get(body.run_id)
    if run.get('source') != 'sonarqube' or run.get('phase') != 'complete':
        raise HTTPException(409, 'Completed SonarQube plan required')
    matches = [task for task in run.get('tasks', []) if task.get('issue_id') == body.issue_id]
    if len(matches) != 1:
        raise HTTPException(404, 'Planned task not found or ambiguous')
    item = matches[0]
    name = item.get('file')
    # A JSON array configured by the server operator, never by the request or plan.
    try:
        allowlist = json.loads(os.getenv('NIGHTOPS_REPAIR_ALLOWED_PATHS', '[]'))
        if not isinstance(allowlist, list) or any(not isinstance(p, str) for p in allowlist):
            raise ValueError('Invalid allowlist')
        if not isinstance(name, str) or name not in allowlist:
            raise ValueError('File not explicitly allowed')
        if os.getenv('NIGHTOPS_TIRION_INTEGRATION') == '1' and name != TIRION_TARGET:
            raise ValueError('Guarded integration admits only the specific HTML finding')
        if not isinstance(item.get('verification'), list):
            raise ValueError('Invalid verification criteria')
        # This policy is based solely on the server-validated path, never issue text.
        filename = name.rsplit('/', 1)[-1]
        if name != TIRION_TARGET and (not name.startswith('backend/') or not name.endswith('.py')
                or filename.startswith('test_') or filename.endswith('_test.py')
                or filename == 'conftest.py' or 'tests' in name.split('/')):
            raise ValueError('Unsupported repair type')
        findings = [row for row in run.get('scan', {}).get('candidates', [])
                    if isinstance(row, dict) and row.get('key') == item['issue_id']]
        if len(findings) != 1:
            raise ValueError('Original Sonar issue unavailable or ambiguous')
        issue = {key: findings[0].get(key) for key in
                 ('key', 'rule', 'severity', 'type', 'status', 'message', 'component', 'file', 'line', 'text_range')}
        if name == TIRION_TARGET and (os.getenv('NIGHTOPS_TIRION_INTEGRATION') != '1'
                or not is_admitted_html(issue)):
            raise ValueError('Only the explicitly approved HTML finding is supported')
        task = RepairTask(item['issue_id'], (name,), item['repair_instructions'],
                          tuple(item['verification']), ('backend_pytest',), True,
                          json.dumps(issue, ensure_ascii=True, separators=(',', ':')))
        root = BASE.parent.resolve(strict=True)
        target = root.joinpath(*name.split('/'))
        current = root
        for part in name.split('/'):
            current = current / part
            if current.is_symlink():
                raise ValueError('Symlink not allowed')
        if not target.is_file() or not target.resolve(strict=True).is_relative_to(root):
            raise ValueError('File unavailable')
        return task
    except (KeyError, TypeError, ValueError, OSError):
        raise HTTPException(422, 'Task is invalid or outside the server allowlist') from None


@app.post('/api/runs/{uid}/investigation')
def investigate_finding(uid: str, body: InvestigationSubmission):
    """Pin a local finding observation; this does not attest Sonar's analysis revision."""
    task = planned_repair(RepairSubmission(run_id=uid, issue_id=body.issue_id))
    root = BASE.parent.resolve(strict=True)
    name = task.permitted_paths[0]
    try:
        commit = workspace_git(root, 'rev-parse', '--verify', 'HEAD^{commit}').strip().decode('ascii')
        if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', commit):
            raise ValueError('Invalid commit')
        entry = workspace_git(root, 'ls-tree', '-z', commit, '--', name)
        if not (entry.startswith(b'100644 blob ') or entry.startswith(b'100755 blob ')) or not entry.endswith(b'\t' + name.encode('utf-8') + b'\0'):
            raise ValueError('Target is not a tracked regular file')
        size = int(workspace_git(root, 'cat-file', '-s', commit + ':' + name).strip())
        if not 0 <= size <= 32768:
            raise ValueError('Target exceeds size limit')
        baseline = workspace_git(root, 'cat-file', 'blob', commit + ':' + name)
        target = root.joinpath(*name.split('/'))
        if (len(baseline) != size or b'\0' in baseline or target.is_symlink()
                or not target.resolve(strict=True).is_relative_to(root)
                or target.stat().st_size != size or target.read_bytes() != baseline):
            raise ValueError('Target differs from pinned commit or is too large')
        issue = json.loads(task.sonar_issue_json)
        line = issue.get('line')
        if type(line) is not int or not 1 <= line <= len(baseline.splitlines()):
            raise ValueError('Finding location is outside pinned source')
        if workspace_git(root, 'rev-parse', '--verify', 'HEAD^{commit}').strip().decode('ascii') != commit:
            raise ValueError('Revision changed during investigation')
        sonar_revision = 'unverified'
        if name == TIRION_TARGET:
            if os.getenv('SONAR_PROJECT_KEY') != 'AlphaZ-afk_NightOps' or os.getenv('SONAR_BRANCH', 'main') != 'main':
                raise ValueError('Unexpected Sonar project or branch')
            with SonarClient(os.getenv('SONAR_TOKEN', '')) as client:
                sonar_revision = client.fetch_latest_analysis_revision('AlphaZ-afk_NightOps')
                fresh = [row for row in client.fetch_findings('AlphaZ-afk_NightOps', branch='main') if row.get('key') == task.issue_id]
                if (len(fresh) != 1 or not is_admitted_html(fresh[0]) or
                        client.fetch_latest_analysis_revision('AlphaZ-afk_NightOps') != sonar_revision):
                    raise ValueError('Finding changed during revalidation')
            workspace_git(root, 'merge-base', '--is-ancestor', sonar_revision, commit)
            if workspace_git(root, 'cat-file', 'blob', sonar_revision + ':' + name) != baseline:
                raise ValueError('Local target differs from analyzed Sonar main source')
        observation = {'issue_id': task.issue_id, 'file': name, 'line': line,
                       'base_commit': commit, 'source_sha256': hashlib.sha256(baseline).hexdigest(),
                       'sonar_revision': sonar_revision, 'status': 'local_source_validated'}
        run = get(uid)
        observations = [row for row in run.get('investigations', []) if row.get('issue_id') != task.issue_id]
        run['investigations'] = [*observations, observation]
        record(run, 'Local source and finding location validated at pinned commit; ' + ('Sonar main revision and source verified.' if sonar_revision != 'unverified' else 'Sonar analysis revision not verified.'), 'observation')
        return observation
    except StateConflict:
        raise HTTPException(409, 'Run changed concurrently; refresh and retry') from None
    except (WorkspaceError, OSError, ValueError, TypeError, KeyError, UnicodeError, SonarError):
        raise HTTPException(409, 'Cannot validate the finding against a clean tracked file at the current commit; check the repository, location and allowlist.') from None


def authorized_real_repository(root):
    repositories = json.loads(os.getenv('NIGHTOPS_REPAIR_REPOSITORIES', '[]'))
    if not isinstance(repositories, list) or any(not isinstance(p, str) for p in repositories):
        raise ValueError('Repository allowlist invalid')
    return any(Path(p).is_absolute() and not Path(p).is_symlink()
               and Path(p).resolve(strict=True) == root for p in repositories)


def real_repair_budget():
    if os.getenv('NIGHTOPS_TIRION_INTEGRATION') != '1':
        return FreeTierDemoBudget.from_environment(demo_root() / 'free-tier-budget.sqlite')
    configured = os.getenv('NIGHTOPS_SHARED_FREE_TIER_DB', '')
    path = Path(configured)
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError('Guarded integration requires the existing reviewed shared free-tier ledger')
    path = path.resolve(strict=True)
    if path.is_relative_to(BASE.parent.resolve(strict=True)):
        raise ValueError('Shared ledger must stay outside the repository')
    # Read-only recognition before constructor: never initialize a fresh/foreign DB.
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        policy = db.execute('SELECT model,in_flight,stop_reason FROM free_tier_policy WHERE id=1').fetchone()
        db.execute('SELECT day,requests,reserved_tokens FROM reviewer_budget LIMIT 1').fetchall()
    if policy is None or policy[0] != 'groq:openai/gpt-oss-20b' or policy[1] or policy[2]:
        raise ValueError('Shared free-tier ledger unavailable or requires reconciliation')
    return FreeTierDemoBudget.from_environment(path)


@app.post('/api/runs/{uid}/free-tier-plan')
def free_tier_plan(uid: str):
    if (os.getenv('NIGHTOPS_REAL_REPAIR_ENABLED') != '1' or os.getenv('NIGHTOPS_FREE_TIER_ONLY') != '1'
            or os.getenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED') != '1'
            or not os.getenv('GROQ_API_KEY')):
        raise HTTPException(409, 'Free-tier planning requires explicit real-repair opt-in, NIGHTOPS_FREE_TIER_ONLY=1, NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED=1 and GROQ_API_KEY; provider billing is not verified.')
    root = BASE.parent.resolve(strict=True)
    if STORE.resolve().is_relative_to(root):
        raise HTTPException(409, 'Configure NIGHTOPS_RUNS outside the trusted repository before planning')
    try:
        if not authorized_real_repository(root):
            raise ValueError('Repository not allowed')
    except (ValueError, OSError, TypeError):
        raise HTTPException(409, 'Configure NIGHTOPS_REPAIR_REPOSITORIES to explicitly allow the trusted repository') from None
    run = get(uid)
    if run.get('source') != 'sonarqube' or run.get('phase') != 'complete':
        raise HTTPException(409, 'Completed SonarQube findings required')
    observations = {row['issue_id'] for row in run.get('investigations', []) if row.get('status') == 'local_source_validated'}
    tasks = [item for item in run.get('tasks', []) if item.get('issue_id') in observations][:10]
    if not tasks:
        raise HTTPException(409, 'Validate at least one supported finding against local source first')
    candidates = []
    for item in tasks:
        finding = investigate_finding(uid, InvestigationSubmission(issue_id=item['issue_id']))
        candidates.append({'issue_id': finding['issue_id'], 'file': finding['file'], 'line': finding['line'],
                           'base_commit': finding['base_commit'], 'rule': item.get('rule'),
                           'severity': item.get('severity'), 'message': (item.get('message') or '')[:300]})
    if len({item['base_commit'] for item in candidates}) != 1:
        raise HTTPException(409, 'Repository revision changed; validate findings again')
    try:
        budget = real_repair_budget()
        plan = plan_findings(STORE / 'real-planning.sqlite', budget, uid, candidates)
        run = get(uid)
        run['free_tier_plan'] = plan
        record(run, 'Free-tier Omega planning completed for locally validated findings; Sonar analysis revision remains unverified.', 'planning_summary')
        return plan
    except (PlanningUnavailable, ValueError, OSError, sqlite3.Error, StateConflict):
        raise HTTPException(409, 'Planning unavailable or requires reconciliation. Check free-tier configuration, limits and existing checkpoints; no provider fallback or automatic retry was attempted.') from None


REAL_ACTIVE = set()
REAL_WORKERS = {}
REAL_LOCK = threading.Lock()


def real_root():
    root = filesystem_path(STORE / 'real-repairs')
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve(strict=True)


def real_directory(uid):
    if not re.fullmatch(r'[0-9a-f]{32}', uid):
        raise HTTPException(404, 'Unknown real repair')
    root = real_root()
    directory = root / uid
    if directory.is_symlink() or not directory.is_dir() or directory.resolve(strict=True) != directory:
        raise HTTPException(404, 'Unknown real repair')
    return directory


def real_state(uid):
    directory = real_directory(uid)
    path = demo_file(directory, 'state.json')
    if not path.is_file():
        raise HTTPException(404, 'Unknown real repair')
    return json.loads(path.read_text(encoding='utf-8'))


def real_orchestrator(directory, state, *, execute=False):
    if state.get('job_id') and not demo_file(directory, 'jobs.sqlite').is_file():
        raise ValueError('Repair checkpoint database is unavailable')
    root = BASE.parent.resolve(strict=True)
    if state['repository'] != str(root):
        raise ValueError('Repository configuration changed')
    def recover(path):
        workspace = RepairWorkspace.recover(path, root)
        if workspace.base_commit != state['base_commit']:
            raise ValueError('Repair workspace revision changed')
        return workspace
    if not execute:
        return WorkerOrchestrator(directory / 'jobs.sqlite', lambda task: None, workspace_recover=recover)
    budget = real_repair_budget()
    if state.get('target_file') == TIRION_TARGET:
        if os.getenv('NIGHTOPS_TIRION_INTEGRATION') != '1':
            raise WorkerDisabledError('Guarded Tirion integration disabled')
        persisted_plan = get(state['run_id']).get('free_tier_plan') or {}
        plan_sha256 = hashlib.sha256(json.dumps(persisted_plan, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if (state.get('plan_sha256') != plan_sha256 or state['issue_id'] not in persisted_plan.get('issue_ids', [])
                or state['base_commit'] != persisted_plan.get('base_commit')):
            raise WorkerDisabledError('Persisted Omega plan changed before Tirion delegation')
        transport = OmegaTirionTransport(directory, state['base_commit'], state['source_sha256'], budget,
                                       plan_run_id=state['run_id'], plan_sha256=plan_sha256)
    else:
        transport = OmegaProposalTransport(directory / 'proposal_calls.sqlite', budget, preserve_review=True)
    def workspace(task):
        observation = investigate_finding(state['run_id'], InvestigationSubmission(issue_id=task.issue_id))
        if (observation['base_commit'] != state['base_commit'] or
                observation['source_sha256'] != state['source_sha256']):
            raise ValueError('Repository changed since the approved plan')
        return RepairWorkspace(root, state['base_commit'], list(task.permitted_paths), parent=directory)
    verifier = DockerPatchVerifier(state['snapshot_files'], reviewer=budget)
    return WorkerOrchestrator(directory / 'jobs.sqlite', workspace, TirionProposalExecutor(transport),
                              workspace_recover=recover, verifier=verifier)


def run_real_repair(uid):
    try:
        state = real_state(uid)
        worker = real_orchestrator(real_directory(uid), state, execute=True)
        with REAL_LOCK:
            REAL_WORKERS[uid] = worker
        worker.dispatch(state['job_id'])
    except Exception:
        # The persisted worker events contain sanitized diagnostics; never persist exception text.
        try:
            write_json(real_directory(uid) / 'error.json', {'message': 'Repair execution stopped or could not start. Check Docker, free-tier credentials, configuration and the persisted checkpoint. No automatic retry was attempted.'})
        except (OSError, HTTPException):
            pass
    finally:
        with REAL_LOCK:
            REAL_ACTIVE.discard(uid)
            REAL_WORKERS.pop(uid, None)


class RealRepairStart(BaseModel):
    run_id: StrictStr
    issue_id: StrictStr
    class Config:
        extra = 'forbid'


@app.post('/api/real-repairs', status_code=201)
def start_real_repair(body: RealRepairStart):
    if (os.getenv('NIGHTOPS_REAL_REPAIR_ENABLED') != '1' or os.getenv('NIGHTOPS_DOCKER_VERIFICATION') != '1'
            or os.getenv('NIGHTOPS_FREE_TIER_ONLY') != '1' or os.getenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED') != '1'
            or not os.getenv('GROQ_API_KEY')):
        raise HTTPException(409, 'Real repair requires explicit real-repair and Docker opt-in, free-tier confirmation and a Groq credential.')
    task = planned_repair(RepairSubmission(run_id=body.run_id, issue_id=body.issue_id))
    run = get(body.run_id)
    plan = run.get('free_tier_plan') or {}
    if body.issue_id not in plan.get('issue_ids', []):
        raise HTTPException(409, 'A completed free-tier Omega plan selecting this finding is required')
    observation = investigate_finding(body.run_id, InvestigationSubmission(issue_id=body.issue_id))
    if observation['base_commit'] != plan.get('base_commit'):
        raise HTTPException(409, 'Repository revision changed after planning; start a new investigation')
    root = BASE.parent.resolve(strict=True)
    try:
        files = json.loads(os.getenv('NIGHTOPS_DOCKER_SNAPSHOT_FILES', '[]'))
        if (not authorized_real_repository(root) or not isinstance(files, list)
                or any(not isinstance(p, str) for p in files) or task.permitted_paths[0] not in files
                or not any(p.startswith('backend/test_') and p.endswith('.py') for p in files)
                or STORE.resolve().is_relative_to(root)):
            raise ValueError('Real repair configuration invalid')
        _check_values(json.loads(task.sonar_issue_json))
        # Validate limits and provider configuration before accepting the request.
        budget = real_repair_budget()
        if task.permitted_paths[0] == TIRION_TARGET:
            if os.getenv('NIGHTOPS_TIRION_LIVE_APPROVED') != '1' or 'backend/test_shift_html_contract.py' not in files:
                raise ValueError('Guarded HTML worker and static regression test required')
            DockerTirionBoundary(os.getenv('NIGHTOPS_TIRION_IMAGE_ID',''), budget, os.environ['GROQ_API_KEY']).preflight()
    except (ValueError, OSError, sqlite3.Error, TypeError, BoundaryRefusal):
        raise HTTPException(409, 'Configure an explicit repository allowlist, tracked Docker snapshot including target and tests, private run store outside the checkout, and valid free-tier limits.') from None
    # Claim the run/finding/revision before creating or dispatching a job. An
    # interrupted claim is never silently retried or turned into a second job.
    uid = uuid.uuid4().hex
    with closing(sqlite3.connect(STORE / 'real-repair-index.sqlite', timeout=30, isolation_level=None)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS claims (run_id TEXT NOT NULL, issue_id TEXT NOT NULL, base_commit TEXT NOT NULL, id TEXT NOT NULL UNIQUE, PRIMARY KEY(run_id, issue_id, base_commit))')
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT id FROM claims WHERE run_id=? AND issue_id=? AND base_commit=?',
                         (body.run_id, body.issue_id, observation['base_commit'])).fetchone()
        if row:
            db.commit()
            try:
                existing = demo_file(real_directory(row[0]), 'state.json')
                if existing.is_file():
                    return {'id': row[0]}
            except HTTPException:
                pass
            raise HTTPException(409, 'Previous repair claim requires reconciliation; no duplicate dispatch was attempted')
        db.execute('INSERT INTO claims VALUES (?, ?, ?, ?)', (body.run_id, body.issue_id, observation['base_commit'], uid))
        db.commit()
    directory = real_root() / uid
    directory.mkdir()
    state = {'run_id': body.run_id, 'issue_id': body.issue_id, 'repository': str(root),
             'base_commit': observation['base_commit'], 'source_sha256': observation['source_sha256'],
             'target_file': task.permitted_paths[0], 'sonar_revision': observation.get('sonar_revision'),
             'plan_sha256': hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
             'snapshot_files': files, 'created_at': now()}
    worker = real_orchestrator(directory, state)
    state['job_id'] = worker.submit(task, run_id=body.run_id)
    write_json(directory / 'state.json', state)
    with REAL_LOCK:
        REAL_ACTIVE.add(uid)
    threading.Thread(target=run_real_repair, args=(uid,), daemon=True).start()
    return {'id': uid}


def real_snapshot(uid):
    directory = real_directory(uid)
    state = real_state(uid)
    worker = real_orchestrator(directory, state)
    job = worker.get(state['job_id'])
    events = worker.events(job['id'])
    patch = None
    if job.get('patch_digest') and job.get('workspace_directory') and not job.get('active'):
        workspace = RepairWorkspace.recover(job['workspace_directory'], Path(state['repository']))
        if workspace.base_commit != state['base_commit']:
            raise HTTPException(409, 'Repair checkpoint revision changed')
        data = workspace.generate_patch()
        workspace.validate_patch(data)
        if hashlib.sha256(data).hexdigest() != job['patch_digest']:
            raise HTTPException(409, 'Repair checkpoint patch changed')
        patch = data.decode('utf-8')
    with REAL_LOCK:
        active = uid in REAL_ACTIVE
    error = demo_file(directory, 'error.json')
    delegation = read_delegation(directory, job.get('execution_id')) if state.get('target_file') == TIRION_TARGET else None
    if state.get('target_file') == TIRION_TARGET and job.get('patch_digest') and (not delegation or delegation.get('status') != 'completed'
            or (delegation.get('receipt') or {}).get('patch_sha256') != job['patch_digest']
            or (delegation.get('receipt') or {}).get('admission', {}).get('plan_sha256') != state.get('plan_sha256')):
        raise HTTPException(409, 'Delegation receipt does not match verified repair patch')
    return {'id': uid, 'run_id': state['run_id'], 'issue_id': state['issue_id'],
            'base_commit': state['base_commit'], 'created_at': state['created_at'],
            'sonar_analysis_revision': state.get('sonar_revision', 'unverified'), 'tirion_delegation': delegation,
            'job': repair_public(job), 'events': events, 'patch': patch, 'active': active,
            'error': json.loads(error.read_text(encoding='utf-8'))['message'] if error.is_file() else None}


@app.get('/api/real-repairs')
def list_real_repairs():
    return {'repairs': [real_snapshot(p.name) for p in real_root().iterdir()
                        if p.is_dir() and re.fullmatch(r'[0-9a-f]{32}', p.name) and (p / 'state.json').is_file()]}


@app.get('/api/real-repairs/{uid}')
def get_real_repair(uid: str):
    return real_snapshot(uid)


@app.post('/api/real-repairs/{uid}/approve')
def approve_real_repair(uid: str, body: RepairApproval):
    directory = real_directory(uid)
    state = real_state(uid)
    worker = real_orchestrator(directory, state)
    repair_call(lambda: worker.approve(state['job_id'], body.patch_digest, body.execution_id))
    return real_snapshot(uid)


@app.post('/api/real-repairs/{uid}/reject')
def reject_real_repair(uid: str):
    directory = real_directory(uid)
    state = real_state(uid)
    worker = real_orchestrator(directory, state)
    repair_call(lambda: worker.reject(state['job_id']))
    return real_snapshot(uid)


@app.post('/api/real-repairs/{uid}/cancel')
def cancel_real_repair(uid: str):
    state = real_state(uid)
    with REAL_LOCK:
        worker = REAL_WORKERS.get(uid)
    if worker is None:
        raise HTTPException(409, 'No active repair process to cancel; reconcile checkpoint first')
    repair_call(lambda: worker.cancel(state['job_id']))
    return real_snapshot(uid)


@app.get('/api/real-repairs/{uid}/patch')
def deliver_real_patch(uid: str):
    directory = real_directory(uid)
    state = real_state(uid)
    worker = real_orchestrator(directory, state)
    data = repair_call(lambda: worker.delivery(state['job_id']))
    return PlainTextResponse(data.decode('utf-8'), media_type='text/x-diff')


@app.get('/api/real-repairs/{uid}/report')
def real_repair_report(uid: str):
    snapshot = real_snapshot(uid)
    run = get(snapshot['run_id'])
    report = render_morning_report(run, [snapshot['job']], repair_events={snapshot['job']['id']: snapshot['events']})
    if snapshot.get('tirion_delegation') is not None or real_state(uid).get('target_file') == TIRION_TARGET:
        report['execution'] = 'Guarded Omega-to-Tirion delegation; only persisted receipts are reported.'
        report['tirion_delegation'] = snapshot.get('tirion_delegation')
        report['handover'] = render_guarded_handover(run, snapshot, snapshot.get('tirion_delegation'), sonar_revision=snapshot['sonar_analysis_revision'])
    else:
        report['execution'] = 'Real repair checkpoint with free-tier Omega proposals; Tirion CLI remains disabled. Sonar analysis revision is unverified.'
    report['costs']['planning_usage'] = (run.get('free_tier_plan') or {}).get('usage')
    if snapshot['job'].get('state') == 'awaiting_approval':
        report['pending_approvals'].append({'kind': 'human_repair_approval', 'job_id': snapshot['job']['id'],
                                            'digest': snapshot['job'].get('patch_digest')})
    return JSONResponse({'report': report, 'patch': snapshot['patch'], 'sonar_analysis_revision': snapshot.get('sonar_analysis_revision', 'unverified')},
                        headers={'Content-Disposition': 'attachment; filename="morning-report.json"'})


@app.post('/api/repair-jobs', status_code=201)
def create_repair_job(body: RepairSubmission):
    task = planned_repair(body)
    orchestrator = repair_orchestrator()
    return repair_public(orchestrator.get(orchestrator.submit(task, run_id=body.run_id)))


@app.get('/api/repair-jobs')
def list_repair_jobs():
    return {'jobs': [repair_public(job) for job in repair_orchestrator().list_jobs()]}


@app.get('/api/repair-jobs/{job_id}')
def get_repair_job(job_id: str):
    return repair_public(repair_call(lambda: repair_orchestrator().get(job_id)))


@app.get('/api/repair-jobs/{job_id}/events')
def repair_events(job_id: str):
    return {'events': repair_call(lambda: repair_orchestrator().events(job_id))}


@app.post('/api/repair-jobs/{job_id}/cancel')
def cancel_repair_job(job_id: str):
    orchestrator = repair_orchestrator()
    repair_call(lambda: orchestrator.cancel(job_id))
    return repair_public(orchestrator.get(job_id))


@app.post('/api/repair-jobs/{job_id}/retry')
def retry_repair_job(job_id: str):
    orchestrator = repair_orchestrator()
    repair_call(lambda: orchestrator.retry(job_id))
    return repair_public(orchestrator.get(job_id))


@app.post('/api/repair-jobs/{job_id}/approve')
def approve_repair_job(job_id: str, body: RepairApproval):
    orchestrator = repair_orchestrator()
    repair_call(lambda: orchestrator.approve(job_id, body.patch_digest, body.execution_id))
    return repair_public(orchestrator.get(job_id))


@app.post('/api/repair-jobs/{job_id}/reject')
def reject_repair_job(job_id: str):
    orchestrator = repair_orchestrator()
    repair_call(lambda: orchestrator.reject(job_id))
    return repair_public(orchestrator.get(job_id))


@app.get('/api/repair-jobs/{job_id}/patch')
def repair_patch(job_id: str):
    patch_bytes = repair_call(lambda: repair_orchestrator().delivery(job_id))
    return PlainTextResponse(patch_bytes.decode('utf-8'), media_type='text/x-diff')


@app.get("/shift")
async def shift():
    return FileResponse(BASE/"shift.html")
from generic_repository_api import router as generic_repository_router
app.include_router(generic_repository_router)
app.mount("/",StaticFiles(directory=BASE.parent/"out",html=True,check_dir=False))
