"""Offline tests only: no real model, Docker or external network calls."""
import hashlib
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

from tirion_container_boundary import (BoundaryRefusal, validate_provider_request, validate_container,
    docker_create_args, reported_usage, MODEL, OneCallGateway)
from omega_tirion_transport import (OmegaTirionTransport, make_dispatch, valid_html_replacement,
    TARGET, ISSUE, RULE, FRAGMENT)
from tirion_proposal import TirionProposalExecutor
from tirion_worker import RepairTask, WorkerDisabledError

IMAGE='sha256:'+'1'*64
EXECUTION='a'*32
BASE='b'*40
PLAN_RUN='d'*32
PLAN_SHA='e'*64
SOURCE='prefix '+FRAGMENT+' suffix'
SOURCE_SHA=hashlib.sha256(SOURCE.encode()).hexdigest()
FINDING={'key':ISSUE,'rule':RULE,'file':TARGET,'line':4,'message':'Missing generic font family'}
TASK=RepairTask(ISSUE,(TARGET,),'Add a generic fallback.',('Preserve the declaration.',),('backend_pytest',),True,json.dumps(FINDING))


def request(**changes):
    data={'task':{'issue_id':ISSUE},'sonar_issue':FINDING,'target_file':TARGET,'source':FRAGMENT,'source_sha256':SOURCE_SHA}
    data.update(changes)
    return {'execution_id':EXECUTION,'prompt':'Data only.\n'+json.dumps(data)}


def test_admission_binds_exact_finding_target_and_source():
    dispatch,admission=make_dispatch(request(),base_commit=BASE,source_sha256=SOURCE_SHA,plan_run_id=PLAN_RUN,plan_sha256=PLAN_SHA,timeout=60)
    assert admission['base_commit']==BASE and admission['source_sha256']==SOURCE_SHA
    assert dispatch['target']==TARGET and len(admission['prompt_sha256'])==64
    for invalid in (request(target_file='backend/server.py'),request(sonar_issue={**FINDING,'key':'other'}),
                    request(source_sha256='c'*64),request(source='untrusted extra file')):
        with pytest.raises(BoundaryRefusal):
            make_dispatch(invalid,base_commit=BASE,source_sha256=SOURCE_SHA,plan_run_id=PLAN_RUN,plan_sha256=PLAN_SHA,timeout=60)


def test_replacement_allows_only_generic_fallback_in_exact_declaration():
    assert valid_html_replacement({'original_text':'font-family:Georgia;','replacement_text':'font-family:Georgia, serif;'},SOURCE)
    assert not valid_html_replacement({'original_text':FRAGMENT,'replacement_text':FRAGMENT+'<script>bad()</script>'},SOURCE)
    assert not valid_html_replacement({'original_text':'Georgia','replacement_text':'Arial'},SOURCE)


def test_gateway_denies_arbitrary_model_tool_payload_and_budget():
    valid={'model':MODEL,'messages':[{'role':'user','content':'repair'}],'max_tokens':128,'stream':True}
    assert validate_provider_request(valid,4096)['stream_options']=={'include_usage':True}
    for bad in ({**valid,'model':'paid-model'},{**valid,'tools':[{'type':'function'}]},
                {**valid,'url':'https://other.example/secret'},
                {**valid,'messages':[{'role':'user','content':'x'*5000}]},
                {**valid,'max_tokens':2048},{**valid,'max_completion_tokens':128}):
        with pytest.raises(BoundaryRefusal):validate_provider_request(bad,4096)


def test_usage_requires_reconciled_provider_totals():
    content=b'{"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}'
    assert reported_usage(content,False)=={'inputTokens':10,'outputTokens':4}
    assert reported_usage(b'data: '+content+b'\n\ndata: [DONE]\n\n',True)=={'inputTokens':10,'outputTokens':4}
    assert reported_usage(b'{"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":999}}',False) is None


