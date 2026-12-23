"""Generic repository tests: local fixture repos; Docker opt-in and no model."""
import hashlib
import json
import os
import subprocess
from pathlib import Path
import pytest

try:
    from backend import generic_repository as g
    from backend import generic_repository_api as api
except ImportError:
    import generic_repository as g
    import generic_repository_api as api

IMAGE="sha256:619251f56b16382dfbd5dfeb8409c27a97e65409265ee0aa245ce56bb6fff7ba"
URL="https://github.com/example/fixture"
PY={"src/logic.py":"def add(a,b):\n    return a+b+0\n",
    "tests/test_logic.py":"from logic import add\n\ndef test_add():\n    assert add(2,3)==5\n",
    "requirements.txt":"pytest\n"}
JS={"src/logic.mjs":"export function add(a,b) { return a+b+0 }\n",
    "tests/logic.test.mjs":"import test from 'node:test'; import assert from 'node:assert/strict'; import {add} from '../src/logic.mjs'; test('add',()=>assert.equal(add(2,3),5));\n",
    "package.json":'{"type":"module","scripts":{"test":"echo ignored"}}\n'}


def git(path,*args):
    return subprocess.check_output(["git","-C",str(path),*args],stderr=subprocess.DEVNULL).decode().strip()


def repo(tmp_path,files,target,*,approve=True,url=URL):
    root=tmp_path/"repository";root.mkdir()
    for name,contents in files.items():
        p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(contents.encode())
    git(root,"init")
    git(root,"remote","add","origin",url+".git")
    git(root,"add","--all")
    git(root,"-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-m","Synthetic sample fixture")
    base=git(root,"rev-parse","HEAD")
    cfg={"repository_url":url,"checkout":str(root),"base_commit":base,"candidate_branch":"nightops/fixture","sonar_project":"fixture_project",
         "candidate_paths":[target],"approve_tests":approve,"image_id":IMAGE if approve else None}
    return root,cfg,g.approved_grant(url,base,[cfg])


@pytest.mark.parametrize("files,target,profile",[(PY,"src/logic.py","python-pytest"),(JS,"src/logic.mjs","node-test")])
def test_distinct_actual_git_layouts_and_candidate_without_original_write(tmp_path,files,target,profile):
    root,cfg,grant=repo(tmp_path,files,target)
    record,blobs=g.discover(grant)
    assert record["status"]=="discovered" and record["stacks"]==[profile]
    assert record["test_profiles"][0]["status"]=="supported"
    path=record["candidate_paths"][0]
    changed,patch=g.candidate(record["manifest"],blobs,target,"a+b+0","a+b",path["source_sha256"])
    assert changed[target]!=blobs[target] and (root/target).read_bytes()==blobs[target]
    assert patch["patch_sha256"]==hashlib.sha256(patch["patch"].encode()).hexdigest()
    assert g.snapshot_digest(changed)!=g.snapshot_digest(blobs)
    assert "not AI output" in patch["provenance"]
    assert not git(root,"status","--porcelain")


@pytest.mark.parametrize("url",["http://github.com/a/b","https://github.com/a/b?token=x","https://github.com/a/../b","https://evil.com/a/b","https://user@github.com/a/b","https://github.com/a/b.git"])
def test_reject_unsafe_uri(url):
    with pytest.raises(g.AdmissionError):g.repo_name(url)


@pytest.mark.parametrize("path",["../x.py","/x.py","C:/x.py","src\\x.py","src/CON.py","src/test_x.py","tests/x.py","src/password.py","src/setup.py","src/hook.js"])
def test_unsafe_patch_paths(path):
    try:assert not g.patchable(path)
    except g.AdmissionError:pass


def test_unapproved_wrong_base_origin_and_stale_permission(tmp_path):
    root,cfg,grant=repo(tmp_path,PY,"src/logic.py")
    with pytest.raises(g.AdmissionError):g.approved_grant(URL,"a"*40,[cfg])
    with pytest.raises(g.AdmissionError):g.approved_grant(URL,cfg["base_commit"],[cfg,cfg])
    git(root,"remote","set-url","origin","https://github.com/example/other")
    with pytest.raises(g.AdmissionError,match="origin"):g.discover(grant)


