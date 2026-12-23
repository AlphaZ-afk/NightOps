"""Offline container contract checks; no actual container or Tirion process."""
import base64
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC=importlib.util.spec_from_file_location('isolated_tirion_worker',
    Path(__file__).parent/'tirion-container'/'tirion_container_worker.py')
worker=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)


def test_worker_requires_nonroot_no_network_readonly_and_no_keys(monkeypatch):
    class FakePath:
        def __init__(self,name):self.name=name
        def read_text(self):
            return {'/proc/self/status':'CapEff: 0000000000000000\nNoNewPrivs: 1\n',
                    '/proc/net/route':'Iface Destination Gateway\n',
                    '/proc/self/mountinfo':'1 2 0:1 / / ro - overlay overlay ro'}[self.name]
        def exists(self):return False
    monkeypatch.setattr(worker,'Path',FakePath)
    monkeypatch.setattr(worker.os,'getuid',lambda:65534,raising=False)
    for key in ('GROQ_API_KEY','OPENAI_API_KEY','GITHUB_TOKEN','SONAR_TOKEN'):
        monkeypatch.delenv(key,raising=False)
    monkeypatch.setattr(worker,'check_private_workspace',lambda:None)
    worker.check_container()
    monkeypatch.setenv('GROQ_API_KEY','fixture')
    with pytest.raises(RuntimeError,match='credential'):worker.check_container()
    monkeypatch.delenv('GROQ_API_KEY')
    monkeypatch.setattr(worker.os,'getuid',lambda:0)
    with pytest.raises(RuntimeError,match='Containment'):worker.check_container()


def test_worker_routes_only_loopback_models_and_chat_and_rejects_other_paths(monkeypatch):
    answers=[]
    fake=SimpleNamespace(path='/v1/models',answer=lambda *a:answers.append(a))
    worker.Handler.do_GET(fake)
    assert json.loads(answers[-1][2])['data'][0]['id']==worker.MODEL
    fake.path='/wrong'
    worker.Handler.do_GET(fake)
    assert answers[-1][0]==404
    body=json.dumps({'model':worker.MODEL}).encode()
    fake.path='/v1/chat/completions';fake.headers={'Content-Length':str(len(body))};fake.rfile=io.BytesIO(body)
    messages=[]
    monkeypatch.setattr(worker,'send',lambda item:messages.append(item))
    monkeypatch.setattr(worker,'receive',lambda:{'kind':'provider_response','status':200,
        'content_type':'application/json','body':base64.b64encode(b'{}').decode()})
    worker.Handler.do_POST(fake)
    assert messages==[{'kind':'provider_request','body':{'model':worker.MODEL}}]
    assert answers[-1]==(200,'application/json',b'{}')
    fake.path='/wrong'
    worker.Handler.do_POST(fake)
    assert answers[-1][0]==502


def test_worker_builds_fixed_tool_disabled_offline_cli_with_only_mocked_process(monkeypatch,tmp_path):
    captured=[]
    monkeypatch.setattr(worker,'check_container',lambda:None)
    monkeypatch.setattr(worker,'Path',lambda name:tmp_path/Path(name).name)
    monkeypatch.setattr(worker,'receive',lambda:{'kind':'dispatch','prompt':'fixture data','timeout':10})
    monkeypatch.setattr(worker,'send',lambda value:captured.append(value))
    monkeypatch.setattr(worker.os,'getuid',lambda:65534,raising=False)
    monkeypatch.setattr(worker.http.server,'ThreadingHTTPServer',lambda address,handler:
        SimpleNamespace(serve_forever=lambda:None))
    def run(args,**kwargs):
        assert args[0]=='/usr/local/bin/tirion'
        assert args[args.index('--prompt-permission-mode')+1]=='fail-on-ask'
        assert args[args.index('--deny-tool')+1]=='*'
        assert args[args.index('--shell-sandbox')+1]=='required'
        assert args[args.index('--max-model-requests')+1]=='1'
        assert kwargs['env']['TIRION_OFFLINE']=='1'
        assert 'GROQ_API_KEY' not in kwargs['env']
        return SimpleNamespace(returncode=0,stdout=b'{}',stderr=b'')
    monkeypatch.setattr(worker.subprocess,'run',run)
    assert worker.main()==0
    assert captured[0]['kind']=='containment_ready' and captured[-1]['kind']=='worker_result'
    configuration=(tmp_path/'nightops-home'/'config'/'user-settings.toml').read_text()
    assert '127.0.0.1:18742' in configuration and 'source = "none"' in configuration