def test_docker_command_and_inspect_reject_host_exposure():
    args=docker_create_args('docker',IMAGE,EXECUTION)
    assert '--network' in args and args[args.index('--network')+1]=='none'
    assert '--read-only' in args and '--privileged' not in args and '-v' not in args
    inspect={'Image':IMAGE,'Config':{'Labels':{'org.nightops.execution':EXECUTION},'User':'65534:65534','Env':[]},
        'HostConfig':{'NetworkMode':'none','ReadonlyRootfs':True,'Privileged':False,'CapDrop':['ALL'],
            'SecurityOpt':['no-new-privileges:true'],'PidsLimit':48,'Memory':768*1024*1024,
            'NanoCpus':1000000000,'Tmpfs':{'/nightops-work':'rw,nosuid,nodev,noexec,size=128m,mode=0700,uid=65534,gid=65534'},'Binds':None},'Mounts':[]}
    validate_container(inspect,IMAGE,EXECUTION)
    for field,value in [('NetworkMode','bridge'),('ReadonlyRootfs',False),('Binds',['C:/Users:/host']),
                        ('Privileged',True),('CapAdd',['SYS_ADMIN']),('PidsLimit',0),('SecurityOpt',[]),
                        ('Tmpfs',{'/nightops-work':'rw,mode=0777'})]:
        bad={**inspect,'HostConfig':{**inspect['HostConfig'],field:value}}
        with pytest.raises(BoundaryRefusal):validate_container(bad,IMAGE,EXECUTION)


def test_gateway_refuses_duplicate_or_unreserved_calls_without_transport(monkeypatch):
    class Budget:
        call_tokens=4096
        def reserve_tirion(self):return None
    def forbidden(*args,**kwargs):raise AssertionError('No provider call')
    gateway=OneCallGateway(Budget(),'fixture-not-key',client_factory=forbidden)
    body={'model':MODEL,'messages':[{'role':'user','content':'repair'}],'max_tokens':100}
    with pytest.raises(BoundaryRefusal,match='budget'):gateway.forward(body,time.monotonic()+2,threading.Event())
    with pytest.raises(BoundaryRefusal,match='duplicate'):gateway.forward(body,time.monotonic()+2,threading.Event())


class FixtureBoundary:
    """Synthetic response used only by offline contract test."""
    def __init__(self,result=None):
        self.calls=0
        self.result=result
    def preflight(self):pass
    def cleanup(self,eid):pass
    def run(self,request,deadline,cancel):
        self.calls+=1
        if self.result=='fail':raise BoundaryRefusal('fixture interruption')
        proposal={'target_file':TARGET,'source_sha256':SOURCE_SHA,
            'original_text':'font-family:Georgia;','replacement_text':'font-family:Georgia, serif;',
            'repair_explanation':'Add CSS fallback','expected_outcome':'Preserve Georgia preference'}
        if self.result=='unsafe':proposal['replacement_text']='<script>bad()</script>'
        envelope={'schema_version':1,'exit_code':0,'exit_classification':'success',
            'outcome':{'status':'completed'},'structured_output':proposal}
        return {'exitCode':0,'stdout':json.dumps(envelope),'stderr':'','timedOut':False}


class Workspace:
    base_commit=BASE
    def __init__(self):self.source=SOURCE
    def proposal_source(self,target):
        assert target==TARGET
        return self.source,SOURCE_SHA
    def apply_proposal(self,target,old,new,digest):
        assert target==TARGET and digest==SOURCE_SHA
        self.source=self.source.replace(old,new,1)
    def generate_patch(self):
        return self.source.encode()
    def validate_patch(self,patch):
        assert patch==self.source.encode()


