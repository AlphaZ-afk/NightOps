import asyncio, os, subprocess, sys, time
from contextlib import nullcontext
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
    monkeypatch.setenv("NIGHTOPS_COST_BUDGET_USD", "10")
    monkeypatch.setenv("NIGHTOPS_INPUT_USD_PER_MILLION", "1")
    monkeypatch.setenv("NIGHTOPS_OUTPUT_USD_PER_MILLION", "2")
    s.init()

def start():
    return asyncio.run(s.start(s.Start(mode="fixture")))

@pytest.mark.parametrize("early_exit", [False, True])
def test_lifespan_cancels_and_awaits_worker(monkeypatch, early_exit):
    async def exercise():
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def worker():
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                stopped.set()

        monkeypatch.setattr(s, "worker", worker)
        with pytest.raises(RuntimeError, match="early exit") if early_exit else nullcontext():
            async with s.lifespan(s.app):
                await started.wait()
                if early_exit:
                    raise RuntimeError("early exit")
        assert stopped.is_set()

    asyncio.run(exercise())


def test_repair_job_endpoints_offline(tmp_path, monkeypatch):
    from worker_orchestrator import WorkerOrchestrator

    class WorkspaceDouble:
        def __init__(self, task):
            self.directory = tmp_path / 'fake-workspace'
            self.base_commit = 'a' * 40
            self.patch = b'fake patch'
        def create_workspace(self):
            return self.directory
        def generate_patch(self):
            return self.patch
        def validate_patch(self, patch):
            assert patch == self.patch

    class ExecutorDouble:
        def execute(self, task, workspace, execution_id):
            self.workspace = workspace
        def cancel(self, execution_id):
            self.cancelled = execution_id

    from test_worker_orchestrator import FakeVerifier
    executor = ExecutorDouble()
    orchestrator = WorkerOrchestrator(tmp_path / 'repair.db', WorkspaceDouble, executor,
                                      workspace_recover=lambda directory: executor.workspace,
                                      verifier=FakeVerifier())
    monkeypatch.setattr(s, 'repair_orchestrator', lambda: orchestrator)
    backend = tmp_path / 'backend'
    backend.mkdir()
    monkeypatch.setattr(s, 'BASE', backend)
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'a.py').write_text('value = 1')
    monkeypatch.setenv('NIGHTOPS_REPAIR_ALLOWED_PATHS', '["src/a.py"]')
    run_id = 'a' * 32
    task = {'issue_id': 'issue-1', 'file': 'src/a.py', 'repair_instructions': 'Fix', 'verification': ['Run tests']}
    original_get = s.get
    monkeypatch.setattr(s, 'get', lambda uid: {'source': 'sonarqube', 'phase': 'complete', 'tasks': [task],
                        'scan': {'candidates': [{'key': 'issue-1', 'file': 'src/a.py'}]}}
                        if uid == run_id else original_get(uid))
    # Endpoint lifecycle is exercised with a legacy, non-Sonar verifier double.
    def legacy_plan(body):
        if os.getenv('NIGHTOPS_REPAIR_ALLOWED_PATHS') == '[]':
            raise s.HTTPException(422)
        return s.RepairTask('issue-1', ('src/a.py',), 'Fix', ('Run tests',))
    monkeypatch.setattr(s, 'planned_repair', legacy_plan)
    headers = {'origin': 'http://testserver'}
    with TestClient(s.app) as client:
        create = lambda: client.post('/api/repair-jobs', headers=headers,
                                     json={'run_id': run_id, 'issue_id': 'issue-1'})
        assert client.post('/api/repair-jobs', headers=headers, json={'run_id': run_id, 'issue_id': 'issue-1',
                                                                      'permitted_paths': ['other']}).status_code == 422
        job = create().json()['id']
        assert client.get('/api/repair-jobs').json()['jobs'][0]['id'] == job
        assert client.get('/api/repair-jobs/' + job).json()['state'] == 'queued'
        assert client.get('/api/repair-jobs/' + job + '/events').json()['events'][0]['event'] == 'submitted'
        assert client.post('/api/repair-jobs/' + job + '/cancel', headers=headers).json()['state'] == 'cancelled'
        assert client.post('/api/repair-jobs/' + job + '/retry', headers=headers).status_code == 409
        job = create().json()['id']
        orchestrator.dispatch(job)
        verified = orchestrator.get(job)
        approval = {'patch_digest': verified['patch_digest'], 'execution_id': verified['execution_id']}
        assert client.post('/api/repair-jobs/' + job + '/approve', headers=headers,
                           json={**approval, 'execution_id': 'stale'}).status_code == 409
        assert client.post('/api/repair-jobs/' + job + '/approve', headers=headers, json=approval).json()['state'] == 'completed'
        assert client.get('/api/repair-jobs/' + job + '/patch').content == b'fake patch'
        executor.workspace.patch = b'tampered'
        assert client.get('/api/repair-jobs/' + job + '/patch').status_code == 409
        rejected = create().json()['id']
        orchestrator.dispatch(rejected)
        assert client.post('/api/repair-jobs/' + rejected + '/reject', headers=headers).json()['state'] == 'failed'
        assert client.post('/api/repair-jobs/' + rejected + '/retry', headers=headers).json()['state'] == 'queued'
        assert client.get('/api/repair-jobs/missing/events').status_code == 404
        monkeypatch.setenv('NIGHTOPS_REPAIR_ALLOWED_PATHS', '[]')
        assert create().status_code == 422


