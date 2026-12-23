"""Operator-approved generic onboarding and offline test/patch evidence.

No arbitrary clone, hooks, networked test, model inference, or publication. Test
profiles are intentionally restricted to dependency-free Node and stdlib Python
with pytest supplied by an operator-pinned local image.
"""
from __future__ import annotations

import base64
import difflib
import hashlib
import json
import os
import re
import stat
import subprocess
import threading
import time
import tomllib
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

try:
    from .repair_workspace import _git, _validate_local_object_store, SECRET_PATTERN
    from .pr_gate import HttpReader, ExpectedPR, verify_pr_gate
    from .docker_runner import _container_absent
except ImportError:
    from repair_workspace import _git, _validate_local_object_store, SECRET_PATTERN
    from pr_gate import HttpReader, ExpectedPR, verify_pr_gate
    from docker_runner import _container_absent

SHA = re.compile(r"[a-f0-9]{40}\Z")
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
URI = re.compile(r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9][A-Za-z0-9_.-]{0,99})\Z")
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")
PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,254}\Z")
BRANCH = re.compile(r"nightops/[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
MAX_FILES = 512
MAX_BYTES = 8 * 1024 * 1024
MAX_FILE = 256 * 1024
MAX_PATCH = 65536
SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".json", ".toml", ".ini", ".txt", ".cfg", ".yaml", ".yml", ".md"}
BLOCK_PARTS = {"node_modules","vendor","dist","build","coverage","__pycache__"}
SENSITIVE = re.compile(r"(?:secret|credential|password|token|private[_-]?key|\.pem$|\.pfx$)",re.I)
LIMITATIONS = [
    "Only dependency-free Node native tests or Python stdlib/pytest are supported in a preapproved local image.",
    "Other stacks, external dependencies, custom test scripts and unverified bindings are held.",
    "Generic live Omega/Tirion dispatch and PR publication are not enabled; a supplied structured replacement is operator input, not AI output.",
    "Passing baseline/candidate tests is not independent review, fresh PR Sonar approval, or permission to merge.",
]


class AdmissionError(ValueError):
    """Sanitized refusal; never include process output, secrets, or local path."""


def need(condition, message):
    if not condition:
        raise AdmissionError(message)


def utc():
    return datetime.now(timezone.utc).isoformat()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()


def repo_name(url):
    m = URI.fullmatch(url) if isinstance(url,str) else None
    need(m and ".." not in url and not url.endswith(".git"), "Use exact HTTPS GitHub owner/repo URI")
    return "/".join(m.groups())