def test_actual_omega_bridge_fixture_result_binds_durable_proposal(tmp_path):
    boundary=FixtureBoundary()
    transport=OmegaTirionTransport(tmp_path,BASE,SOURCE_SHA,None,plan_run_id=PLAN_RUN,plan_sha256=PLAN_SHA,boundary=boundary)
    workspace=Workspace()
    executor=TirionProposalExecutor(transport,timeout=60)
    result=executor.execute(TASK,workspace,EXECUTION)
    assert (tmp_path/'omega-home'/'store.key').is_file()
    assert (tmp_path/'omega_sessions.json').is_file()
    assert workspace.source==SOURCE.replace('Georgia;','Georgia, serif;')
    assert result==hashlib.sha256(workspace.source.encode()).hexdigest()
    info=transport.diagnostics(EXECUTION)
    assert info['status']=='completed' and info['receipt']['omega_session_id']
    assert 'output' not in info['receipt']
    assert info['receipt']['admission']['plan_run_id']==PLAN_RUN
    assert info['receipt']['admission']['plan_sha256']==PLAN_SHA
    assert info['receipt']['patch_sha256']==hashlib.sha256(workspace.generate_patch()).hexdigest()
    assert info['receipt']['candidate_sha256']==result
    with pytest.raises(WorkerDisabledError):executor.execute(TASK,Workspace(),'c'*32)
    assert boundary.calls==1


@pytest.mark.parametrize('outcome',['fail','unsafe'])
def test_interrupted_or_unsafe_fixture_never_applies_or_redispatches(tmp_path,outcome):
    boundary=FixtureBoundary(outcome)
    transport=OmegaTirionTransport(tmp_path,BASE,SOURCE_SHA,None,plan_run_id=PLAN_RUN,plan_sha256=PLAN_SHA,boundary=boundary)
    workspace=Workspace()
    executor=TirionProposalExecutor(transport,timeout=60)
    with pytest.raises(WorkerDisabledError):executor.execute(TASK,workspace,EXECUTION)
    assert workspace.source==SOURCE
    assert transport.diagnostics(EXECUTION)['status']=='pending'
    with pytest.raises(WorkerDisabledError):executor.execute(TASK,Workspace(),'c'*32)
    assert boundary.calls==1



def test_gateway_forwards_exact_one_pinned_request_and_records_usage():
    import httpx
    calls=[]; reservations=[]; records=[]
    class Budget:
        call_tokens=4096
        def reserve_tirion(self):
            reservations.append(24576)
            return '2026-12-23'
        def record_tirion(self,day,usage):
            records.append((day,usage)); return usage
    def handle(req):
        calls.append(req)
        assert str(req.url)=='https://api.groq.com/openai/v1/chat/completions'
        assert req.headers['Authorization']=='Bearer fixture-key'
        assert json.loads(req.content)['model']==MODEL
        return httpx.Response(200,json={'usage':{'prompt_tokens':10,'completion_tokens':4,'total_tokens':14},'choices':[]})
    gateway=OneCallGateway(Budget(),'fixture-key',client_factory=lambda **kwargs:httpx.Client(transport=httpx.MockTransport(handle),**kwargs))
    response=gateway.forward({'model':MODEL,'messages':[{'role':'user','content':'fixture'}],'max_tokens':128},time.monotonic()+3,threading.Event())
    assert response['status']==200 and len(calls)==1
    assert reservations==[24576]
    assert records==[('2026-12-23',{'inputTokens':10,'outputTokens':4})]


def test_gateway_missing_usage_locks_unknown_and_does_not_retry():
    import httpx
    records=[]
    class Budget:
        call_tokens=4096
        def reserve_tirion(self):return 'day'
        def record_tirion(self,day,usage):records.append((day,usage));return usage
    gateway=OneCallGateway(Budget(),'fixture-key',client_factory=lambda **kwargs:httpx.Client(
        transport=httpx.MockTransport(lambda req:httpx.Response(200,json={'choices':[]})),**kwargs))
    body={'model':MODEL,'messages':[{'role':'user','content':'fixture'}],'max_tokens':128}
    with pytest.raises(BoundaryRefusal,match='receipt'):
        gateway.forward(body,time.monotonic()+3,threading.Event())
    assert records==[('day',None)]
    with pytest.raises(BoundaryRefusal,match='duplicate'):
        gateway.forward(body,time.monotonic()+3,threading.Event())


