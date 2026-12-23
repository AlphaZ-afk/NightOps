"""Local generic repository API. Operator grants, immutable manifests, real offline evidence."""
import json
import os
import re
import threading
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr

try:
    from .generic_repository import (AdmissionError, GenericDockerRunner, approved_grant, binding,
                                     candidate, discover, digest, canonical, need, utc, HttpReader, verify_remote_candidate)
except ImportError:
    from generic_repository import (AdmissionError, GenericDockerRunner, approved_grant, binding,
                                    candidate, discover, digest, canonical, need, utc, HttpReader, verify_remote_candidate)

router=APIRouter(prefix="/api/generic")
_LOCK=threading.RLock()


class StrictModel(BaseModel):
    model_config=ConfigDict(extra="forbid")


class DiscoverRequest(StrictModel):
    repository_url: StrictStr
    base_commit: StrictStr
    read_only_confirmed: StrictBool


class BaselineRequest(StrictModel):
    manifest_sha256: StrictStr
    approve_tests: StrictBool


class PatchRequest(StrictModel):
    manifest_sha256: StrictStr
    approve_patch: StrictBool
    target_path: StrictStr
    original_text: StrictStr
    replacement_text: StrictStr
    source_sha256: StrictStr


class BindingRequest(StrictModel):
    manifest_sha256: StrictStr
    approve_binding: StrictBool


def store():
    configured=os.getenv("NIGHTOPS_GENERIC_STORE","")
    p=Path(configured)
    if not p.is_absolute() or p.is_symlink() or p.resolve().is_relative_to(Path(__file__).resolve().parent.parent):
        raise AdmissionError("Configure a private external generic run store")
    p.mkdir(parents=True,exist_ok=True)
    return p.resolve(strict=True)


def path(uid):
    if not re.fullmatch("[a-f0-9]{32}",uid):raise HTTPException(404,"Unknown generic run")
    return store()/(uid+".json")


def read(uid):
    p=path(uid)
    if not p.is_file() or p.is_symlink():raise HTTPException(404,"Unknown generic run")
    return json.loads(p.read_text(encoding="utf-8"))


def save(row):
    target=path(row["id"])
    if target.is_symlink():raise AdmissionError("Unsafe generic run state")
    temp=target.with_name(target.name+"."+uuid.uuid4().hex+".tmp")
    with temp.open("x",encoding="utf-8") as f:
        json.dump(row,f,indent=2,ensure_ascii=True);f.flush();os.fsync(f.fileno())
    os.replace(temp,target)


def event(row,kind,status,detail):
    row["events"].append({"at_utc":utc(),"kind":kind,"status":status,"detail":detail})
    row["updated_utc"]=row["events"][-1]["at_utc"]


def validated(row,manifest_sha):
    need(row["manifest_sha256"]==manifest_sha,"Approval does not bind the discovered manifest")
    grant=approved_grant(row["repository_url"],row["base_commit"])
    actual,blobs=discover(grant)
    need(actual["manifest_sha256"]==manifest_sha,"Repository grant or snapshot changed; rediscover")
    return grant,actual,blobs


def public(row):
    # Not a model call; keep exact evidence, omit bulky internal file list.
    return {k:v for k,v in row.items() if k not in {"manifest"}}


def refused(exc):
    if isinstance(exc,AdmissionError):return HTTPException(409,str(exc))
    return HTTPException(409,"Generic operation unavailable or requires reconciliation; no automatic retry")


def claim(uid,manifest_sha,expected,stage):
    with _LOCK:
        row=read(uid)
        need(row["status"]==expected,"Run is not in the required checkpoint; no automatic replay")
        grant,actual,blobs=validated(row,manifest_sha)
        need(grant.approve_tests and grant.image_id is not None,"Operator has not approved an immutable test image and test execution")
        profiles=actual["test_profiles"]
        need(bool(profiles) and all(p["status"]=="supported" for p in profiles),"All discovered stacks must have supported deterministic test profiles")
        # Persist exclusive claim before any external process. A crash before
        # state update leaves the claim blocked; no replay by another server.
        claim_file=store()/(uid+"."+stage+".claim")
        try:
            with claim_file.open("x",encoding="utf-8") as f:
                json.dump({"run_id":uid,"stage":stage,"at_utc":utc()},f);f.flush();os.fsync(f.fileno())
        except FileExistsError:
            raise AdmissionError("Prior execution claim requires reconciliation; no replay") from None
        row.update(status=stage,mode="offline_test")
        event(row,stage,"running","Explicit approved fixed test profile; no external network or model")
        save(row)
        return row,grant,profiles,blobs


def complete(row,status,kind,detail,**values):
    with _LOCK:
        current=read(row["id"])
        need(current["status"]==row["status"],"Generic checkpoint changed concurrently")
        current.update(status=status,**values);event(current,kind,status,detail);save(current)
        return public(current)


@router.post("/discover",status_code=201)
def onboard(body:DiscoverRequest):
    try:
        need(body.read_only_confirmed,"Approve the bounded local read-only discovery")
        grant=approved_grant(body.repository_url,body.base_commit)
        value,_=discover(grant)
        row={"schema_version":1,"id":uuid.uuid4().hex,"created_utc":utc(),"events":[],**value}
        event(row,"repository_discovery",row["status"],"Exact operator-approved repository/base; immutable committed blob manifest")
        with _LOCK:save(row)
        return public(row)
    except Exception as exc:
        if isinstance(exc,HTTPException):raise
        raise refused(exc) from None