def test_unsupported_dependencies_and_hooks_held(tmp_path):
    files={**PY,"requirements.txt":"requests==2.32.3\n"}
    _,_,grant=repo(tmp_path,files,"src/logic.py")
    row,_=g.discover(grant)
    assert row["status"]=="held" and row["test_profiles"][0]["reason"]=="External Python dependencies not supported"


def test_node_custom_scripts_ignored_and_external_deps_held(tmp_path):
    files={**JS,"package.json":'{"dependencies":{"unknown":"1.0"},"scripts":{"test":"touch /tmp/wrong"}}'}
    _,_,grant=repo(tmp_path,files,"src/logic.mjs")
    row,_=g.discover(grant)
    assert row["status"]=="held" and row["test_profiles"][0]["reason"]=="External Node dependencies/workspaces not supported"


def test_stale_or_ambiguous_replacement_refused(tmp_path):
    _,_,grant=repo(tmp_path,PY,"src/logic.py")
    row,blobs=g.discover(grant);known=row["candidate_paths"][0]["source_sha256"]
    for target,old,new,sha in (("tests/test_logic.py","assert","pass",known),("src/logic.py","a+b+0","a+b","0"*64),
        ("src/logic.py","missing","x",known),("src/logic.py","a","b",known)):
        with pytest.raises(g.AdmissionError):g.candidate(row["manifest"],blobs,target,old,new,sha)


def test_sensitive_named_files_are_never_snapshotted(tmp_path):
    files={**PY,".env":"FAKE_TOKEN=not-a-real-key\n","src/token_notes.txt":"private fixture data"}
    _,_,grant=repo(tmp_path,files,"src/logic.py")
    row,blobs=g.discover(grant)
    assert ".env" not in blobs and "src/token_notes.txt" not in blobs and row["omitted_files"]==2


def test_symlink_lfs_submodule_like_entry_refused(tmp_path):
    root,cfg,grant=repo(tmp_path,PY,"src/logic.py")
    # Gitlink mode is representable even on Windows without filesystem symlinks.
    git(root,"update-index","--add","--cacheinfo","160000",cfg["base_commit"],"vendor-submodule")
    git(root,"-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-m","Synthetic submodule entry")
    new={**cfg,"base_commit":git(root,"rev-parse","HEAD")}
    with pytest.raises(g.AdmissionError,match="Symlinks and submodules"):g.discover(g.Grant.from_config(new))


def test_binding_exact_revision_and_repository(tmp_path):
    _,cfg,grant=repo(tmp_path,PY,"src/logic.py")
    class Github:
        def get_json(self,path,params=None):
            if path=="/repos/example/fixture":return {"full_name":"example/fixture","default_branch":"main"}
            return {"ref":"refs/heads/main","object":{"sha":cfg["base_commit"]}}
    class Sonar:
        def get_json(self,path,params=None):
            if path=="/api/navigation/component":return {"key":"fixture_project","alm":{"key":"github","url":URL}}
            return {"analyses":[{"revision":cfg["base_commit"]}]}
    assert g.binding(grant,Github(),Sonar())["permission"]=="read_only"
    class Wrong(Sonar):
        def get_json(self,path,params=None):
            if path=="/api/navigation/component":return {"key":"fixture_project","alm":{"key":"github","url":"https://github.com/example/wrong"}}
            return super().get_json(path,params)
    with pytest.raises(g.AdmissionError):g.binding(grant,Github(),Wrong())