def test_workspace_demo_dispatch_and_restoration(monkeypatch):
    import json
    calls = []
    class DeferredThread:
        def __init__(self, *, target, args, daemon):
            calls.append((target, args))
        def start(self):
            pass
    monkeypatch.setattr(s.threading, 'Thread', DeferredThread)
    with TestClient(s.app) as client:
        headers = {'origin': 'http://testserver'}
        response = client.post('/api/repair-demos', headers=headers, json={'mode': 'offline'})
        assert response.status_code == 201
        uid = response.json()['id']
        assert len(calls) == 1
        snapshot = client.get('/api/repair-demos/' + uid).json()
        assert snapshot['active'] and not snapshot['interrupted'] and snapshot['events'] == []
        assert client.get('/api/repair-demos').json()['demos'][0]['id'] == uid
        assert client.get('/api/repair-demos/' + uid + '/report').status_code == 409
        with s.DEMO_LOCK:
            s.DEMO_ACTIVE.remove(uid)
        assert client.get('/api/repair-demos/' + uid).json()['interrupted']
        assert len(calls) == 1
        assert client.get('/api/repair-demos/not-an-id').status_code == 404
        assert client.post('/api/repair-demos', headers=headers, json={'mode': 'offline', 'path': '../x'}).status_code == 422


def test_persisted_demo_database_listing_detail_and_report(tmp_path, monkeypatch):
    import json
    import sqlite3
    from worker_orchestrator import WorkerOrchestrator
    root = tmp_path / 'store # percent%'
    root.mkdir()
    monkeypatch.setattr(s, 'STORE', root)
    uid = 'b' * 32
    directory = s.demo_root() / uid
    directory.mkdir()
    (directory / 'workspace.json').write_text(json.dumps({'mode': 'offline', 'created_at': '2025-01-01'}), encoding='utf-8')
    worker = WorkerOrchestrator(directory / 'jobs.sqlite', lambda task: None)
    job_id = worker.submit(s.RepairTask('issue', ('backend/core.py',), 'Repair', ('Run tests',)))
    (directory / 'demo.json').write_text(json.dumps({'job_id': job_id}), encoding='utf-8')
    report = {'job': {'id': job_id}, 'note': 'persisted evidence'}
    (directory / 'morning-report.json').write_text(json.dumps(report), encoding='utf-8')
    uri = s.readonly_sqlite_uri(directory / 'jobs.sqlite')
    assert '%23' in uri and '%25' in uri and uri.endswith('?mode=ro')
    if os.name == 'nt':
        assert not uri.startswith('file://%3F')
        assert s.readonly_sqlite_uri(s.filesystem_path(directory / 'jobs.sqlite')) == uri
    with sqlite3.connect(uri, uri=True) as db:
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            db.execute('DELETE FROM worker_jobs')
    with TestClient(s.app) as client:
        detail = client.get('/api/repair-demos/' + uid)
        assert detail.status_code == 200
        assert detail.json()['job']['id'] == job_id
        assert detail.json()['events'][0]['event'] == 'submitted'
        listing = client.get('/api/repair-demos')
        assert listing.status_code == 200 and listing.json()['demos'][0]['job']['id'] == job_id
        downloaded = client.get('/api/repair-demos/' + uid + '/report')
        assert downloaded.status_code == 200 and downloaded.json() == report
    assert worker.get(job_id)['state'] == 'queued'


def test_readonly_sqlite_uri_never_creates_missing_database(tmp_path):
    missing = tmp_path / 'missing.sqlite'
    with pytest.raises(FileNotFoundError):
        s.readonly_sqlite_uri(missing)
    assert not missing.exists()


