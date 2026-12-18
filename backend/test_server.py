import asyncio, os, subprocess, sys, time
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
import server as s

@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.setattr(s,"STORE",tmp_path)
    monkeypatch.setattr(s,"DB",tmp_path/"jobs.db")
    monkeypatch.setattr(s,"ROOT",tmp_path)
    monkeypatch.setattr(s,"MODEL","")
    s.init()

def start():
    return asyncio.run(s.start(s.Start(mode="fixture")))

def test_permissions_and_stale_diff(tmp_path):
    f=tmp_path/"index.ts"
    f.write_bytes(b"import {A,B} from './m'\n")
    c=dict(file=f.name,line=1,old="{A,B}",replacement="{B}",sha=s.hashlib.sha256(f.read_bytes()).hexdigest(),symbols=["A"])
    j=s.get(start()["id"])
    for out in [dict(files=1,candidates=[c],issues=1),dict(result=dict(summary="analysis")),dict(result=dict(indices=[0],summary="plan")),dict(before=1,after=0,newErrors=0,ok=True),dict(result=dict(verdict="PASS",summary="local test"))]:
        s.record(j,s.transition(j,out))
    assert j["phase"]=="approval"
    def approve(d): return asyncio.run(s.control(j["id"],s.Action(action="approve",digest=d)))
    with pytest.raises(s.HTTPException): approve("wrong")
    f.write_text("different")
    with pytest.raises(s.HTTPException): approve(j["digest"])
    f.write_bytes(b"import {A,B} from './m'\n")
    assert approve(j["digest"])["phase"]=="approved"
    assert "{A,B}" in f.read_text()

def test_crash_after_checkpoint(tmp_path):
    env=dict(os.environ,NIGHTOPS_RUNS=str(tmp_path),NIGHTOPS_ROOT=str(tmp_path))
    code="""import os,asyncio,server as s
s.init()
j=s.get(asyncio.run(s.start(s.Start(mode='fixture')))['id'])
j['phase']='verify'
s.record(j,'test checkpoint')
os._exit(17)
"""
    assert subprocess.run([sys.executable,"-c",code],env=env,cwd=s.BASE,check=False).returncode==17
    assert s.jobs()[0]["phase"]=="verify"
    assert s.jobs()[0]["events"][-1]["message"]=="test checkpoint"

def test_overnight_and_hold():
    j=start()
    j.update(until=time.time()+21660,phase="verify")
    s.transition(j,dict(ok=False,before=1,after=2,newErrors=1))
    assert j["phase"]=="waiting" and not j["diff"]
    assert j["due"]>time.time()+890

def test_local_origin_and_mode():
    with TestClient(s.app) as c:
        assert c.post("/api/runs",json={"mode":"fixture"}).status_code==403
        for body in [dict(mode="fixture",overnight=True),dict(mode="live")]:
            assert c.post("/api/runs",headers={"origin":"http://testserver"},json=body).status_code==409

def test_minimal_env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY","test")
    env=s.worker_env(dict(mode="fixture",phase="triage"))
    assert "OPENAI_API_KEY" not in env and env["OMEGA_TELEMETRY"]=="0"

def test_pause_resume_stop():
    uid=start()["id"]
    def op(a): return asyncio.run(s.control(uid,s.Action(action=a)))
    assert op("pause")["paused"]
    assert not op("resume")["paused"]
    assert op("stop")["phase"]=="stopped"
    with pytest.raises(s.HTTPException):op("resume")

def test_fixture_agents_and_checkpoint(tmp_path):
    (tmp_path/"index.ts").write_text("import {a, b} from './module'\nconsole.log(b)\n")
    (tmp_path/"module.ts").write_text("export const a=1, b=2\n")
    j=s.get(start()["id"])
    for _ in range(5):
        asyncio.run(s.tick(j))
        j=s.get(j["id"])
    assert j["phase"]=="approval"
    assert j["analysis"]["summary"]=="Fixture analysis only"
    assert j["plan"]["indices"]==[0]
    assert "Fixture review" in j["review"]
    assert all(event["at"] for event in j["events"])
    assert "{a, b}" in (tmp_path/"index.ts").read_text()

def test_rate_limit_backoff_and_budget(monkeypatch):
    j=s.get(start()["id"])
    j.update(mode="live",phase="analysis",tokens_remaining=s.CALL_TOKENS*4)
    s.record(j,"live test")
    async def limited(_):
        raise s.RateLimitError("rate limited")
    monkeypatch.setattr(s,"invoke",limited)
    for attempt in (1,2,3):
        j=s.get(j["id"])
        before=time.time()
        asyncio.run(s.tick(j))
        j=s.get(j["id"])
        assert j["attempt"]==attempt
        assert j["due"]>=before+5*2**(attempt-1)
    assert j["phase"]=="failed"
    assert j["tokens_remaining"]==s.CALL_TOKENS

def test_exhausted_budgets(monkeypatch):
    j=s.get(start()["id"])
    j.update(mode="live",phase="analysis",tokens_remaining=0)
    s.record(j,"budget test")
    asyncio.run(s.tick(j))
    assert s.get(j["id"])["phase"]=="failed"
    j=s.get(j["id"])
    j.update(phase="scan",deadline=time.time()-1)
    s.record(j,"deadline test")
    asyncio.run(s.tick(j))
    assert s.get(j["id"])["events"][-1]["message"]=="Execution budget exhausted."

def test_fixture_environment_never_receives_provider_keys(monkeypatch):
    for key in s.PROVIDER_ENV:
        monkeypatch.setenv(key,"secret")
    assert not (s.PROVIDER_ENV & s.worker_env(dict(mode="fixture",phase="analysis")).keys())
    assert s.PROVIDER_ENV <= s.worker_env(dict(mode="live",phase="analysis")).keys()


