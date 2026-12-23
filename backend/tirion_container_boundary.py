"""No-network Docker boundary and host-side one-call provider gateway.

The caller must use the existing shared FreeTierDemoBudget. No model credential
is passed to a container or the Omega Node process; there is no direct egress.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid

import httpx

MODEL = 'openai/gpt-oss-20b'
ENDPOINT = 'https://api.groq.com/openai/v1/chat/completions'
IMAGE_LABEL = 'org.nightops.tirion.archive-sha256'
ARCHIVE_SHA = '1f6485f557e6669a2d766d57c0500490cc8fe2ecbd40a606ba7b7773d5b0529e'
MAX_FRAME = 131072
MAX_RESULT = 65536


class BoundaryRefusal(RuntimeError):
    pass


def process_environment():
    # Only OS process-discovery variables; no provider, proxy, Git or Sonar values.
    names = ('PATH','SystemRoot','WINDIR','COMSPEC','PATHEXT','TEMP','TMP','HOME','USERPROFILE','LOCALAPPDATA','APPDATA')
    return {key:os.environ[key] for key in names if key in os.environ}


def digest(data):
    return hashlib.sha256(data.encode('utf-8') if isinstance(data,str) else data).hexdigest()


class FramedProcess:
    """Bound both streams and command lifetime; leave no raw stderr in reports."""
    def __init__(self, args, *, cwd=None, omega_home=None):
        env = process_environment()
        if omega_home is not None:
            if not omega_home.is_absolute() or omega_home.is_symlink() or not omega_home.is_dir():
                raise BoundaryRefusal("Private Omega home unavailable")
            env.update(OMEGA_HOME=str(omega_home), OMEGA_TELEMETRY="0", OTEL_SDK_DISABLED="true",
                       DO_NOT_TRACK="1", OMEGA_NO_UPDATE_CHECK="1", OMEGA_TRACE_EXPORT_MODE="off")
        self.proc = subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                     cwd=cwd,env=env,shell=False)
        self.frames = queue.Queue(maxsize=4)
        self.overflow = threading.Event()

        def read():
            try:
                while True:
                    line=self.proc.stdout.readline(MAX_FRAME+1)
                    if not line:
                        break
                    if len(line)>MAX_FRAME:
                        self.overflow.set()
                        break
                    try:
                        self.frames.put(line,timeout=1)
                    except queue.Full:
                        self.overflow.set()
                        break
            except OSError:
                self.overflow.set()
            finally:
                try:
                    self.frames.put_nowait(None)
                except queue.Full:
                    self.overflow.set()

        def stderr():
            seen=0
            try:
                while True:
                    chunk=self.proc.stderr.read(4096)
                    if not chunk:return
                    seen+=len(chunk)
                    if seen>MAX_FRAME:self.overflow.set()
            except OSError:
                self.overflow.set()

        threading.Thread(target=read,daemon=True).start()
        threading.Thread(target=stderr,daemon=True).start()

    def send(self, data):
        payload=json.dumps(data,separators=(',',':'),ensure_ascii=True).encode()+b'\n'
        if len(payload)>MAX_FRAME or self.overflow.is_set():
            raise BoundaryRefusal('Frame limit exceeded')
        try:
            self.proc.stdin.write(payload)
            self.proc.stdin.flush()
        except OSError:
            raise BoundaryRefusal('Process input unavailable') from None

    def receive(self, deadline, cancel):
        while not cancel.is_set() and time.monotonic()<deadline and not self.overflow.is_set():
            try:
                value=self.frames.get(timeout=.1)
            except queue.Empty:
                continue
            if value is None:
                raise BoundaryRefusal('Process exited without receipt')
            try:
                parsed=json.loads(value)
                if not isinstance(parsed,dict):raise ValueError()
                return parsed
            except (ValueError,UnicodeError):
                raise BoundaryRefusal('Invalid process frame') from None
        raise BoundaryRefusal('Process cancelled, timed out or exceeded output bound')

    def finish(self, deadline):
        try:
            return self.proc.wait(timeout=max(.1,deadline-time.monotonic()))
        except subprocess.TimeoutExpired:
            raise BoundaryRefusal('Process did not exit') from None

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        try:self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:pass
        for stream in (self.proc.stdin,self.proc.stdout,self.proc.stderr):
            try:stream.close()
            except OSError:pass


PRIVATE_WORKSPACE = '/nightops-work'
PRIVATE_TMPFS = 'rw,nosuid,nodev,noexec,size=128m,mode=0700,uid=65534,gid=65534'


def docker_create_args(docker, image, execution_id):
    if not re.fullmatch(r'sha256:[0-9a-f]{64}',image) or not re.fullmatch(r'[0-9a-f]{32}',execution_id):
        raise BoundaryRefusal('Invalid immutable image or execution ID')
    return [docker,'create','--name','nightops-tirion-'+execution_id,'--label','org.nightops.execution='+execution_id,
            '--network','none','--read-only','--cap-drop','ALL','--security-opt','no-new-privileges=true',
            '--pids-limit','48','--memory','768m','--cpus','1','--user','65534:65534',
            '--tmpfs',PRIVATE_WORKSPACE+':'+PRIVATE_TMPFS,'--init','-i',image]


def validate_container(inspect, image, execution_id):
    host=inspect.get('HostConfig',{}); config=inspect.get('Config',{})
    if (inspect.get('Image')!=image or (config.get('Labels') or {}).get('org.nightops.execution')!=execution_id
            or host.get('NetworkMode')!='none' or host.get('ReadonlyRootfs') is not True
            or host.get('Privileged') is not False or host.get('Binds') or host.get('CapAdd')
            or 'ALL' not in (host.get('CapDrop') or []) or host.get('PidMode')=='host'
            or host.get('IpcMode')=='host' or host.get('Devices') or host.get('DeviceRequests')
            or config.get('User')!='65534:65534'
            or not any(x in ('no-new-privileges:true','no-new-privileges=true')
                       for x in (host.get('SecurityOpt') or []))
            or not 0 < host.get('PidsLimit',0) <=48 or not 0 < host.get('Memory',0) <=768*1024*1024
            or not 0 < host.get('NanoCpus',0) <=1_000_000_000
            or (host.get('Tmpfs') or {}) != {PRIVATE_WORKSPACE:PRIVATE_TMPFS}
            or any(x.get('Type')!='tmpfs' or x.get('Destination')!=PRIVATE_WORKSPACE for x in inspect.get('Mounts',[]))
            or any(x.split('=',1)[0] in ('GROQ_API_KEY','OPENAI_API_KEY','GITHUB_TOKEN','SONAR_TOKEN')
                   for x in (config.get('Env') or []))):
        raise BoundaryRefusal('Docker inspect did not establish required boundary')


TIRION_RESERVATION = 24576


def validate_provider_request(data, limit):
    if not isinstance(data,dict) or data.get('model')!=MODEL or data.get('tools') or data.get('tool_choice') not in (None,'none'):
        raise BoundaryRefusal('Unexpected model or tools')
    # Reject any fields enabling external tools, URLs or other API features.
    allowed={'model','messages','stream','stream_options','temperature','top_p','max_tokens',
             'max_completion_tokens','response_format','reasoning_effort','tool_choice','tools',
             'frequency_penalty','presence_penalty','seed','n','stop','parallel_tool_calls'}
    if set(data)-allowed or data.get('n',1)!=1 or data.get('parallel_tool_calls') is True:
        raise BoundaryRefusal('Unexpected provider options')
    if not isinstance(data.get('messages'),list) or not data['messages']:
        raise BoundaryRefusal('Unexpected provider messages')
    for message in data['messages']:
        if (not isinstance(message,dict) or message.get('role') not in ('system','developer','user','assistant')
                or not isinstance(message.get('content'),str) or set(message)-{'role','content','name'}):
            raise BoundaryRefusal('Unexpected model message')
    maximum=data.get('max_completion_tokens',data.get('max_tokens',1024))
    if ('max_completion_tokens' in data and 'max_tokens' in data) or type(maximum) is not int or not 1<=maximum<=1024:
        raise BoundaryRefusal('Output budget refused')
    # Bytes are a conservative upper bound for token reservation. No optimistic
    # token guess may bypass the already constrained shared free-tier ledger.
    if len(json.dumps(data,separators=(',',':')).encode())+maximum>limit:
        raise BoundaryRefusal('Input/output exceeds shared per-call reservation')
    if type(data.get('stream',False)) is not bool:
        raise BoundaryRefusal('Invalid streaming option')
    result=dict(data)
    if result.get('stream'):
        result['stream_options']={'include_usage':True}
    return result


def reported_usage(content, streaming):
    try:
        if streaming:
            usage=None
            for line in content.decode().splitlines():
                if line.startswith('data: ') and line[6:]!='[DONE]':
                    item=json.loads(line[6:])
                    usage=item.get('usage') or usage
        else:
            usage=json.loads(content).get('usage')
        if not isinstance(usage,dict):return None
        result={'inputTokens':usage['prompt_tokens'],'outputTokens':usage['completion_tokens']}
        if (any(type(v) is not int or v<0 for v in result.values()) or
                usage.get('total_tokens')!=sum(result.values())):return None
        return result
    except (KeyError,ValueError,TypeError,UnicodeError):return None


class OneCallGateway:
    def __init__(self,budget,api_key,*,client_factory=httpx.Client):
        self.budget=budget;self.api_key=api_key;self.client_factory=client_factory;self.attempted=False

    def forward(self,body,deadline,cancel):
        if self.attempted or cancel.is_set() or time.monotonic()>=deadline:
            raise BoundaryRefusal('Provider request unavailable or duplicate')
        request=validate_provider_request(body,TIRION_RESERVATION)
        # Validate final payload too (stream_options normalization may add bytes).
        validate_provider_request(request,TIRION_RESERVATION)
        self.attempted=True
        day=self.budget.reserve_tirion()
        if day is None:raise BoundaryRefusal('Shared free-tier budget unavailable')
        usage=None
        try:
            timeout=max(.1,min(30,deadline-time.monotonic()))
            with self.client_factory(timeout=timeout,follow_redirects=False,trust_env=False) as client:
                with client.stream('POST',ENDPOINT,json=request,headers={'Authorization':'Bearer '+self.api_key}) as response:
                    if response.status_code==429:self.budget.note_provider_error('rate_limited')
                    if response.status_code!=200:raise BoundaryRefusal('Provider refused or unavailable')
                    expected='text/event-stream' if request.get('stream') else 'application/json'
                    if response.headers.get('Content-Type','').split(';')[0].strip()!=expected:
                        raise BoundaryRefusal('Unexpected provider format')
                    data=bytearray()
                    for chunk in response.iter_bytes():
                        if cancel.is_set() or time.monotonic()>=deadline or len(data)+len(chunk)>MAX_RESULT:
                            raise BoundaryRefusal('Provider response exceeded boundary')
                        data.extend(chunk)
                    usage=reported_usage(bytes(data),request.get('stream',False))
                    if usage is None:raise BoundaryRefusal('Provider usage receipt missing')
            reserved_day=day
            day=None
            recorded=self.budget.record_tirion(reserved_day,usage)
            if recorded is None:raise BoundaryRefusal('Provider usage could not be reconciled')
            return {'kind':'provider_response','status':200,'content_type':expected,
                    'body':base64.b64encode(data).decode('ascii')}
        except (httpx.HTTPError,ValueError,OSError):
            raise BoundaryRefusal('Provider transport failed') from None
        finally:
            if day is not None:self.budget.record_tirion(day,None)


class DockerTirionBoundary:
    def __init__(self,image,budget,api_key,docker=None):
        self.image=image;self.budget=budget;self.api_key=api_key
        self.docker=docker or shutil.which('docker')
        if not self.docker or not Path(self.docker).is_absolute() or not re.fullmatch('sha256:[0-9a-f]{64}',image):
            raise BoundaryRefusal('Trusted Docker executable and immutable image required')

    def _command(self,args,timeout=15):
        try:
            p=subprocess.run([self.docker,*args],capture_output=True,env=process_environment(),
                             timeout=timeout,check=False,shell=False)
            if p.returncode!=0 or len(p.stdout)>MAX_FRAME:return None
            return p.stdout.decode('utf-8').strip()
        except (OSError,subprocess.TimeoutExpired,UnicodeError):return None

    def verify_image(self):
        context=self._command(['context','inspect','--format','{{.Endpoints.docker.Host}}'])
        if context not in ('npipe:////./pipe/dockerDesktopLinuxEngine','npipe:////./pipe/docker_engine',
                           'unix:///var/run/docker.sock'):
            raise BoundaryRefusal('Only a local Docker daemon is supported')
        raw=self._command(['image','inspect',self.image])
        if not raw:raise BoundaryRefusal('Pinned worker image unavailable')
        item=json.loads(raw)[0]
        if (item.get('Id')!=self.image or item.get('Os')!='linux' or
                (item.get('Config',{}).get('Labels') or {}).get(IMAGE_LABEL)!=ARCHIVE_SHA
                or item.get('Config',{}).get('Entrypoint')!=['python','-B','/opt/nightops-worker.py']
                or item.get('Config',{}).get('User')!='65534:65534'):
            raise BoundaryRefusal('Pinned Tirion worker image identity unavailable')

    def preflight(self):
        self.verify_image()
        # Actual independent no-model probe on the exact immutable image/config.
        eid=uuid.uuid4().hex
        name='nightops-tirion-'+eid
        try:
            if not self._command(docker_create_args(self.docker,self.image,eid)[1:]+['--probe']):
                raise BoundaryRefusal('Docker containment probe could not create a worker')
            raw=self._command(['inspect',name])
            if not raw:raise BoundaryRefusal('Docker probe inspect failed')
            validate_container(json.loads(raw)[0],self.image,eid)
            result=self._command(['start','-a',name],timeout=30)
            if not result:raise BoundaryRefusal('Docker containment probe failed')
            receipt=json.loads(result)
            if receipt != {'kind':'conformance_pass','network':'none','root_readonly':True,'uid':65534,
                           'no_host_mounts':True,'tirion_version':'0.5.0.983+a793bae22837'}:
                raise BoundaryRefusal('Invalid actual Docker conformance receipt')
            return receipt
        except (ValueError,KeyError,TypeError):
            raise BoundaryRefusal('Malformed Docker conformance evidence') from None
        finally:
            self.cleanup(eid)

    def cleanup(self,execution_id):
        name='nightops-tirion-'+execution_id
        # Only remove a container positively identified as ours.
        label=self._command(['inspect','--format','{{index .Config.Labels "org.nightops.execution"}}',name])
        if label==execution_id:
            self._command(['rm','-f',name],timeout=10)

    def run(self,request,deadline,cancel):
        self.preflight()
        eid=request['execution_id'];name='nightops-tirion-'+eid
        if self._command(['inspect','--format','{{.Id}}',name]):
            raise BoundaryRefusal('Previous container requires reconciliation')
        worker=None
        try:
            args=docker_create_args(self.docker,self.image,eid)
            container_id=self._command(args[1:])
            if not container_id:raise BoundaryRefusal('Docker create failed')
            raw=self._command(['inspect',name])
            if not raw:raise BoundaryRefusal('Docker inspect failed')
            validate_container(json.loads(raw)[0],self.image,eid)
            if cancel.is_set() or time.monotonic()>=deadline:raise BoundaryRefusal('Cancelled before launch')
            worker=FramedProcess([self.docker,'start','-ai',name])
            worker.send({'kind':'dispatch','prompt':request['prompt'],'timeout':request['timeout']})
            initial=worker.receive(deadline,cancel)
            if (initial.get('kind')!='containment_ready' or initial.get('network')!='none'
                    or initial.get('uid')!=65534 or initial.get('version')!='0.5.0.983'):
                raise BoundaryRefusal('Worker confinement proof missing')
            gateway=OneCallGateway(self.budget,self.api_key)
            while True:
                frame=worker.receive(deadline,cancel)
                if frame.get('kind')=='provider_request':
                    worker.send(gateway.forward(frame.get('body'),deadline,cancel))
                elif (frame.get('kind')=='worker_result' and frame.get('exit_code')==0
                        and gateway.attempted and isinstance(frame.get('output'),str)
                        and len(frame['output'].encode())<=MAX_RESULT and worker.finish(deadline)==0):
                    return {'exitCode':0,'stdout':frame['output'],'stderr':'','timedOut':False}
                else:raise BoundaryRefusal('Worker failed or receipt missing')
        finally:
            if worker is not None:worker.close()
            self.cleanup(eid)