@pytest.mark.parametrize("files,target",[(PY,"src/logic.py"),(JS,"src/logic.mjs")])
def test_api_fixture_flow_and_durable_approval(tmp_path,monkeypatch,files,target):
    root,cfg,_=repo(tmp_path,files,target)
    monkeypatch.setenv("NIGHTOPS_GENERIC_REPOSITORIES",json.dumps([cfg]))
    monkeypatch.setenv("NIGHTOPS_GENERIC_STORE",str(tmp_path/"runs"))
    # Synthetic runner for API state contract only, never presented as actual Docker proof.
    class FixtureRunner:
        def __init__(self,image):self.image=image
        def run(self,profile,blobs):
            return {"profile":profile["id"],"status":"passed","passed_count":1,"image_id":self.image,"snapshot_sha256":g.snapshot_digest(blobs),"evidence_mode":"fixture"}
    monkeypatch.setattr(api,"GenericDockerRunner",FixtureRunner)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app=FastAPI();app.include_router(api.router)
    with TestClient(app) as c:
        request={"repository_url":URL,"base_commit":cfg["base_commit"],"read_only_confirmed":True}
        r=c.post("/api/generic/discover",json=request);assert r.status_code==201
        row=r.json();p="/api/generic/runs/"+row["id"]
        m=row["manifest_sha256"]
        assert c.post(p+"/baseline",json={"manifest_sha256":m,"approve_tests":False}).status_code==409
        assert c.post(p+"/baseline",json={"manifest_sha256":m,"approve_tests":True}).json()["status"]=="baseline_passed"
        assert c.post(p+"/baseline",json={"manifest_sha256":m,"approve_tests":True}).status_code==409
        body={"manifest_sha256":m,"approve_patch":True,"target_path":target,"original_text":"a+b+0","replacement_text":"a+b","source_sha256":row["candidate_paths"][0]["source_sha256"]}
        verified=c.post(p+"/verify-patch",json=body).json()
        assert verified["status"]=="candidate_verified"
        assert verified["independent_review"]["status"]=="not_executed" and verified["pr_gate"]["status"]=="not_executed"
        assert verified["publication"]["status"]=="not_executed"
        assert c.get(p).json()["candidate"]["patch_sha256"]==verified["candidate"]["patch_sha256"]
        assert "fixture"==verified["candidate_results"][0]["evidence_mode"]
        assert not git(root,"status","--porcelain")


@pytest.mark.docker_integration
@pytest.mark.parametrize("files,target",[(PY,"src/logic.py"),(JS,"src/logic.mjs")])
def test_actual_generic_docker_baseline_candidate(tmp_path,files,target):
    if os.getenv("NIGHTOPS_GENERIC_DOCKER_TEST")!="1":pytest.skip("Explicit local offline Docker opt-in required")
    root,cfg,grant=repo(tmp_path,files,target)
    row,blobs=g.discover(grant)
    runner=g.GenericDockerRunner(IMAGE)
    baseline=runner.run(row["test_profiles"][0],blobs)
    assert baseline["status"]=="passed",baseline
    changed,patch=g.candidate(row["manifest"],blobs,target,"a+b+0","a+b",row["candidate_paths"][0]["source_sha256"])
    result=runner.run(row["test_profiles"][0],changed)
    assert result["status"]=="passed",result
    assert baseline["snapshot_sha256"]!=result["snapshot_sha256"] and baseline["cleanup_ok"] and result["cleanup_ok"]
    assert not git(root,"status","--porcelain")