def test_workspace_demo_live_fails_closed(monkeypatch):
    monkeypatch.delenv('NIGHTOPS_DEMO_LIVE', raising=False)
    with TestClient(s.app) as client:
        response = client.post('/api/repair-demos', headers={'origin': 'http://testserver'}, json={'mode': 'live'})
        assert response.status_code == 409
        assert 'FREE_TIER' in response.json()['detail']


def test_finding_investigation_pins_local_source_without_claiming_sonar_revision(tmp_path, monkeypatch):
    import json
    backend = tmp_path / 'backend'
    backend.mkdir()
    (backend / 'core.py').write_bytes(b'value = 1\n')
    monkeypatch.setattr(s, 'BASE', backend)
    uid = start()['id']
    paused = s.get(uid)
    paused['paused'] = True
    s.record(paused, 'Paused for investigation test')
    issue = {'key': 'issue', 'file': 'backend/core.py', 'line': 1}
    task = s.RepairTask('issue', ('backend/core.py',), 'Repair', ('Run tests',), sonar_issue_json=json.dumps(issue))
    monkeypatch.setattr(s, 'planned_repair', lambda body: task)
    commit = 'a' * 40
    def git(root, *args):
        if args[0] == 'rev-parse':
            return commit.encode()
        if args[0] == 'ls-tree':
            return b'100644 blob ' + b'b' * 40 + b'\tbackend/core.py\0'
        if args[:2] == ('cat-file', '-s'):
            return b'10'
        if args[0] == 'cat-file':
            return b'value = 1\n'
        pytest.fail('unexpected git operation')
    monkeypatch.setattr(s, 'workspace_git', git)
    with TestClient(s.app) as client:
        response = client.post('/api/runs/' + uid + '/investigation', headers={'origin':'http://testserver'}, json={'issue_id':'issue'})
        assert response.status_code == 200
        assert response.json()['base_commit'] == commit
        assert response.json()['sonar_revision'] == 'unverified'
        assert s.get(uid)['investigations'][0]['issue_id'] == 'issue'
        (backend / 'core.py').write_bytes(b'value = 2\n')
        assert client.post('/api/runs/' + uid + '/investigation', headers={'origin':'http://testserver'}, json={'issue_id':'issue'}).status_code == 409
        assert len(s.get(uid)['investigations']) == 1


def test_finding_investigation_rejects_revision_change(tmp_path, monkeypatch):
    import json
    backend = tmp_path / 'backend'
    backend.mkdir()
    (backend / 'core.py').write_bytes(b'value = 1\n')
    monkeypatch.setattr(s, 'BASE', backend)
    uid = start()['id']
    task = s.RepairTask('issue', ('backend/core.py',), 'Repair', ('Run tests',),
                        sonar_issue_json=json.dumps({'key':'issue', 'file':'backend/core.py', 'line':1}))
    monkeypatch.setattr(s, 'planned_repair', lambda body: task)
    revisions = iter([b'a' * 40, b'b' * 40])
    def git(root, *args):
        if args[0] == 'rev-parse': return next(revisions)
        if args[0] == 'ls-tree': return b'100644 blob ' + b'c' * 40 + b'\tbackend/core.py\0'
        if args[:2] == ('cat-file', '-s'): return b'10'
        return b'value = 1\n'
    monkeypatch.setattr(s, 'workspace_git', git)
    with pytest.raises(s.HTTPException) as error:
        s.investigate_finding(uid, s.InvestigationSubmission(issue_id='issue'))
    assert error.value.status_code == 409
    assert not s.get(uid).get('investigations')


def test_real_repair_and_planning_fail_closed_without_opt_in(monkeypatch):
    monkeypatch.delenv('NIGHTOPS_FREE_TIER_ONLY', raising=False)
    monkeypatch.delenv('NIGHTOPS_REAL_REPAIR_ENABLED', raising=False)
    monkeypatch.setattr(s, 'get', lambda uid: pytest.fail('configuration must be checked first'))
    monkeypatch.setattr(s, 'planned_repair', lambda body: pytest.fail('configuration must be checked first'))
    with pytest.raises(s.HTTPException) as planning:
        s.free_tier_plan('a' * 32)
    assert planning.value.status_code == 409
    with pytest.raises(s.HTTPException) as repair:
        s.start_real_repair(s.RealRepairStart(run_id='a' * 32, issue_id='issue'))
    assert repair.value.status_code == 409


