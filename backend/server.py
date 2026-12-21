"""Single-worker, local Night Shift API. Never executes checkout scripts."""
import asyncio, difflib, hashlib, json, math, os, re, sqlite3, time, uuid
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StrictStr
from sonar_client import SonarClient
from worker_orchestrator import WorkerOrchestrator, StateConflict as WorkerStateConflict
from tirion_worker import RepairTask, WorkerDisabledError
from repair_workspace import RepairWorkspace, WorkspaceError
from patch_verifier import DockerPatchVerifier
from omega_reviewer import OmegaReviewer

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
    yield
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
    repair_jobs = [repair_public(job) for job in repair_orchestrator().list_jobs()
                   if job.get('run_id') == j['id']]
    return {
        "run_id": j["id"], "phase": j["phase"], "source": j.get("source", "compiler"),
        "findings": j.get("scan", {}).get("candidates", []),
        "proposed_fixes": j.get("tasks", []),
        "verification": j.get("verification"), "quality_gate": j.get("quality_gate"),
        "repair_verification": repair_jobs,
        "pending_repair_checks": [{'job_id': job['id'], 'state': job['state']}
                                  for job in repair_jobs
                                  if job.get('state') in ('awaiting_review', 'awaiting_reanalysis')],
        "repair_failures": [{'job_id': job['id'], 'state': job['state']}
                            for job in repair_jobs if job.get('state') == 'failed'],
        "failures": [e for e in j.get("events", []) if e.get("type") == "error"],
        "costs": {"reserved_usd": j.get("cost_reserved_usd", 0), "usage": j.get("usage", {})},
        "pending_approvals": ([{"digest": j.get("digest"), "kind": "patch"}]
                              if j["phase"] == "approval" and j.get("diff") else []),
        "events": j.get("events", []),
        "execution": "Live repository repair disabled: sandbox isolation and Tirion CLI capabilities have not been verified.",
    }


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
                           ("Verification", "verification"), ("Repair verification", "repair_verification"), ("Quality gate", "quality_gate"),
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


class RepairSubmission(BaseModel):
    run_id: StrictStr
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
        if not isinstance(item.get('verification'), list):
            raise ValueError('Invalid verification criteria')
        # This policy is based solely on the server-validated path, never issue text.
        filename = name.rsplit('/', 1)[-1]
        if (not name.startswith('backend/') or not name.endswith('.py')
                or filename.startswith('test_') or filename.endswith('_test.py')
                or filename == 'conftest.py' or 'tests' in name.split('/')):
            raise ValueError('Unsupported repair type')
        findings = [row for row in run.get('scan', {}).get('candidates', [])
                    if isinstance(row, dict) and row.get('key') == item['issue_id']]
        if len(findings) != 1:
            raise ValueError('Original Sonar issue unavailable or ambiguous')
        issue = {key: findings[0].get(key) for key in
                 ('key', 'rule', 'severity', 'type', 'status', 'message', 'component', 'file', 'line', 'text_range')}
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
app.mount("/",StaticFiles(directory=BASE.parent/"out",html=True,check_dir=False))

