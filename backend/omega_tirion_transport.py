"""Durable Omega -> guarded Tirion proposal transport.

Production uses the same free-tier ledger as Omega planning/review. Refused or
uncertain executions never replay. No live route is enabled merely by importing.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import time
from contextlib import closing

from tirion_container_boundary import BoundaryRefusal, DockerTirionBoundary, FramedProcess, digest, TIRION_RESERVATION
from tirion_worker import WorkerDisabledError
from tirion_proposal import parse_response
from omega_reviewer import _check_values

TARGET='backend/shift.html'
RULE='css:S4649'
ISSUE='AaKJr6N0mly3cZBwKoJb'
FRAGMENT='em{font-family:Georgia;color:#bcdbff}'


def is_admitted_html(issue):
    return (isinstance(issue,dict) and issue.get('key')==ISSUE and issue.get('rule')==RULE
            and issue.get('file')==TARGET and issue.get('line')==4)


def make_dispatch(request, *, base_commit, source_sha256, plan_run_id, plan_sha256, timeout):
    if (not isinstance(request,dict) or not re.fullmatch('[0-9a-f]{32}',request.get('execution_id',''))
            or not re.fullmatch('[0-9a-f]{40}',base_commit)
            or not re.fullmatch('[0-9a-f]{64}',source_sha256)
            or not re.fullmatch('[0-9a-f]{32}',plan_run_id) or not re.fullmatch('[0-9a-f]{64}',plan_sha256)
            or type(timeout) is not int or not 1<=timeout<=180):
        raise BoundaryRefusal('Invalid dispatch identity')
    prompt=request.get('prompt')
    if not isinstance(prompt,str) or len(prompt.encode())>16000:
        raise BoundaryRefusal('Invalid prompt')
    try:
        data=json.loads(prompt.split('\n',1)[1])
        if (not is_admitted_html(data.get('sonar_issue')) or data.get('target_file')!=TARGET
                or data.get('source_sha256')!=source_sha256
                or data.get('task',{}).get('issue_id')!=ISSUE
                or data.get('source')!=FRAGMENT or data.get('rejected_history')):
            raise ValueError()
        _check_values(data)
    except (KeyError,ValueError,IndexError,TypeError):
        raise BoundaryRefusal('Finding, source or policy mismatch') from None
    admission={'execution_id':request['execution_id'],'base_commit':base_commit,'target':TARGET,
               'source_sha256':source_sha256,'issue_id':ISSUE,'mode':'live',
               'plan_run_id':plan_run_id,'plan_sha256':plan_sha256}
    return dict(admission,prompt=prompt,timeout=timeout),dict(admission,prompt_sha256=digest(prompt))


def valid_html_replacement(proposal,source):
    """Only one font fallback may change; no executable HTML or unrelated edits."""
    original=proposal['original_text'];replacement=proposal['replacement_text']
    candidate=source.replace(original,replacement,1)
    # Allow whitespace formatting of the comma only, not unrelated modifications.
    expected=(source.replace('font-family:Georgia;', 'font-family:Georgia, serif;',1),
              source.replace('font-family:Georgia;', 'font-family:Georgia,serif;',1))
    return (source.count('font-family:Georgia;')==1 and candidate in expected)


class OmegaTirionTransport:
    def __init__(self,directory,base_commit,source_sha256,budget,*,plan_run_id,plan_sha256,boundary=None):
        self.directory=Path(directory).resolve(strict=True)
        self.base_commit=base_commit;self.source_sha256=source_sha256;self.budget=budget
        self.plan_run_id=plan_run_id;self.plan_sha256=plan_sha256
        self.database=self.directory/'tirion_dispatch.sqlite'
        self._lock=threading.Lock();self._active={}
        if boundary is None:
            if os.getenv('NIGHTOPS_TIRION_LIVE_APPROVED')!='1' or not os.getenv('GROQ_API_KEY'):
                raise WorkerDisabledError('Guarded Tirion live execution requires explicit approval')
            boundary=DockerTirionBoundary(os.getenv('NIGHTOPS_TIRION_IMAGE_ID',''),budget,os.environ['GROQ_API_KEY'])
        self.boundary=boundary
        self.node=shutil.which('node')
        if not self.node or not Path(self.node).is_absolute():
            raise WorkerDisabledError('Trusted Node executable unavailable')
        with closing(sqlite3.connect(self.database)) as db,db:
            db.execute('CREATE TABLE IF NOT EXISTS dispatches (execution_id TEXT PRIMARY KEY, issue_id TEXT UNIQUE NOT NULL, admission TEXT NOT NULL, status TEXT NOT NULL, receipt TEXT)')

    def prepare_source(self, task, source):
        if not is_admitted_html(json.loads(task.sonar_issue_json)) or source.count(FRAGMENT)!=1:
            raise WorkerDisabledError('Pinned HTML declaration does not match the admitted finding')
        return FRAGMENT

    def _claim(self,admission):
        with closing(sqlite3.connect(self.database,timeout=15,isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                db.execute('INSERT INTO dispatches VALUES (?,?,?,?,NULL)',(admission['execution_id'],admission['issue_id'],json.dumps(admission,sort_keys=True),'pending'))
                db.commit()
            except sqlite3.IntegrityError:
                db.rollback()
                raise WorkerDisabledError('Previous dispatch requires reconciliation; no replay') from None

    def bind_patch(self,execution_id,patch_digest,candidate_digest):
        if not re.fullmatch('[0-9a-f]{64}',patch_digest) or not re.fullmatch('[0-9a-f]{64}',candidate_digest):
            raise WorkerDisabledError('Invalid candidate/patch digest')
        with closing(sqlite3.connect(self.database,timeout=15,isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("SELECT receipt FROM dispatches WHERE execution_id=? AND status='completed'",(execution_id,)).fetchone()
            if row is None:
                db.rollback()
                raise WorkerDisabledError('Delegation receipt missing')
            receipt=json.loads(row[0])
            if receipt.get('patch_sha256') is not None:
                db.rollback()
                raise WorkerDisabledError('Patch receipt already bound')
            receipt.update(patch_sha256=patch_digest,candidate_sha256=candidate_digest)
            db.execute('UPDATE dispatches SET receipt=? WHERE execution_id=?',(json.dumps(receipt,sort_keys=True),execution_id))
            db.commit()

    def cancel(self,execution_id):
        with self._lock:
            event=self._active.get(execution_id)
            if event:event.set()
        self.boundary.cleanup(execution_id)

    def diagnostics(self,execution_id):
        with closing(sqlite3.connect(self.database)) as db:
            row=db.execute('SELECT status,receipt FROM dispatches WHERE execution_id=?',(execution_id,)).fetchone()
        if not row:return None
        return {'status':row[0],'receipt':json.loads(row[1]) if row[1] else None}

    def propose(self,request,*,timeout,cancellation_event):
        try:
            dispatch,admission=make_dispatch(request,base_commit=self.base_commit,
                source_sha256=self.source_sha256,plan_run_id=self.plan_run_id,plan_sha256=self.plan_sha256,timeout=timeout)
            if cancellation_event.is_set():raise BoundaryRefusal('Cancelled')
            # No reservation or persistent dispatch before actual sandbox preflight.
            self.boundary.preflight()
            self._claim(admission)
            eid=dispatch['execution_id'];deadline=time.monotonic()+timeout
            with self._lock:self._active[eid]=cancellation_event
            process=None
            try:
                script=Path(__file__).with_name('omega_tirion_supervision.mjs')
                # The SDK encrypts its session store using a durable per-home key.
                # Use the already trusted private execution directory, not global
                # user home or a read-only root. Never inherit an operator key.
                home=self.directory/'omega-home'
                home.mkdir(mode=0o700,exist_ok=True)
                if home.is_symlink() or home.resolve(strict=True).parent!=self.directory:
                    raise BoundaryRefusal('Private Omega home unavailable')
                process=FramedProcess([self.node,str(script),str(self.directory/'omega_sessions.json')],omega_home=home)
                process.send({'request':dispatch})
                ready=process.receive(deadline,cancellation_event)
                if (ready.get('kind')!='run_request' or ready.get('execution_id')!=eid
                        or ready.get('prompt_sha256')!=admission['prompt_sha256']
                        or ready.get('command')!='tirion'):
                    raise BoundaryRefusal('Omega dispatch receipt mismatch')
                result=self.boundary.run(dispatch,deadline,cancellation_event)
                process.send({'kind':'run_result','result':result})
                frame=process.receive(deadline,cancellation_event)
                receipt=frame.get('receipt',{})
                output=receipt.get('output')
                if (frame.get('kind')!='receipt' or receipt.get('protocol')!='nightops.omega-tirion.receipt/v1'
                        or receipt.get('admission')!=admission or receipt.get('status')!='succeeded'
                        or receipt.get('sandbox_mode')!='nightops-docker-none'
                        or not receipt.get('omega_session_id') or not isinstance(output,str)
                        or len(output.encode())>65536 or receipt.get('output_sha256')!=digest(output)
                        or process.finish(deadline)!=0):
                    raise BoundaryRefusal('Omega/Tirion receipt unavailable or invalid')
                # Validate the candidate independently before returning to the executor.
                proposal=parse_response(output.encode(),TARGET,self.source_sha256,FRAGMENT)
                if not valid_html_replacement(proposal,FRAGMENT):
                    raise BoundaryRefusal('Tirion candidate changes outside admitted CSS declaration')
                safe={k:v for k,v in receipt.items() if k!='output'}
                safe['replacement_sha256']=digest(proposal['replacement_text'])
                safe['provider_reserved_tokens']=TIRION_RESERVATION
                with closing(sqlite3.connect(self.database)) as db,db:
                    changed=db.execute("UPDATE dispatches SET status='completed',receipt=? WHERE execution_id=? AND status='pending'",
                                       (json.dumps(safe,sort_keys=True),eid)).rowcount
                    if changed!=1:raise BoundaryRefusal('Dispatch state lost')
                return output.encode()
            finally:
                if process is not None:process.close()
                self.boundary.cleanup(eid)
                with self._lock:self._active.pop(eid,None)
        except (BoundaryRefusal,ValueError,OSError,sqlite3.Error) as exc:
            # Unknown provider/dispatch outcomes remain pending and cannot replay.
            raise WorkerDisabledError('Guarded Omega/Tirion dispatch refused or requires reconciliation') from None


def read_delegation(directory, execution_id):
    path=Path(directory)/'tirion_dispatch.sqlite'
    if not path.is_file() or path.is_symlink() or not isinstance(execution_id,str):
        return None
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            row=db.execute('SELECT status,receipt FROM dispatches WHERE execution_id=?',(execution_id,)).fetchone()
        if row is None:return None
        return {'status': row[0], 'receipt': json.loads(row[1]) if row[1] else None}
    except (sqlite3.Error,ValueError,OSError):
        return None