def test_remote_pr_requires_exact_single_file_blob(tmp_path,monkeypatch):
    import base64
    _,cfg,grant=repo(tmp_path,PY,"src/logic.py")
    row,blobs=g.discover(grant)
    updated,receipt=g.candidate(row["manifest"],blobs,"src/logic.py","a+b+0","a+b",row["candidate_paths"][0]["source_sha256"])
    head="c"*40
    class Github:
        extra=False
        wrong_blob=False
        def get_json(self,path,params=None):
            if path=="/repos/example/fixture":return {"full_name":"example/fixture","default_branch":"main"}
            if path.endswith("/git/ref/heads/main"):return {"ref":"refs/heads/main","object":{"sha":cfg["base_commit"]}}
            if path.endswith("/git/trees/"+cfg["base_commit"]):
                return {"truncated":False,"tree":[{"path":"src/logic.py","type":"blob","mode":"100644","sha":"a"*40}]}
            if path.endswith("/git/trees/"+head):
                tree=[{"path":"src/logic.py","type":"blob","mode":"100644","sha":"b"*40}]
                if self.extra:tree.append({"path":"changed.py","type":"blob","mode":"100644","sha":"d"*40})
                return {"truncated":False,"tree":tree}
            if path.endswith("/git/blobs/"+"b"*40):
                return {"encoding":"base64","content":base64.b64encode(blobs["src/logic.py"] if self.wrong_blob else updated["src/logic.py"]).decode()}
            raise AssertionError("Unexpected fixture endpoint")
    class Sonar:
        def get_json(self,path,params=None):
            if path=="/api/navigation/component":return {"key":"fixture_project","alm":{"key":"github","url":URL}}
            return {"analyses":[{"revision":cfg["base_commit"]}]}
    calls=[]
    def guard(gh,sonar,expected):
        calls.append(expected)
        return {"status":"verified","evidence_mode":"injected_fixture_or_adapter","head_sha":head,"base_sha":cfg["base_commit"],"merge_performed":False}
    monkeypatch.setattr(g,"verify_pr_gate",guard)
    gh=Github()
    proof=g.verify_remote_candidate(grant,receipt,9,head,gh,Sonar())
    assert proof["candidate_patch_sha256"]==receipt["patch_sha256"] and proof["candidate_source_sha256"]==receipt["candidate_sha256"]
    assert proof["evidence_mode"]=="injected_fixture_or_adapter" and not proof["merge_performed"] and len(calls)==1
    gh.extra=True
    with pytest.raises(g.AdmissionError,match="beyond"):g.verify_remote_candidate(grant,receipt,9,head,gh,Sonar())
    gh.extra=False;gh.wrong_blob=True
    with pytest.raises(g.AdmissionError,match="bytes"):g.verify_remote_candidate(grant,receipt,9,head,gh,Sonar())
    assert len(calls)==1


def test_public_import_requires_exact_approval_before_network(tmp_path,monkeypatch):
    try:from backend.generic_import import import_public
    except ImportError:from generic_import import import_public
    monkeypatch.setattr(subprocess,"run",lambda *a,**kw:pytest.fail("Unexpected network or clone"))
    for url,base,confirmed in ((URL,"a"*40,False),("http://github.com/a/b","a"*40,True),(URL,"short",True)):
        with pytest.raises(g.AdmissionError):import_public(url,base,tmp_path,confirmed)


def test_interrupted_durable_claim_blocks_replay(tmp_path,monkeypatch):
    _,cfg,_=repo(tmp_path,PY,"src/logic.py")
    monkeypatch.setenv("NIGHTOPS_GENERIC_REPOSITORIES",json.dumps([cfg]))
    monkeypatch.setenv("NIGHTOPS_GENERIC_STORE",str(tmp_path/"runs"))
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app=FastAPI();app.include_router(api.router)
    with TestClient(app) as c:
        row=c.post("/api/generic/discover",json={"repository_url":URL,"base_commit":cfg["base_commit"],"read_only_confirmed":True}).json()
        (tmp_path/"runs"/(row["id"]+".baseline_running.claim")).write_text("interrupted",encoding="utf-8")
        monkeypatch.setattr(api,"GenericDockerRunner",lambda *_:pytest.fail("Replay attempted"))
        r=c.post("/api/generic/runs/"+row["id"]+"/baseline",json={"manifest_sha256":row["manifest_sha256"],"approve_tests":True})
        assert r.status_code==409 and "reconciliation" in r.json()["detail"]