def test_sonar_revision_is_exact_and_read_only():
    import httpx
    from sonar_client import SonarClient, SonarError
    def handle(req):
        assert req.method=='GET' and req.url.path=='/api/project_analyses/search'
        assert req.url.params['branch']=='main' and req.url.params['ps']=='1'
        return httpx.Response(200,json={'analyses':[{'revision':BASE}]})
    with SonarClient('fixture',transport=httpx.MockTransport(handle)) as client:
        assert client.fetch_latest_analysis_revision('AlphaZ-afk_NightOps')==BASE
        with pytest.raises(ValueError):client.fetch_latest_analysis_revision('x',branch='other')
    with SonarClient('fixture',transport=httpx.MockTransport(lambda req:httpx.Response(200,json={'analyses':[{'revision':'other'}]}))) as client:
        with pytest.raises(SonarError):client.fetch_latest_analysis_revision('x')


def test_handover_never_claims_unobserved_pr_or_gate():
    from repair_reports import render_guarded_handover
    report=render_guarded_handover({'scan':{'candidates':[FINDING]}},
        {'job':{'state':'awaiting_reanalysis','verification_evidence':{'baseline':{'status':'passed'},
        'results':[{'status':'passed'}],'review':{'status':'passed'}}}},
        {'status':'completed','receipt':{'omega_session_id':'fixture-session'}},sonar_revision=BASE)
    assert '1 findings observed' in report and 'fixture-session' in report
    assert 'Candidate Sonar reanalysis: pending' in report
    assert 'no merge is authorized' in report and 'PR to approve' not in report



def test_mock_docker_boundary_runs_one_fixture_protocol_and_cleans_container(monkeypatch):
    """All Docker frames here are synthetic; verifies host protocol and cleanup."""
    import tirion_container_boundary as b
    from pathlib import Path
    steps=[]
    class FakeBoundary(b.DockerTirionBoundary):
        def __init__(self):
            self.image=IMAGE;self.docker=str(Path('docker').resolve());self.budget=None;self.api_key='fixture'
        def preflight(self):steps.append('preflight')
        def _command(self,args,timeout=15):
            steps.append(args[0])
            if args[:2]==['inspect','--format']:
                if 'Config.Labels' in args[2]:
                    return EXECUTION
                return None
            if args[0]=='create':return 'container-id'
            if args[0]=='inspect':
                return json.dumps([{'Image':IMAGE,'Config':{'Labels':{'org.nightops.execution':EXECUTION},
                    'User':'65534:65534','Env':[]},
                    'HostConfig':{'NetworkMode':'none','ReadonlyRootfs':True,'Privileged':False,'CapDrop':['ALL'],
                      'SecurityOpt':['no-new-privileges:true'],'PidsLimit':48,'Memory':768*1024*1024,
                      'NanoCpus':1000000000,'Tmpfs':{'/nightops-work':'rw,nosuid,nodev,noexec,size=128m,mode=0700,uid=65534,gid=65534'}},'Mounts':[]}])
            if args[:2]==['rm','-f']:return 'removed'
            raise AssertionError(args)
    class FakeProcess:
        def __init__(self,args):
            assert args[1:3]==['start','-ai']
            self.frames=iter([{'kind':'containment_ready','network':'none','uid':65534,'version':'0.5.0.983'},
              {'kind':'provider_request','body':{'model':MODEL}},
              {'kind':'worker_result','exit_code':0,'output':'fixture'}])
        def send(self,value):steps.append(value['kind'])
        def receive(self,*a):return next(self.frames)
        def finish(self,*a):return 0
        def close(self):steps.append('close')
    class FakeGateway:
        def __init__(self,*a):self.attempted=False
        def forward(self,*a):
            self.attempted=True
            return {'kind':'provider_response','body':'fixture'}
    monkeypatch.setattr(b,'FramedProcess',FakeProcess)
    monkeypatch.setattr(b,'OneCallGateway',FakeGateway)
    result=FakeBoundary().run({'execution_id':EXECUTION,'prompt':'fixture','timeout':10},time.monotonic()+10,threading.Event())
    assert result['stdout']=='fixture'
    assert steps[-2:]==['inspect','rm']
    assert steps.count('provider_response')==1