def test_workspace_requires_private_owner_mode_and_directory(monkeypatch):
    import stat
    value=SimpleNamespace(st_mode=stat.S_IFDIR|0o700,st_uid=65534,st_gid=65534)
    monkeypatch.setattr(worker,'Path',lambda _ : SimpleNamespace(lstat=lambda:value))
    worker.check_private_workspace()
    for invalid in (stat.S_IFDIR|0o777,stat.S_IFLNK|0o700):
        value.st_mode=invalid
        with pytest.raises(RuntimeError,match='Private worker workspace'):worker.check_private_workspace()
    value.st_mode=stat.S_IFDIR|0o700
    value.st_uid=0
    with pytest.raises(RuntimeError,match='Private worker workspace'):worker.check_private_workspace()



def test_container_frames_are_bounded_and_json_only(monkeypatch):
    out=io.StringIO()
    monkeypatch.setattr(worker.sys,'stdout',out)
    worker.send({'kind':'test'})
    assert json.loads(out.getvalue())=={'kind':'test'}
    with pytest.raises(ValueError):worker.send({'data':'x'*(2*worker.MAX+1)})
    monkeypatch.setattr(worker.sys,'stdin',SimpleNamespace(buffer=io.BytesIO(b'{"kind":"test"}\n')))
    assert worker.receive()=={'kind':'test'}
    monkeypatch.setattr(worker.sys,'stdin',SimpleNamespace(buffer=io.BytesIO(b'')))
    with pytest.raises(ValueError):worker.receive()


def test_containment_refuses_default_route_bind_and_rw_root(monkeypatch):
    state={'route':'Iface Destination Gateway\neth0 00000000 0','mount':'1 2 0:1 / / ro - overlay overlay ro','socket':False}
    class FakePath:
        def __init__(self,name):self.name=name
        def read_text(self):
            return {'/proc/self/status':'CapEff: 0000000000000000\nNoNewPrivs: 1\n',
                    '/proc/net/route':state['route'],'/proc/self/mountinfo':state['mount']}[self.name]
        def exists(self):return state['socket']
    monkeypatch.setattr(worker,'Path',FakePath)
    monkeypatch.setattr(worker.os,'getuid',lambda:65534,raising=False)
    with pytest.raises(RuntimeError,match='network route'):worker.check_container()
    state['route']='Iface Destination Gateway\n';state['mount']='1 2 0:1 / / rw - overlay overlay rw'
    with pytest.raises(RuntimeError,match='read-only'):worker.check_container()
    state['socket']=True
    with pytest.raises(RuntimeError,match='host data'):worker.check_container()



def test_conformance_probe_requires_exact_cli_version_and_unreachable_test_network(monkeypatch):
    captured=[]
    monkeypatch.setattr(worker,'check_container',lambda:None)
    monkeypatch.setattr(worker.os,'getuid',lambda:65534,raising=False)
    class Sock:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def settimeout(self,timeout):assert timeout==.5
        def connect_ex(self,address):assert address==('192.0.2.1',443);return worker.errno.ENETUNREACH
    monkeypatch.setattr(worker.socket,'socket',lambda *args:Sock())
    monkeypatch.setattr(worker.subprocess,'run',lambda args,**kwargs:SimpleNamespace(stdout=b'tirion 0.5.0.983+a793bae22837'))
    monkeypatch.setattr(worker,'send',lambda value:captured.append(value))
    assert worker.conformance_probe()==0
    assert captured[0]['kind']=='conformance_pass'
    monkeypatch.setattr(worker.subprocess,'run',lambda args,**kwargs:SimpleNamespace(stdout=b'other version'))
    with pytest.raises(RuntimeError,match='version mismatch'):worker.conformance_probe()