def test_standard_test_summary_parser_rejects_log_only_and_failure():
    assert g.standardized_pass_count("python-pytest",". [100%]\n1 passed in 0.02s")==1
    assert g.standardized_pass_count("python-pytest","1 passed in 0.02s\nother output")==0
    assert g.standardized_pass_count("python-pytest","2 failed, 1 passed in 0.03s")==0
    assert g.standardized_pass_count("node-test","arbitrary # pass 1")==0
    good="# tests 1\n# suites 0\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n# duration_ms 15.123"
    assert g.standardized_pass_count("node-test",good)==1
    assert g.standardized_pass_count("node-test",good.replace("# fail 0","# fail 1"))==0
    assert g.standardized_pass_count("node-test",good.replace("# tests 1","# tests 2"))==0

@pytest.mark.docker_integration
@pytest.mark.parametrize("files,target",[(PY,"src/logic.py"),(JS,"src/logic.mjs")])
def test_actual_generic_docker_api_pipeline(tmp_path,monkeypatch,files,target):
    if os.getenv("NIGHTOPS_GENERIC_DOCKER_TEST")!="1":pytest.skip("Explicit local offline Docker opt-in required")
    root,cfg,_=repo(tmp_path,files,target)
    monkeypatch.setenv("NIGHTOPS_GENERIC_REPOSITORIES",json.dumps([cfg]))
    monkeypatch.setenv("NIGHTOPS_GENERIC_STORE",str(tmp_path/"runs"))
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app=FastAPI();app.include_router(api.router)
    with TestClient(app) as c:
        row=c.post("/api/generic/discover",json={"repository_url":URL,"base_commit":cfg["base_commit"],"read_only_confirmed":True}).json()
        endpoint="/api/generic/runs/"+row["id"];m=row["manifest_sha256"]
        before=c.post(endpoint+"/baseline",json={"manifest_sha256":m,"approve_tests":True}).json()
        assert before["status"]=="baseline_passed",before.get("baseline_results")
        after=c.post(endpoint+"/verify-patch",json={"manifest_sha256":m,"approve_patch":True,"target_path":target,
               "original_text":"a+b+0","replacement_text":"a+b","source_sha256":row["candidate_paths"][0]["source_sha256"]}).json()
        assert after["status"]=="candidate_verified",after.get("candidate_results")
        for record in before["baseline_results"]+after["candidate_results"]:
            assert record["status"]=="passed" and record["passed_count"]>0 and record["cleanup_ok"] is True
            assert record["network"]=="none" and record["root_readonly"] and record["uid"]==65534 and record["no_host_mounts"]
        assert not git(root,"status","--porcelain")
        assert after["independent_review"]["status"]=="not_executed" and after["pr_gate"]["status"]=="not_executed"
        assert c.get(endpoint).json()["candidate"]["patch_sha256"]==after["candidate"]["patch_sha256"]
        print(json.dumps({"fixture_only":True,"layout":target,"baseline_results":before["baseline_results"],"candidate_results":after["candidate_results"],"patch_sha256":after["candidate"]["patch_sha256"],"no_model_calls":True}))