def test_docker_preflight_rejects_remote_context_or_wrong_image(monkeypatch):
    import tirion_container_boundary as b
    jar=b.DockerTirionBoundary(IMAGE,None,'fixture',docker=str(Path('docker').resolve()))
    monkeypatch.setattr(jar,'_command',lambda args,timeout=15:'tcp://elsewhere:2375')
    with pytest.raises(BoundaryRefusal,match='local Docker'):
        jar.verify_image()
    monkeypatch.setattr(jar,'_command',lambda args,timeout=15:
        'unix:///var/run/docker.sock' if args[0]=='context' else json.dumps([{'Id':IMAGE,'Os':'linux','Config':{'Labels':{}}}]))
    with pytest.raises(BoundaryRefusal,match='image identity'):
        jar.verify_image()
    monkeypatch.setattr(jar,'_command',lambda args,timeout=15:
        'unix:///var/run/docker.sock' if args[0]=='context' else json.dumps([{'Id':IMAGE,'Os':'linux','Config':{'Labels':{b.IMAGE_LABEL:b.ARCHIVE_SHA},'Entrypoint':['python','-B','/opt/nightops-worker.py'],'User':'65534:65534'}}]))
    jar.verify_image()



def test_server_only_admits_exact_html_issue_with_operator_opt_in(monkeypatch):
    import server as s
    from fastapi import HTTPException
    run={'source':'sonarqube','phase':'complete','tasks':[{'issue_id':ISSUE,'file':TARGET,
        'repair_instructions':'Add fallback','verification':['preserve structure']}],
        'scan':{'candidates':[FINDING]}}
    monkeypatch.setattr(s,'get',lambda uid:run)
    monkeypatch.setenv('NIGHTOPS_REPAIR_ALLOWED_PATHS',json.dumps([TARGET]))
    monkeypatch.delenv('NIGHTOPS_TIRION_INTEGRATION',raising=False)
    body=s.RepairSubmission(run_id='a'*32,issue_id=ISSUE)
    with pytest.raises(HTTPException) as error:s.planned_repair(body)
    assert error.value.status_code==422
    monkeypatch.setenv('NIGHTOPS_TIRION_INTEGRATION','1')
    task=s.planned_repair(body)
    assert task.permitted_paths==(TARGET,) and task.require_sonar_reanalysis
    run['scan']['candidates']=[{**FINDING,'rule':'css:other'}]
    with pytest.raises(HTTPException) as error:s.planned_repair(body)
    assert error.value.status_code==422


def test_server_html_investigation_binds_sonar_revision_and_rejects_changed_source(monkeypatch,tmp_path):
    import server as s
    from fastapi import HTTPException
    source=(FRAGMENT+'\n').encode()
    backend=tmp_path/'backend';backend.mkdir();(backend/'shift.html').write_bytes(source)
    monkeypatch.setattr(s,'BASE',backend)
    run={'source':'sonarqube','phase':'complete','tasks':[{'issue_id':ISSUE,'file':TARGET,
        'repair_instructions':'Add fallback','verification':['preserve structure']}],
        'scan':{'candidates':[FINDING]},'investigations':[]}
    monkeypatch.setattr(s,'get',lambda uid:run)
    monkeypatch.setattr(s,'record',lambda *args,**kwargs:None)
    monkeypatch.setenv('NIGHTOPS_REPAIR_ALLOWED_PATHS',json.dumps([TARGET]))
    monkeypatch.setenv('NIGHTOPS_TIRION_INTEGRATION','1')
    monkeypatch.setenv('SONAR_PROJECT_KEY','AlphaZ-afk_NightOps')
    monkeypatch.setenv('SONAR_BRANCH','main')
    monkeypatch.setenv('SONAR_TOKEN','fixture')
    class Client:
        def __init__(self,token):assert token=='fixture'
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def fetch_latest_analysis_revision(self,*args,**kwargs):return BASE
        def fetch_findings(self,*args,**kwargs):return [FINDING]
    monkeypatch.setattr(s,'SonarClient',Client)
    other='c'*40
    stale=[False]
    original=b'<!doctype html>\n<style>\nbody{}\n'+source
    (backend/'shift.html').write_bytes(original)
    def git(root,*args):
        if args[0]=='rev-parse':return other.encode()
        if args[0]=='ls-tree':return b'100644 blob '+b'1'*40+b'\tbackend/shift.html\0'
        if args[:2]==('cat-file','-s'):return str(len(original)).encode()
        if args[:2]==('cat-file','blob'):
            if args[-1].startswith(BASE) and stale[0]:return b'changed'
            return original
        if args[0]=='merge-base':
            assert args==('merge-base','--is-ancestor',BASE,other);return b''
        raise AssertionError(args)
    monkeypatch.setattr(s,'workspace_git',git)
    observation=s.investigate_finding('a'*32,s.InvestigationSubmission(issue_id=ISSUE))
    assert observation['sonar_revision']==BASE and observation['base_commit']==other
    assert observation['source_sha256']==hashlib.sha256(original).hexdigest()
    stale[0]=True
    with pytest.raises(HTTPException) as error:s.investigate_finding('a'*32,s.InvestigationSubmission(issue_id=ISSUE))
    assert error.value.status_code==409