def safe_path(name):
    need(isinstance(name,str) and 0 < len(name) <= 240 and "\\" not in name, "Unsafe repository path")
    p = PurePosixPath(name)
    need(not p.is_absolute() and str(p)==name and all(NAME.fullmatch(x) and x not in (".","..") and not x.endswith(("."," ")) for x in p.parts), "Unsafe repository path")
    # Refuse Windows devices and case-colliding paths on every host.
    need(not any(re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?",x,re.I) for x in p.parts),"Unsafe repository device name")
    return p


def selected_path(name):
    p=PurePosixPath(name)
    return (p.suffix.lower() in SUFFIXES and not any(x.startswith(".") or x.casefold() in BLOCK_PARTS or SENSITIVE.search(x) for x in p.parts))


def test_path(name):
    p=PurePosixPath(name)
    return (p.suffix==".py" and (p.name.startswith("test_") or p.name.endswith("_test.py"))) or (
        p.suffix in (".js",".mjs",".cjs") and (p.name.startswith("test_") or ".test." in p.name or ".spec." in p.name or p.parts[0] in ("test","tests")))


def patchable(name):
    p=safe_path(name)
    return (selected_path(name) and p.suffix in (".py",".js",".mjs",".cjs") and not test_path(name)
        and not any(x in ("test","tests") for x in p.parts)
        and p.name not in ("setup.py","conftest.py","manage.py","webpack.config.js","vite.config.js","next.config.js","eslint.config.js")
        and not any(x in p.name.lower() for x in (".config.","script","hook","migration")))


@dataclass(frozen=True)
class Grant:
    repository_url: str
    checkout: Path
    base_commit: str
    candidate_branch: str
    sonar_project: str | None
    candidate_paths: tuple[str,...]
    approve_tests: bool
    image_id: str | None

    @classmethod
    def from_config(cls, value):
        need(isinstance(value,dict) and set(value)=={"repository_url","checkout","base_commit","candidate_branch","sonar_project","candidate_paths","approve_tests","image_id"}, "Invalid operator grant")
        repo_name(value["repository_url"])
        need(isinstance(value["base_commit"],str) and SHA.fullmatch(value["base_commit"]), "Exact approved base commit required")
        need(isinstance(value["candidate_branch"],str) and BRANCH.fullmatch(value["candidate_branch"]), "Approved nightops candidate branch required")
        project=value["sonar_project"]
        need(project is None or isinstance(project,str) and PROJECT.fullmatch(project) and ".." not in project,"Invalid Sonar project")
        paths=value["candidate_paths"]
        need(isinstance(paths,list) and len(paths)<=50 and all(isinstance(x,str) and patchable(x) for x in paths) and len(set(paths))==len(paths),"Invalid explicit patch allowlist")
        path=Path(value["checkout"])
        need(path.is_absolute() and path.is_dir() and not path.is_symlink(),"Explicit local checkout required")
        try:
            raw=path.lstat()
            need(not (getattr(raw,"st_file_attributes",0) & getattr(stat,"FILE_ATTRIBUTE_REPARSE_POINT",0x400)), "Checkout cannot be a link")
        except OSError:raise AdmissionError("Checkout unavailable") from None
        image=value["image_id"]
        need(image is None or isinstance(image,str) and re.fullmatch(r"sha256:[a-f0-9]{64}",image),"Immutable operator-approved local test image required")
        need(type(value["approve_tests"]) is bool,"Explicit operator test permission required")
        need(not value["approve_tests"] or image is not None,"Approved test image required")
        return cls(value["repository_url"],path.resolve(strict=True),value["base_commit"],value["candidate_branch"],project,tuple(paths),value["approve_tests"],image)


def approved_grant(url,base, config=None):
    repo_name(url)
    need(isinstance(base,str) and SHA.fullmatch(base),"Exact base commit required")
    try:
        rows=json.loads(os.getenv("NIGHTOPS_GENERIC_REPOSITORIES","[]")) if config is None else config
        need(isinstance(rows,list) and len(rows)<=25,"Invalid operator grants")
        matches=[v for v in rows if isinstance(v,dict) and v.get("repository_url")==url and v.get("base_commit")==base]
        need(len(matches)==1,"Repository/base is not uniquely permitted by the operator")
        return Grant.from_config(matches[0])
    except (ValueError,TypeError,KeyError,OSError) as exc:
        if isinstance(exc,AdmissionError):raise
        raise AdmissionError("Invalid operator grant") from None


def committed_blobs(grant):
    """Read only exact committed regular text blobs; never checkout user hooks."""
    root=grant.checkout
    need(Path(os.fsdecode(_git(root,"rev-parse","--show-toplevel").strip())).resolve()==root,"Checkout must be a Git root")
    _validate_local_object_store(root)
    need(_git(root,"rev-parse","--verify",grant.base_commit+"^{commit}").decode().strip()==grant.base_commit,"Base commit unavailable")
    origin=_git(root,"config","--get-all","remote.origin.url").decode().strip().splitlines()
    need(origin in ([grant.repository_url],[grant.repository_url+".git"]),"Checkout origin must match explicit approved URI")
    raw=_git(root,"ls-tree","-r","-z",grant.base_commit)
    need(len(raw)<=512*1024,"Repository tree is too large")
    entries=raw.split(b"\0")
    need(entries[-1]==b"" and len(entries)<=MAX_FILES*4+1,"Repository tree exceeds admission limit")
    result={}; folded=set(); total=0; omitted=0
    for item in entries[:-1]:
        metadata,raw_name=item.split(b"\t",1)
        mode,kind,oid=metadata.decode("ascii").split()
        name=raw_name.decode("utf-8",errors="strict")
        need(mode in ("100644","100755") and kind=="blob","Symlinks and submodules are unsupported")
        # Hidden and sensitive files are deliberately omitted without reading contents.
        if not selected_path(name):
            omitted+=1;continue
        safe_path(name)
        need(name.casefold() not in folded,"Case-colliding paths are unsupported")
        folded.add(name.casefold())
        size=int(_git(root,"cat-file","-s",oid).strip())
        need(0<=size<=MAX_FILE and len(result)<MAX_FILES and total+size<=MAX_BYTES,"Source snapshot exceeds limit")
        data=_git(root,"cat-file","blob",oid)
        need(len(data)==size and b"\0" not in data and not SECRET_PATTERN.search(data),"Binary or credential-like source is unsupported")
        data.decode("utf-8",errors="strict")
        result[name]=data; total+=size
    need(bool(result),"No admitted text source files")
    return result,omitted


def supported_profiles(blobs):
    names=list(blobs)
    profiles=[]
    py=[n for n in names if PurePosixPath(n).suffix==".py"]
    js=[n for n in names if PurePosixPath(n).suffix in (".js",".mjs",".cjs")]
    if py:
        paths=sorted(n for n in py if test_path(n))
        reason=None
        if not paths:reason="No deterministic pytest test files"
        elif any(PurePosixPath(n).name in ("conftest.py","setup.py","setup.cfg","tox.ini") for n in names):reason="Custom Python configuration/hooks not supported"
        else:
            for n,d in blobs.items():
                if PurePosixPath(n).name.startswith("requirements") and n.endswith(".txt"):
                    lines=[x.strip() for x in d.decode().splitlines() if x.strip() and not x.strip().startswith("#")]
                    if any(not re.fullmatch(r"pytest(?:[<>=!~].+)?",x,re.I) for x in lines):reason="External Python dependencies not supported"
                elif PurePosixPath(n).name=="pyproject.toml":
                    try:
                        data=tomllib.loads(d.decode())
                        if data.get("project",{}).get("dependencies") or data.get("project",{}).get("optional-dependencies") or data.get("tool",{}).get("poetry"):
                            reason="External Python dependencies not supported"
                    except (TypeError,ValueError):reason="Invalid Python manifest"
        profiles.append({"id":"python-pytest","paths":paths,"status":"held" if reason else "supported","reason":reason})
    if js:
        paths=sorted(n for n in js if test_path(n))
        reason=None if paths else "No deterministic native Node test files"
        for n,d in blobs.items():
            if PurePosixPath(n).name=="package.json":
                try:
                    obj=json.loads(d)
                    if not isinstance(obj,dict) or any(obj.get(k) for k in ("dependencies","devDependencies","optionalDependencies","peerDependencies","workspaces")):
                        reason="External Node dependencies/workspaces not supported"
                except (TypeError,ValueError):reason="Invalid Node manifest"
        profiles.append({"id":"node-test","paths":paths,"status":"held" if reason else "supported","reason":reason})
    return profiles


def discover(grant):
    blobs,omitted=committed_blobs(grant)
    profiles=supported_profiles(blobs)
    candidates=[{"path":n,"source_sha256":digest(blobs[n])} for n in sorted(grant.candidate_paths) if n in blobs and patchable(n)]
    need(len(candidates)==len(grant.candidate_paths),"Operator patch allowlist contains absent or unsupported files")
    manifest={"repository_url":grant.repository_url,"base_commit":grant.base_commit,"candidate_branch":grant.candidate_branch,
              "sonar_project":grant.sonar_project,"snapshot":[{"path":n,"sha256":digest(blobs[n])} for n in sorted(blobs)],
              "candidate_paths":candidates,"test_profiles":profiles,"omitted_files":omitted,"test_image":grant.image_id,
              "test_permission":grant.approve_tests}
    manifest_sha=digest(canonical(manifest))
    return {"repository_url":grant.repository_url,"base_commit":grant.base_commit,"candidate_branch":grant.candidate_branch,
            "sonar_project":grant.sonar_project,"manifest_sha256":manifest_sha,"stacks":[p["id"] for p in profiles],
            "test_profiles":profiles,"candidate_paths":candidates,"snapshot_files":len(blobs),"omitted_files":omitted,
            "status":"discovered" if any(p["status"]=="supported" for p in profiles) else "held",
            "mode":"read_only","limitations":LIMITATIONS,"manifest":manifest},blobs


def candidate(manifest,blobs,target,original,replacement,source_sha):
    need(isinstance(target,str) and target in blobs and any(x["path"]==target and x["source_sha256"]==source_sha for x in manifest["candidate_paths"]),"Target/source not explicitly admitted")
    need(isinstance(original,str) and isinstance(replacement,str) and original and original!=replacement and len(original.encode())+len(replacement.encode())<=MAX_PATCH,"Invalid bounded replacement")
    data=blobs[target]; need(digest(data)==source_sha,"Stale source hash")
    text=data.decode(); need(text.count(original)==1,"Original fragment not unique")
    after=text.replace(original,replacement,1).encode()
    need(text.endswith("\n") and after.endswith(b"\n"),"Unsupported source without final newline; use a newline-terminated file")
    need(len(after)<=MAX_FILE and b"\0" not in after and not SECRET_PATTERN.search(after),"Unsafe candidate contents")
    diff="".join(difflib.unified_diff(text.splitlines(keepends=True),after.decode().splitlines(keepends=True),"a/"+target,"b/"+target))
    need(bool(diff) and len(diff.encode())<=MAX_PATCH,"Candidate patch exceeds limit")
    updated=dict(blobs);updated[target]=after
    return updated,{"target_path":target,"source_sha256":source_sha,"candidate_sha256":digest(after),"patch_sha256":digest(diff.encode()),"patch":diff,"provenance":"operator-supplied structured replacement; not AI output"}


def snapshot_digest(blobs):
    return digest(canonical([{"path":n,"sha256":digest(v)} for n,v in sorted(blobs.items())]))


def docker_env():
    keys=("PATH","SYSTEMROOT","WINDIR","HOME","USERPROFILE","APPDATA","LOCALAPPDATA","TEMP","TMP")
    return {k:v for k,v in os.environ.items() if k.upper() in keys}


_LAUNCHER = """
import base64,json,os,re,stat,sys
from pathlib import Path,PurePosixPath

def need(ok):
    if not ok:raise SystemExit(91)

work=Path('/work')
info=work.lstat()
need(os.getuid()==65534 and os.getgid()==65534 and stat.S_ISDIR(info.st_mode)
     and stat.S_IMODE(info.st_mode)==0o700 and info.st_uid==65534 and info.st_gid==65534)
status=dict((line.split(':',1)[0],line.split(':',1)[1].strip()) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
need(status.get('NoNewPrivs')=='1' and status.get('CapEff')=='0000000000000000')
mounts=[line for line in Path('/proc/self/mountinfo').read_text().splitlines() if line.split()[4]=='/']
need(len(mounts)==1 and 'ro' in mounts[0].split()[5].split(','))
routes=Path('/proc/net/route').read_text().splitlines()[1:]
need(not any(line.split()[1]=='00000000' for line in routes))
need(not Path('/var/run/docker.sock').exists())
os.umask(0o077)
source=work/'source';source.mkdir(mode=0o700)
raw=sys.stdin.buffer.read(16*1024*1024+1)
need(len(raw)<=16*1024*1024)
blobs=json.loads(raw)
need(isinstance(blobs,dict) and 1<=len(blobs)<=512)
total=0; seen=set()
for name,encoded in blobs.items():
    p=PurePosixPath(name)
    need(isinstance(name,str) and len(name)<=240 and str(p)==name and not p.is_absolute()
         and all(re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}',part) and not part.endswith('.') for part in p.parts)
         and not any(part.lower() in ('node_modules','vendor','dist','build','coverage','__pycache__') for part in p.parts))
    need(name.casefold() not in seen);seen.add(name.casefold())
    data=base64.b64decode(encoded,validate=True); total+=len(data)
    need(len(data)<=256*1024 and total<=8*1024*1024)
    dest=source.joinpath(*p.parts);dest.parent.mkdir(parents=True,exist_ok=True)
    with dest.open('xb') as f:f.write(data)
profile=sys.argv[1];paths=sys.argv[2:]
need(1<=len(paths)<=100 and all(p in blobs for p in paths))
if profile=='python-pytest':
    executable='/usr/local/bin/python';args=['-B','-m','pytest','-q','--color=no','-c','/dev/null','-p','no:cacheprovider','--noconftest',*paths]
elif profile=='node-test':
    executable='/usr/local/bin/node';args=['--test','--test-reporter=tap',*paths]
else:raise SystemExit(91)
os.chdir(source)
os.execv(executable,[executable,*args])
"""


def standardized_pass_count(profile,text):
    """Count only a final standard framework summary, never arbitrary logs."""
    lines=[line.strip() for line in text.splitlines() if line.strip()]
    if not lines:return 0
    if profile=="python-pytest":
        match=re.fullmatch(r"([1-9][0-9]*) passed(?:, [0-9]+ (?:skipped|xfailed|xpassed|warnings?))* in [0-9]+(?:[.][0-9]+)?s",lines[-1])
        return int(match.group(1)) if match else 0
    if profile=="node-test" and len(lines)>=8:
        final=lines[-8:]
        keys=("tests","suites","pass","fail","cancelled","skipped","todo")
        values=[]
        for key,line in zip(keys,final):
            match=re.fullmatch(r"# "+key+r" ([0-9]+)",line)
            if not match:return 0
            values.append(int(match.group(1)))
        tests,_,passed,failed,cancelled,skipped,todo=values
        if (not re.fullmatch(r"# duration_ms [0-9]+(?:[.][0-9]+)?",final[-1]) or failed or cancelled
                or tests!=passed+failed+cancelled+skipped+todo):
            return 0
        return passed
    return 0


# Explicit runtime environment keys from the reviewed Python/Node image and fixed
# runner settings. An image with any extra environment (including tokens or
# proxy settings) is held, never inherited into repository tests.
SAFE_TEST_ENV = frozenset({
    "PATH", "LANG", "LANGUAGE", "LC_ALL", "GPG_KEY", "PYTHON_VERSION", "PYTHON_SHA256",
    "PYTHON_PIP_VERSION", "PYTHON_SETUPTOOLS_VERSION", "PYTHON_GET_PIP_URL", "PYTHON_GET_PIP_SHA256",
    "OMEGA_TELEMETRY", "DO_NOT_TRACK", "OTEL_SDK_DISABLED", "OMEGA_NO_UPDATE_CHECK", "OMEGA_TRACE_EXPORT_MODE",
    "HOME", "TMPDIR", "PYTHONDONTWRITEBYTECODE", "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "PYTHONPATH",
})


class GenericDockerRunner:
    """No host mounts; only explicit fixed test profiles in a pinned local image."""
    def __init__(self,image):
        need(isinstance(image,str) and re.fullmatch(r"sha256:[a-f0-9]{64}",image),"Pinned test image unavailable")
        self.image=image

    def command(self,args,timeout=45):
        return subprocess.run(["docker",*args],stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout,check=False,env=docker_env())

    def preflight(self):
        context=self.command(["context","inspect","--format","{{.Endpoints.docker.Host}}"])
        need(context.returncode==0 and context.stdout.decode().strip() in ("npipe:////./pipe/dockerDesktopLinuxEngine","npipe:////./pipe/docker_engine","unix:///var/run/docker.sock"),"Only a trusted local Docker daemon is supported")
        r=self.command(["image","inspect",self.image,"--format","{{.Id}} {{.Os}}"])
        need(r.returncode==0 and r.stdout.decode().strip()==self.image+" linux","Pinned Linux image unavailable")

    def run(self,profile,blobs):
        self.preflight()
        paths=profile["paths"]
        need(profile["status"]=="supported" and 1<=len(paths)<=100 and all(n in blobs and test_path(n) for n in paths),"Unsupported bounded test profile")
        need(profile["id"] in ("python-pytest","node-test"),"Unsupported test profile")
        need(1<=len(blobs)<=MAX_FILES and sum(len(v) for v in blobs.values())<=MAX_BYTES and all(len(v)<=MAX_FILE for v in blobs.values()),"Snapshot exceeds limit")
        body=canonical({str(safe_path(n)):base64.b64encode(v).decode("ascii") for n,v in blobs.items()})
        need(len(body)<=16*1024*1024,"Snapshot frame exceeds limit")
        name="nightops-generic-"+uuid.uuid4().hex
        started=time.monotonic(); timed_out=False; exit_code=None; cleaned=False; output=bytearray()
        private="rw,nosuid,nodev,noexec,size=64m,mode=0700,uid=65534,gid=65534"
        entry="/usr/local/bin/python";cmd=["-B","-c",_LAUNCHER,profile["id"],*paths]
        create=["create","--name",name,"--label","org.nightops.generic="+name,"--pull","never","-i",
                "--network","none","--read-only","--cap-drop","ALL","--security-opt","no-new-privileges=true",
                "--user","65534:65534","--memory","512m","--cpus","1","--pids-limit","64",
                "--tmpfs","/work:"+private,"--env","HOME=/work","--env","TMPDIR=/work",
                "--env","PYTHONDONTWRITEBYTECODE=1","--env","PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
                "--env","PYTHONPATH=/work/source:/work/source/src:/work/source/backend",
                "--log-driver","none","--entrypoint",entry,self.image,*cmd]
        process=None; reader=None; writer=None; failed=None
        try:
            r=self.command(create);need(r.returncode==0,"Test container creation unavailable")
            raw=self.command(["inspect",name]); need(raw.returncode==0,"Test sandbox inspect unavailable")
            row=json.loads(raw.stdout)[0];host=row["HostConfig"];config=row["Config"]
            need(row["Image"]==self.image and host["NetworkMode"]=="none" and host["ReadonlyRootfs"] is True
                 and host["Privileged"] is False and not host.get("CapAdd") and not host.get("Devices")
                 and not host.get("DeviceRequests") and "ALL" in host.get("CapDrop",[])
                 and any(v in ("no-new-privileges:true","no-new-privileges=true") for v in host.get("SecurityOpt",[]))
                 and config["User"]=="65534:65534" and config["Entrypoint"]==[entry] and config["Cmd"]==cmd
                 and all(x.split("=",1)[0] in SAFE_TEST_ENV for x in config.get("Env",[]))
                 and 0<host["Memory"]<=512*1024*1024 and 0<host["PidsLimit"]<=64
                 and 0<host["NanoCpus"]<=1000000000 and host.get("PidMode")!="host" and host.get("IpcMode")!="host"
                 and not host.get("Binds") and not host.get("PortBindings")
                 and all(m["Type"]=="tmpfs" and m["Destination"]=="/work" for m in row.get("Mounts",[]))
                 and host.get("Tmpfs")=={"/work":private},"Test container confinement could not be established")
            process=subprocess.Popen(["docker","start","-ai",name],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,stdin=subprocess.PIPE,env=docker_env())
            def drain():
                while True:
                    chunk=process.stdout.read(4096)
                    if not chunk:return
                    if len(output)<65536:output.extend(chunk[:65536-len(output)])
            def feed():
                try:process.stdin.write(body);process.stdin.close()
                except (OSError,ValueError):pass
            reader=threading.Thread(target=drain,daemon=True);reader.start()
            writer=threading.Thread(target=feed,daemon=True);writer.start()
            try:exit_code=process.wait(timeout=120)
            except subprocess.TimeoutExpired:timed_out=True
        except (OSError,ValueError,TypeError,KeyError,subprocess.TimeoutExpired):
            failed="Test sandbox unavailable or invalid"
        finally:
            try:
                tag=self.command(["inspect","--format","{{index .Config.Labels \"org.nightops.generic\"}}",name])
                if tag.returncode==0 and tag.stdout.decode().strip()==name:
                    cleaned=self.command(["rm","-f",name]).returncode==0
                elif _container_absent(tag,name):cleaned=True
            except (OSError,subprocess.TimeoutExpired):cleaned=False
            if process is not None and process.poll() is None:
                process.kill()
                try:process.wait(timeout=10)
                except subprocess.TimeoutExpired:cleaned=False
            for thread in (reader,writer):
                if thread:thread.join(2)
        text=bytes(output).decode("utf-8",errors="replace")
        passed=standardized_pass_count(profile["id"],text)
        ok=exit_code==0 and not timed_out and cleaned and passed>0 and not failed and all(t is None or not t.is_alive() for t in (reader,writer))
        return {"profile":profile["id"],"status":"passed" if ok else "failed","passed_count":passed,"exit_code":exit_code,"timed_out":timed_out,"cleanup_ok":cleaned,"duration_seconds":round(time.monotonic()-started,3),"snapshot_sha256":snapshot_digest(blobs),"image_id":self.image,"network":"none","root_readonly":True,"uid":65534,"no_host_mounts":True,"diagnostic":failed}

def binding(grant,github,sonar):
    need(grant.sonar_project is not None,"Explicit Sonar project required")
    name=repo_name(grant.repository_url)
    repo=github.get_json("/repos/"+name)
    ref=github.get_json("/repos/"+name+"/git/ref/heads/main")
    need(repo.get("full_name","").casefold()==name.casefold() and repo.get("default_branch")=="main"
         and ref.get("ref")=="refs/heads/main" and ref.get("object",{}).get("sha")==grant.base_commit,"GitHub repository/main binding mismatch")
    # SonarCloud's navigation API exposes the project's actual ALM URL.
    # This is a read-only internal Cloud endpoint; schema/access changes hold.
    def bound_project():
        value=sonar.get_json("/api/navigation/component",{"component":grant.sonar_project})
        alm=value.get("alm")
        need(value.get("key")==grant.sonar_project and isinstance(alm,dict) and alm.get("key")=="github"
             and isinstance(alm.get("url"),str) and alm["url"].casefold()==grant.repository_url.casefold(),
             "SonarCloud project repository binding unavailable or mismatched")
    bound_project()
    analysis=sonar.get_json("/api/project_analyses/search",{"project":grant.sonar_project,"branch":"main","ps":1})
    rows=analysis.get("analyses")
    need(isinstance(rows,list) and len(rows)==1 and rows[0].get("revision")==grant.base_commit,"Sonar analysis is missing or stale")
    bound_project()
    again=github.get_json("/repos/"+name+"/git/ref/heads/main")
    need(again.get("object",{}).get("sha")==grant.base_commit,"GitHub main changed during binding")
    return {"status":"verified","repository_url":grant.repository_url,"base_commit":grant.base_commit,"sonar_project":grant.sonar_project,"analysis_revision":grant.base_commit,"permission":"read_only","checked_utc":utc()}



def verify_remote_candidate(grant, receipt, number, head_sha, github, sonar):
    """Optional exact PR verification for compatible repositories.

    Uses same strict NightOps PR gate contract, so missing workflows, forks,
    stale refs, absent analysis or unauthenticated reads cannot pass.
    """
    need(type(number) is int and number>0 and isinstance(head_sha,str) and SHA.fullmatch(head_sha),"Exact approved PR/head required")
    target=receipt.get("target_path")
    need(target in grant.candidate_paths and isinstance(receipt.get("candidate_sha256"),str)
         and DIGEST.fullmatch(receipt["candidate_sha256"]),"Exact verified candidate receipt required")
    binding(grant,github,sonar)
    path="/repos/"+repo_name(grant.repository_url)
    def tree(sha):
        value=github.get_json(path+"/git/trees/"+sha,{"recursive":1})
        rows=value.get("tree")
        need(value.get("truncated") is False and isinstance(rows,list) and len(rows)<=2048,"Remote tree incomplete or exceeds bound")
        result={}
        for row in rows:
            if row.get("type")=="tree":continue
            name=row.get("path")
            need(isinstance(name,str) and len(name)<=240 and name not in result
                 and row.get("mode") in ("100644","100755") and row.get("type")=="blob"
                 and isinstance(row.get("sha"),str) and SHA.fullmatch(row["sha"]),"Unsupported remote tree entry")
            result[name]=(row["mode"],row["sha"])
        return result
    old,new=tree(grant.base_commit),tree(head_sha)
    changed={name for name in old.keys()|new.keys() if old.get(name)!=new.get(name)}
    need(changed=={target} and target in old and target in new and old[target][0]==new[target][0],"Remote PR includes changes beyond approved candidate")
    blob=github.get_json(path+"/git/blobs/"+new[target][1])
    need(blob.get("encoding")=="base64" and isinstance(blob.get("content"),str) and len(blob["content"])<=MAX_FILE*2,"Remote candidate blob unavailable")
    try:data=base64.b64decode("".join(blob["content"].splitlines()),validate=True)
    except ValueError:raise AdmissionError("Invalid remote candidate blob") from None
    need(digest(data)==receipt["candidate_sha256"],"Remote candidate bytes differ from tested candidate")
    expected=ExpectedPR(repo_name(grant.repository_url),number,grant.base_commit,head_sha,grant.candidate_branch,grant.sonar_project)
    proof=verify_pr_gate(github,sonar,expected)
    need(proof.get("status")=="verified" and proof.get("head_sha")==head_sha and proof.get("base_sha")==grant.base_commit,"Exact independent PR gate not verified")
    # Re-read the candidate tree to prevent a stale remote proof.
    need(tree(head_sha)==new,"Remote tree changed during verification")
    return {**proof,"candidate_patch_sha256":receipt["patch_sha256"],"candidate_source_sha256":receipt["candidate_sha256"],"merge_performed":False}