@pytest.mark.parametrize("fault",[None,"bind","network","cleanup","timeout","missing_image","credential_env"])
def test_generic_docker_confinement_contract_fixture(monkeypatch,fault):
    import io
    from types import SimpleNamespace
    runner=g.GenericDockerRunner(IMAGE)
    commands=[]; names=[]; create_cmd=[]
    def result(code=0,out=b"",err=b""):
        return SimpleNamespace(returncode=code,stdout=out,stderr=err)
    def command(args,timeout=45):
        commands.append(args)
        if args[:2]==["context","inspect"]:return result(out=b"unix:///var/run/docker.sock\n")
        if args[:2]==["image","inspect"]:return result(code=1) if fault=="missing_image" else result(out=(IMAGE+" linux\n").encode())
        if args[0]=="create":
            names.append(args[args.index("--name")+1])
            create_cmd.extend(args[args.index(IMAGE)+1:])
            assert "--mount" not in args and "--network" in args and "none" in args
            return result(out=b"fixture-container")
        if args[0]=="inspect" and "--format" not in args:
            row={"Image":IMAGE,"HostConfig":{"NetworkMode":"bridge" if fault=="network" else "none","ReadonlyRootfs":True,
                "Privileged":False,"CapDrop":["ALL"],"SecurityOpt":["no-new-privileges:true"],"Memory":512*1024*1024,
                "PidsLimit":64,"NanoCpus":1000000000,"Tmpfs":{"/work":"rw,nosuid,nodev,noexec,size=64m,mode=0700,uid=65534,gid=65534"}},
                "Config":{"User":"65534:65534","Entrypoint":["/usr/local/bin/python"],"Cmd":create_cmd,"Env":["HOME=/work","GROQ_API_KEY=synthetic-not-real"] if fault=="credential_env" else ["HOME=/work"]},
                "Mounts":[{"Type":"bind","Destination":"/host"}] if fault=="bind" else []}
            return result(out=json.dumps([row]).encode())
        if args[0]=="inspect":return result(out=names[0].encode())
        if args[0]=="rm":return result(code=1 if fault=="cleanup" else 0)
        pytest.fail("Unexpected fixture command")
    monkeypatch.setattr(runner,"command",command)
    launches=[]
    class Process:
        def __init__(self):
            self.stdout=io.BytesIO(b". [100%]\n1 passed in 0.01s\n")
            self.stdin=io.BytesIO()
            self.dead=False
        def wait(self,timeout):
            if fault=="timeout" and not self.dead:raise subprocess.TimeoutExpired("fixture",timeout)
            return 0
        def poll(self):
            return None if fault=="timeout" and not self.dead else 0
        def kill(self):self.dead=True
    def launch(args,**kwargs):
        launches.append(args);assert args[:3]==["docker","start","-ai"]
        return Process()
    monkeypatch.setattr(g.subprocess,"Popen",launch)
    profile={"id":"python-pytest","paths":["tests/test_sample.py"],"status":"supported"}
    blobs={"tests/test_sample.py":b"def test_sample(): assert True\n"}
    if fault=="missing_image":
        with pytest.raises(g.AdmissionError):runner.run(profile,blobs)
        assert not launches
        return
    outcome=runner.run(profile,blobs)
    if fault is None:
        assert outcome["status"]=="passed" and outcome["passed_count"]==1 and outcome["no_host_mounts"]
    else:
        assert outcome["status"]=="failed"
        if fault in ("bind","network","credential_env"):assert not launches
    assert any(cmd[:2]==["rm","-f"] for cmd in commands)


def test_generic_docker_profile_refuses_arbitrary_commands_fixture(monkeypatch):
    runner=g.GenericDockerRunner(IMAGE);monkeypatch.setattr(runner,"preflight",lambda:None)
    with pytest.raises(g.AdmissionError):
        runner.run({"id":"arbitrary-shell","paths":["tests/test_sample.py"],"status":"supported"},{"tests/test_sample.py":b"assert True"})


def test_python_package_dunder_paths_are_supported(tmp_path):
    files={"src/calc/__init__.py":"","src/calc/logic.py":"def add(a,b):\n    return a+b\n","tests/test_calc.py":"from calc.logic import add\ndef test_add(): assert add(1,2)==3\n"}
    _,_,grant=repo(tmp_path,files,"src/calc/logic.py")
    row,blobs=g.discover(grant)
    assert row["status"]=="discovered" and "src/calc/__init__.py" in blobs
    assert g.safe_path("src/calc/__init__.py").name=="__init__.py"