def test_guarded_budget_requires_existing_shared_ledger_and_never_clears_stop(monkeypatch,tmp_path):
    import server as s
    import sqlite3
    monkeypatch.setenv('NIGHTOPS_TIRION_INTEGRATION','1')
    missing=tmp_path/'missing.sqlite'
    monkeypatch.setenv('NIGHTOPS_SHARED_FREE_TIER_DB',str(missing))
    with pytest.raises(ValueError,match='existing reviewed'):
        s.real_repair_budget()
    assert not missing.exists()
    ledger=tmp_path/'reviewed.sqlite'
    with sqlite3.connect(ledger) as db:
        db.execute('CREATE TABLE free_tier_policy(id INTEGER,model TEXT,in_flight INTEGER,stop_reason TEXT)')
        db.execute('CREATE TABLE reviewer_budget(day TEXT,requests INT,reserved_tokens INT)')
        db.execute("INSERT INTO free_tier_policy VALUES (1,'groq:openai/gpt-oss-20b',0,'rate_limited')")
    monkeypatch.setenv('NIGHTOPS_SHARED_FREE_TIER_DB',str(ledger))
    with pytest.raises(ValueError,match='reconciliation'):
        s.real_repair_budget()
    with sqlite3.connect(ledger) as db:
        assert db.execute('SELECT stop_reason FROM free_tier_policy').fetchone()[0]=='rate_limited'
        # Synthetic test-only ledger; never change a user's policy database.
        db.execute('UPDATE free_tier_policy SET stop_reason=NULL')
    monkeypatch.setattr(s.FreeTierDemoBudget,'from_environment',lambda path:path)
    assert s.real_repair_budget()==ledger.resolve()



def test_preflight_needs_real_container_probe_receipt_before_admission(monkeypatch):
    import tirion_container_boundary as b
    from types import SimpleNamespace
    jar=b.DockerTirionBoundary(IMAGE,None,'fixture',docker=str(Path('docker').resolve()))
    monkeypatch.setattr(jar,'verify_image',lambda:None)
    monkeypatch.setattr(b.uuid,'uuid4',lambda:SimpleNamespace(hex=EXECUTION))
    calls=[]
    monkeypatch.setattr(jar,'cleanup',lambda eid:calls.append(('removed',eid)))
    receipt={'kind':'conformance_pass','network':'none','root_readonly':True,'uid':65534,
        'no_host_mounts':True,'tirion_version':'0.5.0.983+a793bae22837'}
    result=[receipt]
    def command(args,timeout=15):
        if args[0]=='create':
            assert args[-1]=='--probe';return 'fixture-id'
        if args[0]=='inspect':
            return json.dumps([{'Image':IMAGE,'Config':{'Labels':{'org.nightops.execution':EXECUTION},
                'User':'65534:65534','Env':[]},
                'HostConfig':{'NetworkMode':'none','ReadonlyRootfs':True,'Privileged':False,'CapDrop':['ALL'],
                  'SecurityOpt':['no-new-privileges:true'],'PidsLimit':48,'Memory':768*1024*1024,
                  'NanoCpus':1000000000,'Tmpfs':{'/nightops-work':'rw,nosuid,nodev,noexec,size=128m,mode=0700,uid=65534,gid=65534'}},'Mounts':[]}])
        if args[:2]==['start','-a']:return json.dumps(result[0])
        raise AssertionError(args)
    monkeypatch.setattr(jar,'_command',command)
    assert jar.preflight()==receipt
    result[0]={**receipt,'network':'bridge'}
    with pytest.raises(BoundaryRefusal):jar.preflight()
    assert calls==[('removed',EXECUTION),('removed',EXECUTION)]