@router.get("/runs")
def listing():
    if not os.getenv("NIGHTOPS_GENERIC_STORE"):return {"runs":[]}
    try:
        rows=[]
        for p in sorted(store().glob("*.json"),key=lambda x:x.stat().st_mtime,reverse=True)[:50]:
            if re.fullmatch("[a-f0-9]{32}",p.stem):rows.append(public(read(p.stem)))
        return {"runs":rows}
    except Exception as exc:raise refused(exc) from None


@router.get("/runs/{uid}")
def get_run(uid:str):
    try:return public(read(uid))
    except HTTPException:raise
    except Exception as exc:raise refused(exc) from None


@router.post("/runs/{uid}/binding")
def check_binding(uid:str,body:BindingRequest):
    try:
        need(body.approve_binding,"Explicit approval for read-only GitHub/Sonar binding required")
        with _LOCK:
            row=read(uid)
            grant,_,_=validated(row,body.manifest_sha256)
            # Separate opt-in read-only credentials; no implicit use of unrelated
            # NightOps project credentials, no writes and no automatic new grants.
            gt=os.getenv("NIGHTOPS_GENERIC_GITHUB_READ_TOKEN")
            st=os.getenv("NIGHTOPS_GENERIC_SONAR_READ_TOKEN")
            need(bool(st),"Explicit scoped Sonar read token required")
            with HttpReader("https://api.github.com",gt) as gh,HttpReader("https://sonarcloud.io",st) as sonar:
                value=binding(grant,gh,sonar)
            row["binding"]=value
            event(row,"binding_verified","verified","Exact GitHub main and Sonar project/revision read-only binding")
            save(row);return public(row)
    except HTTPException:raise
    except Exception as exc:raise refused(exc) from None


@router.post("/runs/{uid}/baseline")
def baseline(uid:str,body:BaselineRequest):
    row=None
    try:
        need(body.approve_tests,"Explicit approval to run fixed network-disabled baseline tests required")
        row,grant,profiles,blobs=claim(uid,body.manifest_sha256,"discovered","baseline_running")
        runner=GenericDockerRunner(grant.image_id)
        results=[runner.run(p,blobs) for p in profiles]
        passed=all(r["status"]=="passed" for r in results)
        return complete(row,"baseline_passed" if passed else "held","baseline_tests","Actual fixed offline baseline test results; not a repair approval",baseline_results=results)
    except HTTPException:raise
    except Exception as exc:
        if row:
            try:return complete(row,"held","baseline_hold","Baseline refused or unavailable; no automatic retry")
            except Exception:pass
        raise refused(exc) from None


@router.post("/runs/{uid}/verify-patch")
def verify_candidate(uid:str,body:PatchRequest):
    row=None
    try:
        need(body.approve_patch,"Explicit single-file replacement and candidate test approval required")
        # Validate before claiming, so invalid input does not start any test.
        with _LOCK:
            state=read(uid);need(state["status"]=="baseline_passed","Successful baseline required")
            grant,actual,blobs=validated(state,body.manifest_sha256)
            updated,patch=candidate(actual["manifest"],blobs,body.target_path,body.original_text,body.replacement_text,body.source_sha256)
        row,grant,profiles,blobs=claim(uid,body.manifest_sha256,"baseline_passed","candidate_running")
        runner=GenericDockerRunner(grant.image_id)
        results=[runner.run(p,updated) for p in profiles]
        baseline_by={r["profile"]:r for r in row["baseline_results"]}
        passed=all(r["status"]=="passed" and r["profile"] in baseline_by
                   and baseline_by[r["profile"]]["image_id"]==r["image_id"]
                   and baseline_by[r["profile"]]["passed_count"]<=r["passed_count"]
                   and baseline_by[r["profile"]]["snapshot_sha256"]!=r["snapshot_sha256"] for r in results)
        return complete(row,"candidate_verified" if passed else "held","candidate_tests",
                        "Operator replacement tested in disposable snapshot; independent review and fresh PR gate remain pending",
                        candidate=patch,candidate_results=results,independent_review={"status":"not_executed"},
                        pr_gate={"status":"not_executed"},publication={"status":"not_executed"})
    except HTTPException:raise
    except Exception as exc:
        if row:
            try:return complete(row,"held","candidate_hold","Candidate refused or unavailable; no automatic retry")
            except Exception:pass
        raise refused(exc) from None



class PRGateRequest(StrictModel):
    manifest_sha256: StrictStr
    approve_pr_read: StrictBool
    pr_number: int
    head_sha: StrictStr


@router.post("/runs/{uid}/pr-gate")
def check_pr(uid:str,body:PRGateRequest):
    try:
        need(body.approve_pr_read,"Explicit read-only candidate PR verification approval required")
        with _LOCK:
            row=read(uid)
            need(row["status"]=="candidate_verified" and row.get("binding",{}).get("status")=="verified","Verified candidate and repository binding required")
            grant,_,_=validated(row,body.manifest_sha256)
            gt=os.getenv("NIGHTOPS_GENERIC_GITHUB_READ_TOKEN");st=os.getenv("NIGHTOPS_GENERIC_SONAR_READ_TOKEN")
            need(bool(st),"Explicit scoped Sonar read token required")
            with HttpReader("https://api.github.com",gt) as gh,HttpReader("https://sonarcloud.io",st) as sonar:
                proof=verify_remote_candidate(grant,row["candidate"],body.pr_number,body.head_sha,gh,sonar)
            need(proof.get("evidence_mode")=="live_read_only_api","Actual live PR read proof required")
            row["pr_gate"]=proof
            event(row,"pr_gate_verified","verified","Exact tested candidate bytes and compatible PR quality gate verified; no merge")
            save(row);return public(row)
    except HTTPException:raise
    except Exception as exc:raise refused(exc) from None
