"""Explicit operator-only import of a public GitHub main revision.

No automatic remote import through API, no checkout, no credentials, no hooks.
Only exact approved user-provided URI and SHA. Emits a local grant for operator
review; does not install dependencies, run tests, or publish anything.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import uuid

try:
    from .generic_repository import Grant, AdmissionError, need, repo_name, SHA, digest
    from .repair_workspace import _git, _validate_local_object_store
except ImportError:
    from generic_repository import Grant, AdmissionError, need, repo_name, SHA, digest
    from repair_workspace import _git, _validate_local_object_store


def import_public(url,base,root,confirmed):
    name=repo_name(url)
    need(confirmed is True and isinstance(base,str) and SHA.fullmatch(base),"Explicit exact public import approval and SHA required")
    root=Path(root)
    need(root.is_absolute() and root.is_dir() and not root.is_symlink(),"Configure an explicit trusted external import root")
    root=root.resolve(strict=True)
    dest=root/("repo-"+digest(url.encode())[:12]+"-"+base[:12]+"-"+uuid.uuid4().hex[:8])
    need(not dest.exists(),"Import target already exists")
    allowed={"PATH","SYSTEMROOT","WINDIR","TEMP","TMP"}
    env={k:v for k,v in os.environ.items() if k.upper() in allowed}
    env.update(GIT_TERMINAL_PROMPT="0",GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_GLOBAL=os.devnull,GIT_NO_LAZY_FETCH="1")
    args=["git","-c","credential.helper=","-c","http.followRedirects=false","-c","core.hooksPath="+os.devnull,
          "-c","protocol.file.allow=never","-c","protocol.ext.allow=never","clone","--no-checkout","--depth","1","--single-branch",
          "--branch","main","--no-tags",url+".git",str(dest)]
    try:
        result=subprocess.run(args,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=120,check=False)
    except (OSError,subprocess.TimeoutExpired):
        raise AdmissionError("Public import interrupted; partial directory preserved, do not replay automatically") from None
    need(result.returncode==0,"Public import unavailable; partial directory preserved")
    _validate_local_object_store(dest)
    need(_git(dest,"rev-parse","HEAD").decode().strip()==base,"Remote main differs from exact approved revision; imported data held")
    return dest


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repository-url",required=True);p.add_argument("--base-commit",required=True)
    p.add_argument("--candidate-branch",required=True);p.add_argument("--sonar-project")
    p.add_argument("--candidate-path",action="append",default=[]);p.add_argument("--image-id")
    p.add_argument("--approve-tests",action="store_true");p.add_argument("--approve-public-import",action="store_true")
    args=p.parse_args()
    try:
        dest=import_public(args.repository_url,args.base_commit,os.getenv("NIGHTOPS_GENERIC_IMPORT_ROOT",""),args.approve_public_import)
        config={"repository_url":args.repository_url,"checkout":str(dest),"base_commit":args.base_commit,"candidate_branch":args.candidate_branch,
            "sonar_project":args.sonar_project,"candidate_paths":args.candidate_path,"approve_tests":args.approve_tests,"image_id":args.image_id}
        Grant.from_config(config)
        print(json.dumps([config],indent=2))
    except Exception as exc:
        print(json.dumps({"status":"held","reason":str(exc) if isinstance(exc,AdmissionError) else "Import unavailable or requires reconciliation"}))
        return 1
    return 0


if __name__=="__main__":
    raise SystemExit(main())