def test_server_refuses_changed_persisted_omega_plan_before_tirion_dispatch(monkeypatch,tmp_path):
    import server as s
    monkeypatch.setenv('NIGHTOPS_TIRION_INTEGRATION','1')
    monkeypatch.setattr(s,'real_repair_budget',lambda:None)
    monkeypatch.setattr(s,'get',lambda run_id:{'free_tier_plan':{'issue_ids':[ISSUE],'base_commit':BASE,'summary':'changed'}})
    def forbidden(*args,**kwargs):
        raise AssertionError('Tirion transport must not be constructed for changed plan')
    monkeypatch.setattr(s,'OmegaTirionTransport',forbidden)
    state={'repository':str(s.BASE.parent.resolve(strict=True)),'target_file':TARGET,
        'run_id':PLAN_RUN,'issue_id':ISSUE,'base_commit':BASE,'source_sha256':SOURCE_SHA,'plan_sha256':PLAN_SHA}
    with pytest.raises(WorkerDisabledError,match='plan changed'):
        s.real_orchestrator(tmp_path,state,execute=True)

def test_tirion_reservation_uses_existing_daily_budget_and_preserves_review(tmp_path,monkeypatch):
    from repair_demo import FreeTierDemoBudget
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED','1')
    budget=FreeTierDemoBudget(tmp_path/'budget.sqlite')
    day=budget._reserve(preserve_review=True)
    assert day and budget._record(day,{'inputTokens':100,'outputTokens':50})
    assert budget.reserve_tirion()==day
    assert budget._reserve() is None
    assert budget.record_tirion(day,{'inputTokens':5000,'outputTokens':1024})
    row=budget.status()['usage'][0]
    assert row['requests']==2 and row['reserved_tokens']==4096+24576
    assert budget.reserve_tirion() is None
    assert budget._reserve()==day
    assert budget._record(day,{'inputTokens':10,'outputTokens':10})
    assert budget.status()['usage'][0]['reserved_tokens']==32768

def test_tirion_large_reservation_refuses_when_review_slot_not_available(tmp_path,monkeypatch):
    from repair_demo import FreeTierDemoBudget
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED','1')
    budget=FreeTierDemoBudget(tmp_path/'budget.sqlite',daily_tokens=28000)
    assert budget.reserve_tirion() is None
    assert not budget.status()['in_flight']
    assert not budget.status()['stop_reason']

def test_tirion_usage_unknown_or_oversize_stops_shared_budget(tmp_path,monkeypatch):
    from repair_demo import FreeTierDemoBudget
    monkeypatch.setenv('NIGHTOPS_REVIEW_FREE_TIER_CONFIRMED','1')
    for index,usage in enumerate((None,{'inputTokens':24576,'outputTokens':1})):
        budget=FreeTierDemoBudget(tmp_path/f'budget-{index}.sqlite')
        day=budget.reserve_tirion()
        assert day and budget.record_tirion(day,usage) is None
        assert budget.status()['stop_reason'] and not budget.status()['in_flight']
        assert budget._reserve() is None

def test_tirion_gateway_refuses_oversize_without_reservation_or_provider():
    class Budget:
        def reserve_tirion(self):raise AssertionError('Reservation attempted')
    gate=OneCallGateway(Budget(),'fixture',client_factory=lambda **kw:None)
    body={'model':MODEL,'messages':[{'role':'user','content':'x'*24576}],'max_tokens':1024}
    with pytest.raises(BoundaryRefusal,match='reservation'):
        gate.forward(body,time.monotonic()+5,threading.Event())
