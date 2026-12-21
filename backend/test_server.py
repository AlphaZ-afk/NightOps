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
    monkeypatch.setenv("NIGHTOPS_COST_BUDGET_USD", "10")
    monkeypatch.setenv("NIGHTOPS_INPUT_USD_PER_MILLION", "1")
    monkeypatch.setenv("NIGHTOPS_OUTPUT_USD_PER_MILLION", "2")
    s.init()

def start():
    return asyncio.run(s.start(s.Start(mode="fixture")))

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