@pytest.mark.parametrize("fault",[None,"clone_failure","timeout","stale"])
def test_public_import_command_and_exact_revision_fixture(tmp_path,monkeypatch,fault):
    from types import SimpleNamespace
    try:from backend import generic_import as imp
    except ImportError:import generic_import as imp
    calls=[];base="a"*40
    def clone(args,**kwargs):
        calls.append((args,kwargs))
        assert "--no-checkout" in args and "credential.helper=" in args and "--branch" in args
        assert "http.followRedirects=false" in args and "protocol.file.allow=never" in args
        assert kwargs["env"]["GIT_TERMINAL_PROMPT"]=="0" and "GROQ_API_KEY" not in kwargs["env"]
        if fault=="timeout":raise subprocess.TimeoutExpired(args,120)
        return SimpleNamespace(returncode=1 if fault=="clone_failure" else 0)
    monkeypatch.setattr(imp.subprocess,"run",clone)
    monkeypatch.setattr(imp,"_validate_local_object_store",lambda path:None)
    monkeypatch.setattr(imp,"_git",lambda path,*args: (("b"*40 if fault=="stale" else base)+"\n").encode())
    if fault:
        with pytest.raises(g.AdmissionError):imp.import_public(URL,base,tmp_path,True)
    else:
        result=imp.import_public(URL,base,tmp_path,True)
        assert result.parent==tmp_path.resolve() and result.name.startswith("repo-")
    assert len(calls)==1


def test_candidate_requires_canonical_line_ending(tmp_path):
    files={**PY,"src/logic.py":"def add(a,b): return a+b+0"}
    _,_,grant=repo(tmp_path,files,"src/logic.py")
    row,blobs=g.discover(grant)
    with pytest.raises(g.AdmissionError,match="final newline"):
        g.candidate(row["manifest"],blobs,"src/logic.py","a+b+0","a+b",row["candidate_paths"][0]["source_sha256"])


def test_generic_api_binding_pr_and_failure_routes_fixture(tmp_path,monkeypatch):
    root,cfg,_=repo(tmp_path,PY,"src/logic.py")
    monkeypatch.setenv("NIGHTOPS_GENERIC_REPOSITORIES",json.dumps([cfg]));monkeypatch.setenv("NIGHTOPS_GENERIC_STORE",str(tmp_path/"runs"))
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app=FastAPI();app.include_router(api.router)
    class Reader:
        def __init__(self,*args):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
    monkeypatch.setattr(api,"HttpReader",Reader)
    monkeypatch.setattr(api,"binding",lambda *args:{"status":"verified"})
    monkeypatch.setattr(api,"verify_remote_candidate",lambda *args:{"status":"verified","evidence_mode":"injected_fixture_or_adapter"})
    with TestClient(app) as c:
        assert c.get("/api/generic/runs/malformed").status_code==404
        req={"repository_url":URL,"base_commit":cfg["base_commit"],"read_only_confirmed":False}
        assert c.post("/api/generic/discover",json=req).status_code==409
        req["read_only_confirmed"]=True
        row=c.post("/api/generic/discover",json=req).json();p="/api/generic/runs/"+row["id"];m=row["manifest_sha256"]
        assert len(c.get("/api/generic/runs").json()["runs"])==1
        monkeypatch.delenv("NIGHTOPS_GENERIC_SONAR_READ_TOKEN",raising=False)
        assert c.post(p+"/binding",json={"manifest_sha256":m,"approve_binding":True}).status_code==409
        monkeypatch.setenv("NIGHTOPS_GENERIC_SONAR_READ_TOKEN","synthetic-fixture")
        assert c.post(p+"/binding",json={"manifest_sha256":m,"approve_binding":False}).status_code==409
        assert c.post(p+"/binding",json={"manifest_sha256":m,"approve_binding":True}).json()["binding"]["status"]=="verified"
        body={"manifest_sha256":m,"approve_pr_read":True,"pr_number":1,"head_sha":"a"*40}
        assert c.post(p+"/pr-gate",json=body).status_code==409
        state=api.read(row["id"]);state["status"]="candidate_verified";state["candidate"]={};api.save(state)
        assert c.post(p+"/pr-gate",json=body).status_code==409
        monkeypatch.setattr(api,"verify_remote_candidate",lambda *args:{"status":"verified","evidence_mode":"live_read_only_api","merge_performed":False})
        proof=c.post(p+"/pr-gate",json=body).json()
        assert proof["pr_gate"]["status"]=="verified" and not proof["pr_gate"]["merge_performed"]
        assert proof["events"][-1]["kind"]=="pr_gate_verified"
