'use client'
import {useEffect,useRef,useState} from 'react'
import {Moon,FileCode2,ShieldCheck,Radio,LoaderCircle} from 'lucide-react'
import {capabilities,discoverRequest,replacementRequest,prReadRequest,safeText,snapshotProjection,validRunId} from './genericActivity.mjs'

type Snapshot=NonNullable<ReturnType<typeof snapshotProjection>>
type Load='checking'|'ready'|'unavailable'
const selectionKey='nightops.generic.selected.v1'
const words=(s:string)=>s.replaceAll('_',' ')
const when=(value:string)=>new Intl.DateTimeFormat('en-IN',{dateStyle:'medium',timeStyle:'long'}).format(new Date(value))
const statusLabel=(s:Snapshot)=>s.mode==='fixture'?'Scripted fixture (not live evidence)':
 s.mode==='offline_test'?'Actual isolated offline verification':s.mode==='read_only'?'Read-only repository discovery':'Unrecognized evidence mode'
const dig=(v:string)=>v.slice(0,12)

async function api(path:string,body?:object){
 const response=await fetch('/api/generic/'+path,{cache:'no-store',signal:AbortSignal.timeout(body?360000:10000),
  ...(body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})})
 if(!response.headers.get('content-type')?.includes('application/json'))throw Error('Repository API unavailable on this server.')
 const data=await response.json()
 if(!response.ok)throw Error(typeof data?.detail==='string'?safeText(data.detail)||'Request declined.': 'Request declined. Check the repository configuration.')
 return data
}

function ResultList({title,results}:{title:string,results:Snapshot['baseline']}){
 return <section className="nr-panel"><h2>{title}</h2>
 {results.length?results.map((r,i)=><div className="nr-check" key={r.profile+'-'+i}>
  <strong>{r.profile==='python-pytest'?'Python pytest':'Node test'}</strong><span>{words(r.status)}</span>
  <p>{r.passedCount===null?'Test count unavailable':r.passedCount+' tests passed'} · {r.exitCode===null?'Exit code unavailable':'Exit '+r.exitCode}
   {r.duration===null?'':' · '+r.duration+'s'}{r.network==='none'?' · network disabled':''}</p>
  <details className="nr-technical"><summary>Recorded verification details</summary>
   <pre>{'Profile: '+r.profile+'\nCommand text not recorded.\nSnapshot: '+(r.snapshot||'unverified')+'\nImage: '+(r.image||'unverified')+'\nHost mounts: '+(r.noHostMounts?'none':'unverified')+'\nCleanup: '+(r.cleanup===null?'unverified':String(r.cleanup))+'\nTimed out: '+(r.timedOut===null?'unverified':String(r.timedOut))}</pre></details>
 </div>):<p>No recorded verification results.</p>}
 </section>
}

function Activity({run}:{run:Snapshot}){
 return <section className="nr-timeline"><h2>Timeline</h2>
 <small>Recorded actions only · local time</small>
 {run.events.length?<div className="nr-events">{[...run.events].reverse().map((e,i)=><div key={e.at+'-'+i}>
   <small>{when(e.at)} · {e.stage} · {words(e.kind)}{e.status?' · '+words(e.status):''}</small>
   <p>{e.detail}</p>
 </div>)}</div>:<p>No recorded events yet.</p>}
 </section>
}