def test_real_repair_creation_and_refresh_do_not_redispatch(tmp_path, monkeypatch):
    import json
    repo = tmp_path / 'repo'
    backend = repo / 'backend'
    backend.mkdir(parents=True)
    store = tmp_path / 'private-store'
    store.mkdir()
    monkeypatch.setattr(s, 'BASE', backend)
    monkeypatch.setattr(s, 'STORE', store)
    commit = 'a' * 40
    issue = {'key':'issue', 'file':'backend/core.py', 'line':1}
    task = s.RepairTask('issue', ('backend/core.py',), 'Repair', ('Run tests',),
                        ('backend_pytest',), True, json.dumps(issue))
    run = {'id':'b' * 32, 'source':'sonarqube', 'phase':'complete',
           'free_tier_plan':{'issue_ids':['issue'], 'base_commit':commit}, 'events':[]}
    monkeypatch.setattr(s, 'get', lambda uid: run)
    monkeypatch.setattr(s, 'planned_repair', lambda body: task)
    monkeypatch.setattr(s, 'investigate_finding', lambda uid, body: {
        'base_commit':commit, 'source_sha256':'c' * 64, 'issue_id':'issue'})
    monkeypatch.setattr(s.FreeTierDemoBudget, 'from_environment', lambda path: object())
    for key in ('NIGHTOPS_REAL_REPAIR_ENABLED', 'NIGHTOPS_DOCKER_VERIFICATION',
                'NIGHTOPS_FREE_TIER_ONLY', 'NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED'):
        monkeypatch.setenv(key, '1')
    monkeypatch.setenv('GROQ_API_KEY', 'test-secret')
    monkeypatch.setenv('NIGHTOPS_REPAIR_REPOSITORIES', json.dumps([str(repo.resolve())]))
    monkeypatch.setenv('NIGHTOPS_DOCKER_SNAPSHOT_FILES', json.dumps(['backend/core.py', 'backend/test_core.py']))
    threads = []
    class DeferredThread:
        def __init__(self, *, target, args, daemon): threads.append((target, args))
        def start(self): pass
    monkeypatch.setattr(s.threading, 'Thread', DeferredThread)
    uid = s.start_real_repair(s.RealRepairStart(run_id=run['id'], issue_id='issue'))['id']
    assert len(threads) == 1
    assert s.start_real_repair(s.RealRepairStart(run_id=run['id'], issue_id='issue'))['id'] == uid
    assert len(threads) == 1
    first = s.real_snapshot(uid)
    assert first['job']['state'] == 'queued' and first['job']['attempts'] == 0
    assert first['events'][0]['event'] == 'submitted'
    assert 'workspace_directory' not in first['job']
    with s.REAL_LOCK:
        s.REAL_ACTIVE.remove(uid)
    restored = s.real_snapshot(uid)
    assert not restored['active'] and restored['job']['attempts'] == 0
    assert len(threads) == 1
    with pytest.raises(s.HTTPException):
        s.approve_real_repair(uid, s.RepairApproval(patch_digest='wrong', execution_id='wrong'))
    assert s.real_repair_report(uid).status_code == 200