export default function RepositoryActivity({onReady}:{onReady?:(available:boolean)=>void}){
 const [load,setLoad]=useState<Load>('checking')
 const [runs,setRuns]=useState<Snapshot[]>([])
 const [selected,select]=useState('')
 const [run,setRun]=useState<Snapshot|null>(null)
 const [repository,setRepository]=useState('')
 const [base,setBase]=useState('')
 const [readOnly,confirmRead]=useState(false)
 const [approveTests,confirmTests]=useState(false)
 const [approveBinding,confirmBinding]=useState(false)
 const [approvePatch,confirmPatch]=useState(false)
 const [approvePR,confirmPR]=useState(false)
 const [prNumber,setPRNumber]=useState('')
 const [prHead,setPRHead]=useState('')
 const [path,setPath]=useState('')
 const [original,setOriginal]=useState('')
 const [replacement,setReplacement]=useState('')
 const [busy,setBusy]=useState(false)
 const [error,setError]=useState('')
 const [stale,setStale]=useState(false)
 const [newForm,showNew]=useState(false)
 const lock=useRef(false)
 const requestVersion=useRef(0)
 const selectedRef=useRef('')
 const choose=(id:string)=>{
  requestVersion.current++;selectedRef.current=id;select(id);setRun(null);setStale(false);setError('')
  confirmTests(false);confirmBinding(false);confirmPatch(false);confirmPR(false);setPRNumber('');setPRHead('');setPath('');setOriginal('');setReplacement('')
  try{if(id)sessionStorage.setItem(selectionKey,id);else sessionStorage.removeItem(selectionKey)}catch{}
 }
 const update=(raw:unknown,expected?:string)=>{
  const next=snapshotProjection(raw)
  if(!next||(expected&&next.id!==expected))throw Error('Checkpoint response is incomplete or unrecognized.')
  setRun(next);setStale(false)
  setRuns(old=>[next,...old.filter(r=>r.id!==next.id)])
  return next
 }
 async function refresh(id:string){
  const version=requestVersion.current
  const raw=await api('runs/'+id)
  if(version===requestVersion.current&&selectedRef.current===id)update(raw,id)
 }
 useEffect(()=>{
  let active=true
  async function restore(){
   try{
    const list=await api('runs')
    if(!Array.isArray(list?.runs))throw Error('Repository run list unavailable.')
    if(!active)return
    const valid:Snapshot[]=list.runs.map(snapshotProjection).filter(Boolean)
    setRuns(valid);setLoad('ready');onReady?.(true)
    let saved=''
    try{saved=sessionStorage.getItem(selectionKey)||''}catch{}
    const restored=valid.find(r=>r.id===saved)||valid[0]
    if(restored){selectedRef.current=restored.id;select(restored.id);setRun(restored);setStale(true)}
   }catch{if(active){setLoad('unavailable');onReady?.(false)}}
  }
  void restore()
  return()=>{active=false;requestVersion.current++}
 },[])
 useEffect(()=>{
  if(!validRunId(selected))return
  let cancelled=false
  async function poll(){
   if(lock.current)return
   try{await refresh(selected)}
   catch{if(!cancelled&&selectedRef.current===selected)setStale(true)}
  }
  void poll()
  const timer=setInterval(()=>void poll(),7000)
  return()=>{cancelled=true;clearInterval(timer);requestVersion.current++}
 },[selected])

 async function post(action:string,body:object,target?:string){
  if(lock.current||stale&&!!target)return
  lock.current=true;setBusy(true);setError('');requestVersion.current++
  try{
   const raw=await api(target?'runs/'+target+'/'+action:action,body)
   const parsed=snapshotProjection(raw)
   if(!parsed||(target&&parsed.id!==target))throw Error('Checkpoint response unavailable. Inspect history; no automatic retry.')
   if(!target){choose(parsed.id);showNew(false)}
   update(raw,target||parsed.id)
   confirmRead(false);confirmTests(false);confirmBinding(false);confirmPatch(false);confirmPR(false)
   if(action==='verify-patch'){setOriginal('');setReplacement('')}
  }catch(e){
   setError(e instanceof Error?e.message:'Request not confirmed. Inspect history before retrying.')
   if(target)setStale(true)
  }finally{lock.current=false;setBusy(false)}
 }
 const discovery=discoverRequest(repository.trim(),base.trim(),readOnly)
 const allowed=capabilities(run)
 const blocked=busy||stale
 const patch=replacementRequest(run,path,original,replacement,approvePatch)
 const prRequest=prReadRequest(run,prNumber,prHead,approvePR)
 const changed=run?.status==='baseline_running'||run?.status==='candidate_running'
 if(load==='checking')return <div className="nr-panel"><p><Radio/> Checking repository workspace availability…</p></div>
 if(load==='unavailable')return <div className="nr-panel"><h2>Repository workspace</h2><small>Generic repository onboarding is not available on this server. Existing workspace checks below remain separate.</small></div>
 return <div className="repo-activity">
  <div className="nr-agent"><Moon fill="currentColor"/>NightOps <small>Repository workspace</small></div>
  <div className="nr-line">
   <h2>Activity</h2><div className="spacer"/>
   <button type="button" disabled={busy} onClick={()=>showNew(v=>!v)}>{newForm?'Hide repository form':'Connect repository'}</button>
  </div>
  {(!run||newForm)&&<form className="nr-panel repo-form" onSubmit={e=>{e.preventDefault();if(discovery)void post('discover',discovery)}}>
   <h2>Connect a repository</h2><p>Use an exact GitHub URL and commit already approved by the workspace operator. Discovery reads the pinned checkout; it does not clone, publish, or modify it.</p>
   <label htmlFor="generic-repo">GitHub repository URL</label><input id="generic-repo" value={repository} disabled={busy} onChange={e=>{setRepository(e.target.value);confirmRead(false)}} placeholder="https://github.com/owner/repo" autoComplete="off"/>
   <label htmlFor="generic-base">Exact commit SHA</label><input id="generic-base" value={base} maxLength={40} disabled={busy} onChange={e=>{setBase(e.target.value);confirmRead(false)}} placeholder="40-character commit hash" autoComplete="off"/>
   <label className="repo-consent"><input type="checkbox" checked={readOnly} disabled={busy} onChange={e=>confirmRead(e.target.checked)}/>I approve read-only inspection of this exact repository and revision.</label>
   <div className="nr-line"><button className="nr-primary" type="submit" disabled={busy||!discovery}>{busy?<LoaderCircle className="nr-spin"/>:<FileCode2/>}Discover</button></div>
   </form>}
  {runs.length>0&&<label className="repo-picker">Recorded repository runs
    <select value={selected} disabled={busy} onChange={e=>choose(e.target.value)}>
     <option value="">Select a saved run</option>{runs.map(r=><option key={r.id} value={r.id}>{r.repo.replace('https://github.com/','')} · {r.base.slice(0,8)} · {words(r.status)}</option>)}
    </select></label>}
  {error&&<p role="alert">{error}</p>}
  {stale&&<p role="alert">The latest checkpoint could not be confirmed. Saved information below may be stale. No command or action will be replayed automatically.</p>}
  {!run&&selected&&<p>Loading the saved repository checkpoint…</p>}
  {run&&<>
    <div className="nr-question">{run.repo.replace('https://github.com/','')} · {run.base.slice(0,8)}</div>
    <div className="nr-panel">
     <h2><Radio/>{run.status==='candidate_verified'&&!allowed.verified?'Candidate evidence incomplete':words(run.status)}</h2>
     <p>{statusLabel(run)}. {changed?'A running checkpoint is recorded; wait for actual results. If interrupted, reconcile rather than retry.':'Status from the saved checkpoint.'}</p>
     <div className="nr-check"><strong>Manifest</strong><span>{dig(run.manifest)}</span></div>
     <div className="nr-check"><strong>Detected stacks</strong><span>{run.stacks.join(', ')||'None recorded'}</span></div>
     <div className="nr-check"><strong>Supported candidate files</strong><span>{run.candidates.length}</span></div>
     <div className="nr-check"><strong>Human approval / publication</strong><span>Separate, not executed</span><p>No generic live inference, merge, or publication is available through these controls.</p></div>
     {run.limitations.length>0&&<details className="nr-technical"><summary>Recorded limitations</summary><ul>{run.limitations.map((line,i)=><li key={i}>{line}</li>)}</ul></details>}
    </div>
    <Activity run={run}/>
    <section className="nr-panel"><h2>Verification profiles</h2>
     {run.profiles.length?run.profiles.map((p,i)=><div className="nr-check" key={p.id+'-'+i}>
      <strong>{p.id}</strong><span>{p.status}</span><p>{p.paths.join(', ')||'No paths recorded'}{p.reason?' · '+p.reason:''}</p>
     </div>):<p>No supported test profile recorded.</p>}
     {allowed.baseline&&<><label className="repo-consent"><input type="checkbox" checked={approveTests} disabled={blocked} onChange={e=>confirmTests(e.target.checked)}/>Approve fixed offline tests in an isolated, network-disabled snapshot.</label>
      <div className="nr-line"><button className="nr-primary" disabled={blocked||!approveTests} onClick={()=>void post('baseline',{manifest_sha256:run.manifest,approve_tests:true},run.id)}><ShieldCheck/>Run baseline</button></div></>}
    </section>
    <ResultList title="Baseline verification" results={run.baseline}/>
    {allowed.patch&&<form className="nr-panel repo-form" onSubmit={e=>{e.preventDefault();if(patch)void post('verify-patch',patch,run.id)}}>
     <h2>Verify a candidate change</h2><p>Supply one explicit source replacement. This is an operator-provided change, not AI-generated. The original checkout stays unchanged.</p>
     <label htmlFor="generic-target">Approved candidate file</label><select id="generic-target" value={path} disabled={blocked} onChange={e=>{setPath(e.target.value);confirmPatch(false)}}>
      <option value="">Choose a file</option>{run.candidates.map(c=><option key={c.path} value={c.path}>{c.path} · {dig(c.sourceSha)}</option>)}
     </select>
     <label htmlFor="generic-original">Exact original text</label><textarea id="generic-original" disabled={blocked} rows={3} maxLength={16000} value={original} onChange={e=>{setOriginal(e.target.value);confirmPatch(false)}}/>
     <label htmlFor="generic-replacement">Replacement text</label><textarea id="generic-replacement" disabled={blocked} rows={3} maxLength={16000} value={replacement} onChange={e=>{setReplacement(e.target.value);confirmPatch(false)}}/>
     <label className="repo-consent"><input type="checkbox" checked={approvePatch} disabled={blocked} onChange={e=>confirmPatch(e.target.checked)}/>Approve this exact replacement and offline verification in a disposable snapshot.</label>
     <div className="nr-line"><button className="nr-primary" type="submit" disabled={blocked||!patch}>Verify candidate</button></div>
    </form>}
    {run.candidate&&<section className="nr-panel"><h2>Candidate receipt</h2><div className="nr-check"><strong>{run.candidate.path}</strong><span>{dig(run.candidate.patchSha)}</span><p>{run.candidate.provenance||'Provenance not recorded'}.</p></div></section>}
    <ResultList title="Candidate verification" results={run.candidateResults}/>
    <section className="nr-panel"><h2>GitHub / SonarQube binding</h2>
     {run.binding?<p>Read-only revision binding recorded at {when(run.binding.checked)}. Sonar project: {run.binding.project} · {dig(run.binding.revision)}.</p>:<p>No exact-revision binding recorded.</p>}
     {allowed.binding&&<><label className="repo-consent"><input type="checkbox" checked={approveBinding} disabled={blocked} onChange={e=>confirmBinding(e.target.checked)}/>Approve read-only checks against the configured GitHub and SonarQube services.</label>
      <div className="nr-line"><button disabled={blocked||!approveBinding} onClick={()=>void post('binding',{manifest_sha256:run.manifest,approve_binding:true},run.id)}>Check binding</button></div></>}
    </section>
    <section className="nr-panel"><h2>Independent PR quality gate</h2>
     {run.pr&&allowed.verified?<p>PR #{run.pr.number} · head {dig(run.pr.head)}. Exact candidate checks and Sonar gate recorded passed at {when(run.pr.checked)}. Historical result; verify again before any separate promotion.</p>:<p>No exact candidate PR gate receipt verified.</p>}
     {allowed.pr&&<form className="repo-form" onSubmit={e=>{e.preventDefault();if(prRequest)void post('pr-gate',prRequest,run.id)}}>
      <p>Check an existing PR against its exact tested candidate. This read-only action creates no commit, branch, PR, or merge.</p>
      <label htmlFor="generic-pr">Existing PR number</label><input id="generic-pr" inputMode="numeric" maxLength={9} value={prNumber} disabled={blocked} onChange={e=>{setPRNumber(e.target.value);confirmPR(false)}}/>
      <label htmlFor="generic-head">Exact existing PR head SHA</label><input id="generic-head" autoComplete="off" maxLength={40} value={prHead} disabled={blocked} onChange={e=>{setPRHead(e.target.value);confirmPR(false)}}/>
      <label className="repo-consent"><input type="checkbox" checked={approvePR} disabled={blocked} onChange={e=>confirmPR(e.target.checked)}/>Approve read-only verification of this exact existing PR and candidate revision.</label>
      <div className="nr-line"><button disabled={blocked||!prRequest} type="submit">Verify PR checks</button></div>
     </form>}
    </section>
    <small>Even verified offline tests do not establish an independent model review, passing PR gate, or merge approval. PR checks require separate recorded evidence; no publication or merge is available here.</small>
  </>}
 </div>
}