def test_real_repair_wires_shared_budget_to_proposal_and_independent_review(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    backend = repo / 'backend'
    backend.mkdir(parents=True)
    store = tmp_path / 'store'
    store.mkdir()
    directory = store / 'repair'
    directory.mkdir()
    monkeypatch.setattr(s, 'BASE', backend)
    monkeypatch.setattr(s, 'STORE', store)
    budget = object()
    seen = {}
    def configured_budget(path):
        seen['budget_path'] = path
        return budget
    monkeypatch.setattr(s.FreeTierDemoBudget, 'from_environment', configured_budget)
    class Transport:
        def __init__(self, path, received, *, preserve_review):
            seen['transport'] = (received, preserve_review)
    class Executor:
        def __init__(self, transport): seen['executor'] = transport
    class Verifier:
        def __init__(self, files, *, reviewer): seen['verifier'] = (files, reviewer)
    class Worker:
        def __init__(self, *args, **kwargs): seen['worker'] = kwargs
    monkeypatch.setattr(s, 'OmegaProposalTransport', Transport)
    monkeypatch.setattr(s, 'TirionProposalExecutor', Executor)
    monkeypatch.setattr(s, 'DockerPatchVerifier', Verifier)
    monkeypatch.setattr(s, 'WorkerOrchestrator', Worker)
    state = {'repository':str(repo.resolve()), 'base_commit':'a' * 40,
             'snapshot_files':['backend/core.py', 'backend/test_core.py']}
    s.real_orchestrator(directory, state, execute=True)
    assert seen['budget_path'].name == 'free-tier-budget.sqlite'
    assert seen['transport'] == (budget, True)
    assert seen['verifier'] == (state['snapshot_files'], budget)
    assert isinstance(seen['executor'], Transport)


def test_real_repair_failed_baseline_persists_without_proposal_or_redispatch(tmp_path, monkeypatch):
    import json
    repo = tmp_path / 'repo'
    backend = repo / 'backend'
    backend.mkdir(parents=True)
    store = tmp_path / 'store'
    store.mkdir()
    monkeypatch.setattr(s, 'BASE', backend)
    monkeypatch.setattr(s, 'STORE', store)
    uid = 'd' * 32
    directory = s.real_root() / uid
    directory.mkdir()
    commit = 'a' * 40
    state = {'repository':str(repo.resolve()), 'run_id':'b' * 32, 'issue_id':'issue',
             'base_commit':commit, 'source_sha256':'c' * 64, 'snapshot_files':['backend/core.py'], 'created_at':'now'}
    worker = s.real_orchestrator(directory, state)
    task = s.RepairTask('issue', ('backend/core.py',), 'Repair', ('Run tests',),
                        ('backend_pytest',), True,
                        json.dumps({'key':'issue', 'file':'backend/core.py', 'line':1}))
    state['job_id'] = worker.submit(task, run_id=state['run_id'])
    s.write_json(directory / 'state.json', state)
    class Workspace:
        base_commit = commit
        def __init__(self): self.directory = directory / 'worktree-record'
        def create_workspace(self): return self.directory
    class FailedVerifier:
        def baseline(self, task, workspace, execution_id):
            return {'status':'failed', 'reason':'Docker unavailable', 'results':[]}
    monkeypatch.setattr(s, 'investigate_finding', lambda uid, body: {'base_commit':commit, 'source_sha256':'c' * 64})
    monkeypatch.setattr(s, 'RepairWorkspace', lambda *args, **kwargs: Workspace())
    monkeypatch.setattr(s.FreeTierDemoBudget, 'from_environment', lambda path: object())
    monkeypatch.setattr(s, 'OmegaProposalTransport', lambda *args, **kwargs: object())
    monkeypatch.setattr(s, 'TirionProposalExecutor', lambda transport: object())
    monkeypatch.setattr(s, 'DockerPatchVerifier', lambda files, reviewer: FailedVerifier())
    s.run_real_repair(uid)
    snapshot = s.real_snapshot(uid)
    assert snapshot['job']['state'] == 'failed'
    assert snapshot['job']['verification_evidence']['baseline']['status'] == 'failed'
    assert any(event['event'] == 'verification_baseline' for event in snapshot['events'])
    assert snapshot['job']['attempts'] == 1 and not snapshot['active']
    assert s.real_snapshot(uid)['job']['attempts'] == 1


def test_real_repair_rejects_stale_planned_commit(monkeypatch):
    for key in ('NIGHTOPS_REAL_REPAIR_ENABLED', 'NIGHTOPS_DOCKER_VERIFICATION',
                'NIGHTOPS_FREE_TIER_ONLY', 'NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED'):
        monkeypatch.setenv(key, '1')
    monkeypatch.setenv('GROQ_API_KEY', 'test-secret')
    monkeypatch.setattr(s, 'planned_repair', lambda body: object())
    monkeypatch.setattr(s, 'get', lambda uid: {'free_tier_plan':{'issue_ids':['issue'], 'base_commit':'a' * 40}})
    monkeypatch.setattr(s, 'investigate_finding', lambda uid, body: {'base_commit':'b' * 40})
    with pytest.raises(s.HTTPException) as error:
        s.start_real_repair(s.RealRepairStart(run_id='a' * 32, issue_id='issue'))
    assert error.value.status_code == 409 and 'revision changed' in error.value.detail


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
    assert subprocess.run([sys.executable,"-c",code],env=env,cwd=s.BASE,check=False,timeout=30).returncode==17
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
    j.update(mode="live",phase="analysis",tokens_remaining=s.CALL_TOKENS*4,cost_budget_usd=10)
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

def test_provider_health_is_configuration_only(monkeypatch):
    monkeypatch.setattr(s, "MODEL", "openai:test-model")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert s.provider_health()["status"] == "missing_credential"
    monkeypatch.setenv("OPENAI_API_KEY", "private-test-key")
    health = s.provider_health()
    assert health["status"] == "configuration_ready"
    assert "private-test-key" not in str(health)
    monkeypatch.setenv("NIGHTOPS_COST_BUDGET_USD", "nan")
    assert s.provider_health()["status"] == "invalid_budget"

def test_conflicting_dispatch_is_rejected():
    uid = start()["id"]
    first, second = s.get(uid), s.get(uid)
    first["in_flight"] = "scan"
    s.record(first, "dispatched", "tool_call")
    second["in_flight"] = "scan"
    with pytest.raises(s.StateConflict):
        s.record(second, "duplicate", "tool_call")
    assert len(s.get(uid)["events"]) == 2

def test_interrupted_live_call_not_replayed(monkeypatch):
    uid = start()["id"]
    j = s.get(uid)
    j.update(mode="live", phase="analysis", in_flight="analysis")
    s.record(j, "dispatched", "tool_call")
    with TestClient(s.app):
        result = s.get(uid)
        assert result["phase"] == "failed"
        assert "not replayed" in result["events"][-1]["message"]

def test_cost_budget_fails_before_provider_call(monkeypatch):
    j = s.get(start()["id"])
    j.update(mode="live", phase="analysis", cost_budget_usd=0)
    s.record(j, "test")
    async def forbidden(_):
        pytest.fail("provider called despite exhausted budget")
    monkeypatch.setattr(s, "invoke", forbidden)
    asyncio.run(s.tick(j))
    assert s.get(j["id"])["phase"] == "failed"

def test_patch_download_requires_approval():
    uid = start()["id"]
    with pytest.raises(s.HTTPException) as error:
        asyncio.run(s.artifact(uid, "patch"))
    assert error.value.status_code == 404


def test_pausing_interrupted_live_call_never_replays():
    uid = start()["id"]
    j = s.get(uid)
    j.update(mode="live", phase="analysis", in_flight="analysis")
    s.record(j, "dispatched")
    result = asyncio.run(s.control(uid, s.Action(action="pause")))
    assert result["phase"] == "failed"
    assert result["usage"]["unknown_calls"] == 1
    assert "in_flight" not in result


def test_paused_readonly_checkpoint_can_resume():
    uid = start()["id"]
    j = s.get(uid)
    j["in_flight"] = "scan"
    s.record(j, "dispatched")
    assert asyncio.run(s.control(uid, s.Action(action="pause")))["paused"]
    assert not s.get(uid).get("in_flight")
    assert not asyncio.run(s.control(uid, s.Action(action="resume")))["paused"]


def test_inflight_tick_does_not_reserve_or_dispatch(monkeypatch):
    j = s.get(start()["id"])
    j.update(mode="live", phase="analysis", in_flight="analysis")
    s.record(j, "dispatched")
    async def forbidden(_):
        pytest.fail("duplicate dispatch")
    monkeypatch.setattr(s, "invoke", forbidden)
    asyncio.run(s.tick(j))
    assert s.get(j["id"])["tokens_remaining"] == s.TOKEN_BUDGET


def test_atomic_idle_check_rejects_second_start():
    start()
    other = dict(id="other", phase="scan", cycle=1, events=[])
    with pytest.raises(s.StateConflict):
        s.record(other, "start", require_idle=True)
    assert len(s.jobs()) == 1


def test_public_output_does_not_expose_agent_internals():
    j = s.get(start()["id"])
    j.update(analysis={"summary":"private"}, plan={"summary":"private"},
             review="private", results=[{"review":"private"}])
    assert "private" not in str(s.public(j))


def test_sonar_plan_to_docker_verification_keeps_review_and_reanalysis_pending(tmp_path, monkeypatch):
    import json
    from test_patch_verifier import RunnerDouble, result
    from worker_orchestrator import WorkerOrchestrator, StateConflict
    from patch_verifier import DockerPatchVerifier

    backend = tmp_path / 'backend'
    backend.mkdir()
    (backend / 'core.py').write_text('value = 1')
    monkeypatch.setattr(s, 'BASE', backend)
    monkeypatch.setenv('NIGHTOPS_REPAIR_ALLOWED_PATHS', '["backend/core.py", "app/page.tsx"]')
    finding = {'key': 'issue', 'file': 'backend/core.py', 'line': 1,
               'type': 'CODE_SMELL', 'message': 'python -m dangerous', 'rule': 'py:1'}
    plan = {'phase': 'triage', 'source': 'sonarqube', 'scan': {'candidates': [finding]}}
    s.transition(plan, {'result': {'indices': [0]}})
    run_id = 'a' * 32
    monkeypatch.setattr(s, 'get', lambda uid: plan)
    task = s.planned_repair(s.RepairSubmission(run_id=run_id, issue_id='issue'))
    assert task.executable_checks == ('backend_pytest',)
    assert task.verification_criteria == tuple(plan['tasks'][0]['verification'])
    assert task.require_sonar_reanalysis

    class Workspace:
        base_commit = 'b' * 40
        path = tmp_path / 'worktree'
        directory = tmp_path / 'workspace'
        changed = False
        patch = b'proposed patch'
        def create_workspace(self):
            return self.path
        def inspect_changes(self):
            return ['backend/core.py'] if self.changed else []
        def generate_patch(self):
            return self.patch
        def validate_patch(self, patch):
            assert patch == self.patch

    class Executor:
        def execute(self, task, workspace, execution_id):
            workspace.changed = True
        def cancel(self, execution_id):
            pass

    workspace = Workspace()
    runner = RunnerDouble([result('1'), result('2')])
    verifier = DockerPatchVerifier(['backend/core.py', 'backend/test_core.py'], runner=runner)
    orchestrator = WorkerOrchestrator(tmp_path / 'repair.sqlite', lambda task: workspace,
                                      Executor(), verifier=verifier)
    job_id = orchestrator.submit(task, run_id=run_id)
    orchestrator.dispatch(job_id)
    job = orchestrator.get(job_id)
    evidence = json.loads(job['verification_evidence'])
    assert job['state'] == 'awaiting_review'
    assert evidence['baseline']['status'] == 'passed'
    assert evidence['results'][0]['status'] == 'passed'
    assert evidence['review']['status'] == 'not_executed'
    assert evidence['sonar_reanalysis']['status'] == 'not_executed'
    assert [call[0] for call in runner.calls] == ['backend_pytest', 'backend_pytest']
    with pytest.raises(StateConflict):
        orchestrator.approve(job_id, job['patch_digest'], job['execution_id'])

    plan['tasks'][0]['file'] = 'app/page.tsx'
    with pytest.raises(s.HTTPException) as error:
        s.planned_repair(s.RepairSubmission(run_id=run_id, issue_id='issue'))
    assert error.value.status_code == 422


def test_docker_verifier_requires_explicit_configuration(monkeypatch):
    from patch_verifier import DisabledVerifier, DockerPatchVerifier
    monkeypatch.delenv('NIGHTOPS_DOCKER_VERIFICATION', raising=False)
    assert isinstance(s.repair_orchestrator().verifier, DisabledVerifier)
    monkeypatch.setenv('NIGHTOPS_DOCKER_VERIFICATION', '1')
    monkeypatch.setenv('NIGHTOPS_DOCKER_SNAPSHOT_FILES', '["backend/server.py"]')
    orchestrator = s.repair_orchestrator()
    assert isinstance(orchestrator.verifier, DockerPatchVerifier)
    from worker_orchestrator import DisabledExecutor
    assert isinstance(orchestrator.executor, DisabledExecutor)


def test_sonar_scan_uses_mocked_cloud_and_sorts(monkeypatch):
    import httpx
    from sonar_client import SonarClient
    calls = []
    def handler(request):
        calls.append(request)
        if request.url.path.endswith("project_status"):
            return httpx.Response(200, json={"projectStatus": {"status": "OK", "conditions": []}})
        return httpx.Response(200, json={"issues": [
            {"key": "minor", "severity": "MINOR", "component": "p:a.py"},
            {"key": "critical", "severity": "CRITICAL", "component": "p:b.py"}],
            "paging": {"pageIndex": 1, "pageSize": 100, "total": 2}})
    monkeypatch.setenv("SONAR_TOKEN", "secret")
    monkeypatch.setattr(s, "SonarClient", lambda token: SonarClient(token, transport=httpx.MockTransport(handler)))
    result = s.sonar_scan()
    assert [item["key"] for item in result["candidates"]] == ["critical", "minor"]
    assert result["quality_gate"]["status"] == "OK"
    assert len(calls) == 2 and all(call.method == "GET" for call in calls)


def test_sonar_pipeline_persists_tasks_and_gate(monkeypatch):
    monkeypatch.setenv("SONAR_TOKEN", "never-persist-this")
    uid = asyncio.run(s.start(s.Start(mode="fixture", source="sonarqube")))["id"]
    findings = [dict(key="high", file="src/a.py", severity="CRITICAL", rule="py:1", message="fix"),
                dict(key="low", file="src/b.py", severity="MINOR", rule="py:2", message="fix")]
    async def invoke(j):
        if j["phase"] == "scan":
            return dict(candidates=findings, quality_gate={"status":"ERROR", "conditions":[]})
        if j["phase"] == "analysis":
            assert j["scan"]["candidates"] == findings
            return dict(result=dict(summary="analysis"))
        return dict(result=dict(indices=[0], summary="plan"))
    monkeypatch.setattr(s, "invoke", invoke)
    for _ in range(3):
        asyncio.run(s.tick(s.get(uid)))
    job = s.get(uid)
    assert job["phase"] == "complete"
    assert [t["issue_id"] for t in job["tasks"]] == ["high", "low"]
    assert job["tasks"][0]["file"] == "src/a.py"
    assert job["tasks"][0]["verification"]
    assert job["quality_gate"]["status"] == "ERROR"
    assert "never-persist-this" not in str(job)
    assert len(job["events"]) >= 7
    assert asyncio.run(s.artifact(uid, "sonar")).status_code == 200


@pytest.mark.parametrize("issue,expected", [
    ({"file": "src/a.py", "line": 3, "type": "CODE_SMELL"}, 0),
    ({"file": "src/a.py", "line": 3, "type": "BUG"}, 1),
    ({"file": "../secret", "line": 3, "type": "CODE_SMELL"}, 2),
    ({"file": ".env", "line": 3, "type": "CODE_SMELL"}, 2),
    ({"file": "src/a.py", "line": True, "type": "CODE_SMELL"}, 2),
    ({"file": "src\\\\a.py", "line": 1, "type": "CODE_SMELL"}, 2),
])
def test_repair_priority_rejects_unactionable_locations(issue, expected):
    assert s.repair_priority(issue) == expected


def test_morning_reports_use_persisted_evidence():
    uid = start()["id"]
    j = s.get(uid)
    j.update(source="sonarqube", scan={"candidates": [{"key": "issue-1"}]},
             tasks=[{"issue_id": "issue-1"}], quality_gate={"status": "OK"})
    s.record(j, "test failure", "error")
    response = asyncio.run(s.artifact(uid, "report.json"))
    import json
    report = json.loads(response.body)
    assert report["findings"] == [{"key": "issue-1"}]
    assert report["proposed_fixes"] == [{"issue_id": "issue-1"}]
    assert report["verification"] is None
    assert report["failures"][-1]["message"] == "test failure"
    assert report["pending_approvals"] == []
    assert "disabled" in report["execution"]
    markdown = asyncio.run(s.artifact(uid, "report")).body.decode()
    assert "issue-1" in markdown and "## Costs" in markdown
    assert "## Repair lifecycle" in markdown
    assert "Compiler checks only" not in markdown


def test_repair_api_and_report_include_persisted_verification(monkeypatch):
    import json
    uid = start()['id']
    evidence = {'status': 'failed', 'baseline': {'status': 'passed', 'snapshot_digest': '1' * 64},
                'results': [{'status': 'failed', 'exit_code': 1}]}
    job = {'id': 'repair', 'run_id': uid, 'task': json.dumps({'issue_id': 'issue'}),
           'verification_evidence': json.dumps(evidence), 'workspace_directory': 'private'}
    class StoredJobs:
        def list_jobs(self):
            return [job]
        def get(self, job_id):
            return job
    monkeypatch.setattr(s, 'repair_orchestrator', lambda: StoredJobs())
    public = s.get_repair_job('repair')
    assert public['verification_evidence'] == evidence
    assert 'workspace_directory' not in public
    report = s.morning_report(s.get(uid))
    assert report['repair_verification'][0]['verification_evidence'] == evidence


def test_morning_report_distinguishes_pending_repair_checks(monkeypatch):
    import json
    uid = start()['id']
    class StoredJobs:
        def list_jobs(self):
            return [{'id': state, 'run_id': uid, 'state': state, 'task': json.dumps({'issue_id': state}),
                     'verification_evidence': None} for state in
                    ('awaiting_review', 'awaiting_reanalysis', 'failed')]
    monkeypatch.setattr(s, 'repair_orchestrator', lambda: StoredJobs())
    report = s.morning_report(s.get(uid))
    assert [item['state'] for item in report['pending_repair_checks']] == ['awaiting_review', 'awaiting_reanalysis']
    assert report['repair_failures'] == [{'job_id': 'failed', 'state': 'failed'}]


def test_morning_report_tracks_only_pending_approval():
    j = s.get(start()["id"])
    j.update(phase="approval", diff="patch", digest="abc")
    assert s.morning_report(j)["pending_approvals"] == [{"digest": "abc", "kind": "patch"}]
    j["phase"] = "approved"
    assert not s.morning_report(j)["pending_approvals"]


def test_invalid_model_identifier_rejected(monkeypatch):
    monkeypatch.setattr(s, "MODEL", "openai:key=secret")
    assert s.provider_health()["status"] == "invalid_model"


