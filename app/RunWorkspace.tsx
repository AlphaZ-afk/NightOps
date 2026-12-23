'use client'
import {useEffect,useRef,useState} from 'react'
import {motion,useReducedMotion} from 'framer-motion'
import {Moon,ArrowUp,FileCode2,PanelLeft,SquarePen,ShieldCheck,Upload,X,Download,Radio,ChevronDown,LoaderCircle} from 'lucide-react'
import {Landscape} from './Landing'
import './runs.css'
import RepositoryActivity from './RepositoryActivity'
import './repository-activity.css'

type EventRow={at:string,phase:string,message:string,type:string}
type Run={id:string,mode:string,source:string,phase:string,model:string,cycle:number,paused:boolean,
 events:EventRow[],diff?:string,digest?:string,tasks?:{issue_id:string,file:string,line:number,message:string,rule?:string,severity?:string,verification?:string[],repair_instructions?:string}[],investigations?:{issue_id:string,base_commit:string,sonar_revision:string}[],free_tier_plan?:{summary:string,issue_ids:string[],model:string},quality_gate?:{status?:string}}
type Feed={runs:Run[],root:string,model:string}
type DemoEvent={sequence:number,at:string,event:string,details:Record<string,unknown>}
type Demo={id:string,mode:string,created_at:string,active:boolean,interrupted:boolean,error?:string,job?:{state:string,created_at:string,updated_at:string,verification_evidence?:Record<string,any>},events:DemoEvent[],report?:{patch?:string,free_tier_status?:unknown,dispatch_error?:unknown,finding?:{message?:string}}}
type RealRepair={id:string,run_id:string,issue_id:string,base_commit:string,created_at:string,active:boolean,error?:string,patch?:string,sonar_analysis_revision?:string,tirion_delegation?:{status:string,receipt?:{omega_session_id?:string,patch_sha256?:string}},events:DemoEvent[],job:{state:string,patch_digest?:string,execution_id?:string,task?:{repair_instructions?:string,verification_criteria?:string[]},verification_evidence?:Record<string,any>}}
const terminal=new Set(['complete','approved','declined','failed','stopped'])
const label=(value:string)=>value.replaceAll('_',' ')
function title(r:Run){return r.source==='sonarqube'?'SonarQube issue plan':'TypeScript import audit'}
function status(r:Run){return r.paused?'Paused':r.phase==='approval'?'Awaiting export approval':label(r.phase)}
function time(value:string){
 const date=new Date(value)
 return Number.isNaN(+date)?'':date.toLocaleString(undefined,{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'})
}
async function request(path:string,body?:object,timeout=12000){
 const response=await fetch('/api/'+path,{cache:'no-store',signal:AbortSignal.timeout(timeout),
   ...(body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})})
 if(!response.headers.get('content-type')?.includes('application/json'))throw Error('NightOps API unavailable. Check that the backend is running.')
 const data=await response.json()
 if(!response.ok)throw Error(typeof data.detail==='string'?data.detail:'Request declined. Check the run status.')
 return data
}

function Diff({text}:{text:string}){
 return <pre className="nr-diff">{text.split('\n').map((line,i)=><div key={i} className={line.startsWith('+')?'added':line.startsWith('-')?'removed':''}>{line||' '}</div>)}</pre>
}
function str(value:unknown){return typeof value==='string'?value:''}
function evidenceStatus(value:unknown){return str(value)?label(str(value)):'Not recorded'}
function eventText(event:DemoEvent){
 const d=event.details
 switch(event.event){
  case 'submitted': return 'Repair job submitted'
  case 'transition': return 'State changed: '+evidenceStatus(d.from)+' → '+evidenceStatus(d.to)
  case 'verification_baseline': return 'Baseline Docker verification recorded'
  case 'verification_checkpoint': return 'Post-repair verification recorded'+(typeof d.attempt==='number'?' · candidate '+d.attempt:'')
  case 'verification_resumed': return 'External verification resumed'
  case 'candidate_tested': return 'Candidate test result: '+evidenceStatus(d.status)
  case 'best_tested_candidate': return 'Best tested candidate recorded'
  case 'correction_cycle': return 'Self-correction: '+evidenceStatus(d.status)
  case 'proposal_no_change': return 'Correction proposal made no change'
  case 'proposal_explanation': return 'Proposed repair · '+str(d.repair_explanation)+(str(d.expected_outcome)?' · Expected: '+str(d.expected_outcome):'')
  case 'failure_diagnostic': return 'Execution failure: '+evidenceStatus(d.category)+' · '+evidenceStatus(d.stage)
  default: return label(event.event)
 }
}
function CheckSummary({title,value}:{title:string,value:any}){
 const rows=Array.isArray(value?.results)?value.results:[]
 return <div className="nr-check"><strong>{title}</strong><span>{evidenceStatus(value?.status)}</span>
   {value?.reason&&<p>{String(value.reason)}</p>}
   {rows.map((row:any,i:number)=><p key={i}>{str(row.criterion)||str(row.command_id)||'Check'} · {evidenceStatus(row.status)}{str(row.output)?' · '+row.output:''}{typeof row.duration_seconds==='number'?' · '+row.duration_seconds+'s':''}{row.diagnostic?' · '+row.diagnostic:''}</p>)}
 </div>
}
function decodeReport(raw:string){
 const report=JSON.parse(raw),job=report?.job,ev=job?.verification_evidence
 if(!str(job?.id)||!str(job?.state)||!Array.isArray(report?.events)||!str(report?.source))throw Error('Invalid report')
 const checks=report.events.filter(e=>['verification_baseline','verification_checkpoint'].includes(e?.event)).map((e,i)=>{
   const row=e.details?.evidence?.results?.[0]
   return {title:e.event==='verification_baseline'?'Baseline':'Candidate '+i,output:str(row?.output)||str(row?.status)||'No result'}
 })
 return {id:job.id as string,phase:label(job.state),source:str(report.source),mode:str(report.mode),
   issue:str(report.finding?.message),patch:str(report.patch),review:str(ev?.review?.verdict)||str(ev?.review?.status)||'Unavailable',
   summary:str(ev?.review?.summary),sonar:str(ev?.sonar_reanalysis?.status)||'No result',checks}
}
export default function RunWorkspace(){
 const [feed,setFeed]=useState<Feed>({runs:[],root:'',model:''})
 const [groq,provider]=useState('checking')
 const [network,connect]=useState('Connecting')
 const [selected,select]=useState(''),[drawer,show]=useState(false)
 useEffect(()=>{try{select(sessionStorage.getItem('nightops.run')||'')}catch{}},[])
 function chooseRun(id:string){select(id);try{if(id)sessionStorage.setItem('nightops.run',id);else sessionStorage.removeItem('nightops.run')}catch{}}
 const [draft,write]=useState(''),[live,useLive]=useState(false)
 const [settings,toggle]=useState(false)
 const [demos,setDemos]=useState<Demo[]>([]),[demoId,setDemoId]=useState('')
 const [repairs,setRepairs]=useState<RealRepair[]>([]),[repairId,setRepairId]=useState('')
 useEffect(()=>{try{setRepairId(sessionStorage.getItem('nightops.real-repair')||'')}catch{}},[])
 function chooseRepair(id:string){setRepairId(id);try{if(id)sessionStorage.setItem('nightops.real-repair',id);else sessionStorage.removeItem('nightops.real-repair')}catch{}}
 // Restore after hydration, but persist only explicit navigation. Strict Mode may
 // replay effects before state updates commit; it must never clear the saved ID.
 useEffect(()=>{try{setDemoId(sessionStorage.getItem('nightops.repair-demo')||'')}catch{}},[])
 function chooseDemo(id:string){
   setDemoId(id)
   try{if(id)sessionStorage.setItem('nightops.repair-demo',id);else sessionStorage.removeItem('nightops.repair-demo')}catch{}
 }
 const demo=demos.find(item=>item.id===demoId)
 const repair=repairs.find(item=>item.id===repairId)
 const input=useRef<HTMLTextAreaElement>(null)
 const sonarqube=/\bsonar(?:qube)?\b/i.test(draft)
 const compiler=/\b(imports?|typescript|ts|compiler)\b/i.test(draft)
 const source=sonarqube?'sonarqube':'compiler'
 const matched=sonarqube!==compiler
 function compose(value:string){
   write(value);ask(false);warn('');toggle(false)
   input.current?.focus()
 }
 useEffect(()=>{
   function dismiss(e:KeyboardEvent){if(e.key==='Escape'){show(false);toggle(false);ask(false)}}
   window.addEventListener('keydown',dismiss)
   return ()=>window.removeEventListener('keydown',dismiss)
 },[])
 const [busy,lock]=useState(false),[error,warn]=useState('')
 const [report,open]=useState<ReturnType<typeof decodeReport>|null>(null)
 const [repositoryAvailable,setRepositoryAvailable]=useState(false)
 const [confirm,ask]=useState(false)
 const version=useRef(0),file=useRef<HTMLInputElement>(null)
 const reduced=useReducedMotion()
 const run=feed.runs.find(r=>r.id===selected)
 const online=network==='Connected'
 const viewing=!!run||!!report||!!demo||!!repair
 useEffect(()=>{
   let closed=false,timer:ReturnType<typeof setTimeout>
   async function sync(){
     const v=version.current
     try{
       const [data,access]:[Feed,{status:string}]=await Promise.all([
         request('runs'),request('workspace/connection').catch(()=>({status:'unchecked'}))
       ])
       if(!Array.isArray(data.runs))throw Error()
       if(!closed&&v===version.current){
         setFeed(data);provider(access.status);connect('Connected')
         request('repair-demos').then(result=>{if(!closed)setDemos(result.demos)}).catch(()=>{})
         request('real-repairs').then(result=>{if(!closed)setRepairs(result.repairs)}).catch(()=>{})
         select(old=>old&&!data.runs.some(r=>r.id===old)?'':old)
       }
     }catch{if(!closed&&v===version.current)connect('Disconnected')}
     if(!closed)timer=setTimeout(sync,document.hidden?9000:2500)
   }
   void sync();return ()=>{closed=true;clearTimeout(timer)}
 },[])
 function view(id=''){chooseRun(id);chooseDemo('');chooseRepair('');open(null);warn('');show(false);ask(false);toggle(false);write('');useLive(false)}
 async function startDemo(mode:'offline'|'live'){
   if(busy)return
   if(mode==='live'&&!window.confirm('Run the explicitly configured free-tier Groq demo? Code context will be sent to Groq. Provider billing is not measured.'))return
   lock(true);warn('')
   try{
     const created=await request('repair-demos',{mode})
     const item:Demo=await request('repair-demos/'+created.id)
     setDemos(old=>[item,...old]);view();chooseDemo(created.id)
   }catch(e){warn(e instanceof Error?e.message:'Demo could not start. Check backend configuration.')}
   finally{lock(false)}
 }
 async function investigate(issue_id:string){
   if(!run||busy)return
   lock(true);warn('')
   try{
     await request('runs/'+run.id+'/investigation',{issue_id})
     const updated:Feed=await request('runs');setFeed(updated)
   }catch(e){warn(e instanceof Error?e.message:'Local investigation failed.')}
   finally{lock(false)}
 }
 async function planFindings(){
   if(!run||busy||!window.confirm('Send validated finding metadata to the configured free-tier Groq model? Provider billing is not independently measured.'))return
   lock(true);warn('')
   try{await request('runs/'+run.id+'/free-tier-plan',{},310000);setFeed(await request('runs'))}
   catch(e){warn(e instanceof Error?e.message:'Planning failed; check the checkpoint before retrying.')}
   finally{lock(false)}
 }
 async function startRealRepair(issue_id:string){
   if(!run||busy||!window.confirm('Start a real repair in an isolated workspace? Source context will be sent to the configured free-tier Groq model. No changes will be applied to the checkout.'))return
   lock(true);warn('')
   try{const created=await request('real-repairs',{run_id:run.id,issue_id});const item:RealRepair=await request('real-repairs/'+created.id);setRepairs(old=>[item,...old]);view();chooseRepair(created.id)}
   catch(e){warn(e instanceof Error?e.message:'Real repair could not start; check history before retrying.')}
   finally{lock(false)}
 }
 async function cancelReal(){
   if(!repair||busy||!window.confirm('Cancel the active repair? An uncertain billed request will not be replayed.'))return
   lock(true);warn('')
   try{const next:RealRepair=await request('real-repairs/'+repair.id+'/cancel',{});setRepairs(old=>old.map(item=>item.id===next.id?next:item))}
   catch(e){warn(e instanceof Error?e.message:'Cancellation could not be confirmed.')}
   finally{lock(false)}
 }
 async function decideReal(approve:boolean){
   if(!repair||busy||!window.confirm(approve?'Approve this exact verified patch for delivery? This does not modify your checkout.':'Reject this repair?'))return
   lock(true);warn('')
   try{const next:RealRepair=await request('real-repairs/'+repair.id+'/'+(approve?'approve':'reject'),approve?{patch_digest:repair.job.patch_digest,execution_id:repair.job.execution_id}:{});setRepairs(old=>old.map(item=>item.id===next.id?next:item))}
   catch(e){warn(e instanceof Error?e.message:'Approval decision failed.')}
   finally{lock(false)}
 }
 async function submitRepair(issue_id:string){
   if(!run||busy)return
   lock(true);warn('')
   try{const job=await request('repair-jobs',{run_id:run.id,issue_id});warn('Repair job '+job.id+' queued. Execution remains disabled pending isolation verification.')}
   catch(e){warn(e instanceof Error?e.message:'Repair submission failed.')}
   finally{lock(false)}
 }
 async function send(action?:string){
   if(busy||!online)return
   if(!action&&!matched){warn('Choose one check. Try “Find unused imports” or “Plan SonarQube fixes”.');return}
   if(!action&&live&&groq!=='verified'){warn('Groq access unavailable. Check the project key and restart the backend.');return}
   if(!action&&(live||sonarqube)&&!confirm){ask(true);return}
   lock(true);warn('');version.current++
   try{
     const next:Run=await request(action?'runs/'+selected:'runs',action?{action,digest:run?.digest||''}:{source,overnight:false,mode:live?'live':'fixture'})
     setFeed(old=>({...old,runs:[next,...old.runs.filter(r=>r.id!==next.id)]}))
     view(next.id);useLive(false)
   }catch(e){warn(e instanceof Error?e.message:'Request failed. Check history before retrying.')}
   finally{version.current++;lock(false)}
 }
 async function load(f?:File){
   if(!f)return
   try{
     if(f.size>4000000)throw Error()
     const data=decodeReport(await f.text())
     view();open(data)
   }catch{warn('Choose a NightOps repair morning-report.json under 4 MB.')}
 }
 const actions=(items:string[])=>items.map(a=><button key={a} disabled={!online||busy} onClick={()=>void send(a)}>{a==='approve'?'Approve download':a}</button>)
 const composer=<div className="nr-dock">
   <form className="nr-prompt" onSubmit={e=>{e.preventDefault();toggle(false);void send()}}>
     <textarea ref={input} rows={2} maxLength={500} aria-label="Describe a check" disabled={busy}
       placeholder={viewing?'Start another check…':'Ask NightOps to check your code…'} value={draft}
       onChange={e=>{write(e.target.value);ask(false);warn('')}}
       onKeyDown={e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.nativeEvent.isComposing){e.preventDefault();if(draft.trim())e.currentTarget.form?.requestSubmit()}}}/>
     <div className="nr-tools">
       <button type="button" aria-expanded={settings} disabled={busy} onClick={()=>toggle(!settings)}>{live?'Live Omega':'Scripted'}<ChevronDown/></button>
       {settings&&<div className="nr-options">
          <button type="button" aria-pressed={!live} onClick={()=>{useLive(false);ask(false);toggle(false)}}>Scripted<small>No model calls</small></button>
          <button type="button" aria-pressed={live} disabled={!online||groq!=='verified'} onClick={()=>{useLive(true);ask(false);toggle(false)}}>Live Omega<small>Groq · {online?label(groq):'offline'}</small></button>
       </div>}
       <div className="spacer"/>
       {matched&&<small>{sonarqube?'SonarQube plan':'Import scan'}</small>}
       <button type="submit" className="nr-go" aria-label={confirm?'Confirm run':'Start run'} disabled={!online||busy||!draft.trim()}>{busy?<LoaderCircle className="nr-spin"/>:confirm?'Confirm':<ArrowUp/>}</button>
     </div>
     {confirm&&<p role="status">{sonarqube&&'Fetch issues from SonarQube Cloud. '}{live&&'Send code context to '+(feed.model||'Groq')+'. Up to four calls. Charges may apply.'} <button type="button" onClick={()=>ask(false)}>Cancel</button></p>}
   </form>
   {!draft&&<div className="nr-hints">
     <button disabled={busy} onClick={()=>compose('Find unused TypeScript imports')}><FileCode2/>Find unused imports</button>
     <button disabled={busy} onClick={()=>compose('Prioritize my SonarQube findings')}><ShieldCheck/>Plan SonarQube fixes</button>
     <button disabled={busy||!online} onClick={()=>startDemo('offline')}>Run offline repair demo</button>
     <button disabled={busy||!online} onClick={()=>startDemo('live')}>Run free-tier live repair demo</button>
   </div>}
   {draft&&!confirm&&<small className="nr-caption">{matched?(sonarqube?'Fetch and prioritize open issues from SonarQube Cloud.':'Scan '+(feed.root||'the configured folder')+' for unused imports and propose a patch.'):'Choose one task · TypeScript imports or SonarQube findings'}</small>}
 </div>
 return <div className={'studio nr '+(viewing||repositoryAvailable?'thread':'empty')}>
   <div className="backdrop"><Landscape still={!!reduced||viewing||repositoryAvailable}/></div>
   <div className="topline">
     <button aria-label="Run history" onClick={()=>show(!drawer)}><PanelLeft/></button>
     <a href="#overview"><Moon fill="currentColor"/>NightOps</a>
     <div className="spacer"/><small className={online?'nr-online':''}>{online?'Connected':network}</small>
     <button aria-label="Open repair report" title="Open repair report" disabled={busy} onClick={()=>file.current?.click()}><Upload/></button>
     <input hidden ref={file} type="file" accept=".json" onChange={e=>{void load(e.target.files?.[0]);e.target.value=''}}/>
     <button aria-label="New run" title="New run" className="fresh" disabled={busy} onClick={()=>view()}><SquarePen/></button>
   </div>
   {(drawer||settings)&&<button className="nr-shade" aria-label="Dismiss" onClick={()=>{show(false);toggle(false)}}/>}
   {drawer&&<div className="nr-drawer"><button onClick={()=>show(false)}><X/>Close history</button>
     {!feed.runs.length&&<p>No runs loaded yet.</p>}
     {feed.runs.map(r=><button key={r.id} disabled={busy} onClick={()=>view(r.id)}>{title(r)}<small>{time(r.events[0]?.at)} · {status(r)}</small></button>)}
     {demos.map(d=><button key={d.id} onClick={()=>{view();chooseDemo(d.id)}}>Repair demo · {d.mode}<small>{time(d.created_at)} · {d.job?.state||'preparing'}</small></button>)}
     {repairs.map(d=><button key={d.id} onClick={()=>{view();chooseRepair(d.id)}}>Real repair · {d.issue_id}<small>{time(d.created_at)} · {label(d.job.state)}</small></button>)}
     <a href="#demo">Explore the simulation ↗</a></div>}
   <div className="nr-scroll" key={report?.id||selected||'start'}>
   <motion.div className="nr-body" initial={reduced?false:{opacity:0,y:10}} animate={{opacity:1,y:0}}>
   {error&&<p role="alert">{error}</p>}
   {network==='Disconnected'&&!report&&<p role="alert">Backend disconnected. Start the backend with <code>python start_workspace.py</code> and keep this page open. Saved repair reports still work offline.</p>}
   {!viewing&&<>{!repositoryAvailable&&<div className="nr-intro"><h1>What should we <em>check tonight?</em></h1></div>}<RepositoryActivity onReady={setRepositoryAvailable}/></>}
   {repair&&<>
     <div className="nr-question">Real repository repair · {repair.issue_id}</div>
     <div className="nr-agent"><Moon fill="currentColor"/>NightOps <small>Free-tier Omega · pinned {repair.base_commit}</small></div>
     <h2>{label(repair.job.state)}</h2>
     {repair.error&&<p role="alert">{repair.error}</p>}
     {!repair.active&&['queued','preparing','running','verifying'].includes(repair.job.state)&&<p role="alert">This checkpoint is not active in this server. It will not be dispatched again automatically.</p>}
     <p>SonarQube analysis revision: {repair.sonar_analysis_revision&&repair.sonar_analysis_revision!=='unverified'?repair.sonar_analysis_revision:'not independently verified'}. The original checkout is not patched.</p>
     {repair.tirion_delegation&&<p>Omega to Tirion delegation: {label(repair.tirion_delegation.status)}. {repair.tirion_delegation.receipt?.omega_session_id||'No completed session receipt'}</p>}
     {repair.active&&<button type="button" disabled={busy} onClick={()=>void cancelReal()}>Cancel active repair</button>}
     {repair.job.task?.repair_instructions&&<p>Repair instructions · {repair.job.task.repair_instructions}</p>}
     {repair.job.task?.verification_criteria?.map(item=><p key={item}>Verification criterion · {item}</p>)}
     <div className="nr-panel"><h2>Verification</h2>
       <CheckSummary title="Baseline Docker verification" value={repair.job.verification_evidence?.baseline}/>
       {repair.job.verification_evidence?.baseline?.status==='failed'&&<p>Baseline did not pass. Check Docker Desktop, the local test image and the reported test results; no repair proposal was dispatched.</p>}
       <CheckSummary title="Post-repair verification" value={repair.job.verification_evidence}/>
       <CheckSummary title="Independent Omega review" value={repair.job.verification_evidence?.review}/>
       {repair.job.verification_evidence?.review?.summary&&<p>{repair.job.verification_evidence.review.summary}</p>}
       <CheckSummary title="SonarQube reanalysis" value={repair.job.verification_evidence?.sonar_reanalysis}/>
       <div className="nr-check"><strong>Human approval</strong><span>{repair.job.state==='awaiting_approval'?'Awaiting approval':repair.job.state==='completed'?'Approved':'Not recorded'}</span></div>
       <small>Missing evidence is not a pass.</small>
     </div>
     {repair.events.length>0&&<section className="nr-timeline"><h2>Execution timeline</h2><div className="nr-events">{repair.events.map(e=><div key={e.sequence}><small>{time(e.at)}</small><p>{eventText(e)}</p><details className="nr-technical"><summary>Technical details</summary><pre>{JSON.stringify(e.details,null,2)}</pre></details></div>)}</div></section>}
     {repair.patch&&<><h2>Proposed patch</h2><p>Preview only; this does not apply or approve changes.</p><Diff text={repair.patch}/></>}
     {repair.job.state==='awaiting_approval'&&<div className="nr-panel"><p>Approve only this verified patch. This does not change the checkout.</p><div className="nr-line"><button disabled={busy} onClick={()=>decideReal(true)}>Approve patch</button><button disabled={busy} onClick={()=>decideReal(false)}>Reject</button></div></div>}
     <a download href={'/api/real-repairs/'+repair.id+'/report'}><Download/>Download morning report</a>
     {repair.job.state==='completed'&&<a download href={'/api/real-repairs/'+repair.id+'/patch'}><Download/>Download approved patch</a>}
   </>}
   {demo&&<>
     <div className="nr-question">Repair demonstration · {demo.mode}</div>
     <div className="nr-agent"><Moon fill="currentColor"/>NightOps <small>Controlled synthetic fixture</small></div>
     <h2>{label(demo.job?.state|| (demo.active?'preparing':'interrupted'))}</h2>
     <p>Repository preparation, baseline Docker verification, patch generation, post-repair tests and self-correction are shown only when persisted below. Offline proposals are deterministic, not AI responses.</p>
     {demo.interrupted&&<p role="alert">Execution is not active and no report is available. It will not be dispatched again automatically; reconcile the checkpoint before retrying.</p>}
     {demo.error&&<p role="alert">{demo.error}</p>}
     {demo.report?.dispatch_error&&<details className="nr-technical"><summary>Execution diagnostic</summary><pre>{JSON.stringify(demo.report.dispatch_error,null,2)}</pre></details>}
     <p><b>Issue identification</b> · {demo.report?.finding?.message||'Pending persisted finding'}</p>
     <p><b>Duration</b> · {demo.job?.created_at&&demo.job.updated_at?Math.max(0,Math.round((Date.parse(demo.job.updated_at)-Date.parse(demo.job.created_at))/1000))+'s between persisted checkpoints':'Not yet available'}</p>
     <div className="nr-panel"><h2>Verification</h2>
       <CheckSummary title="Baseline Docker verification" value={demo.job?.verification_evidence?.baseline}/>
       <CheckSummary title="Post-repair verification" value={demo.job?.verification_evidence}/>
       <CheckSummary title="Independent Omega review" value={demo.job?.verification_evidence?.review}/>
       {demo.job?.verification_evidence?.review?.summary&&<p>{demo.job.verification_evidence.review.summary}</p>}
       <CheckSummary title="SonarQube reanalysis" value={demo.job?.verification_evidence?.sonar_reanalysis}/>
       <div className="nr-check"><strong>Human approval</strong><span>{demo.job?.state==='awaiting_approval'?'Awaiting approval':demo.job?.state==='completed'?'Approved':'Not recorded'}</span></div>
       <small>Missing evidence is not a pass.</small>
       {demo.job?.verification_evidence&&<details className="nr-technical"><summary>Technical verification details</summary><pre>{JSON.stringify(demo.job.verification_evidence,null,2)}</pre></details>}
     </div>
     {demo.report?.free_tier_status&&<details className="nr-technical"><summary>Token usage and free-tier reservations</summary><pre>{JSON.stringify(demo.report.free_tier_status,null,2)}</pre></details>}
     {demo.events.length>0&&<section className="nr-timeline"><h2>Execution timeline</h2><div className="nr-events">{demo.events.map(e=><div key={e.sequence}><small>{time(e.at)}</small><p>{eventText(e)}</p><details className="nr-technical"><summary>Technical details</summary><pre>{JSON.stringify(e.details,null,2)}</pre></details></div>)}</div></section>}
     {demo.report?.patch&&<><h2>Proposed patch</h2><p>Preview only; this does not apply or approve changes.</p><Diff text={demo.report.patch}/></>}
     {demo.report&&<a download href={'/api/repair-demos/'+demo.id+'/report'}><Download/>Download morning report</a>}
   </>}
   {report&&<>
     <small>LOCAL REPORT · {report.mode} · {report.id.slice(0,8)}</small>
     <h1>{report.issue||'Repair report'}</h1><p>{report.source}</p>
     <div className="nr-panel"><h2><Radio/>{report.phase}</h2>
     {report.checks.map((c,i)=><p key={i}>{c.title} · {c.output}</p>)}
     <p>Independent review · {label(report.review)}</p><p>{report.summary}</p>
     <p>SonarQube reanalysis · {label(report.sonar)}</p></div>
     {report.patch&&<Diff text={report.patch}/>}
     <small>Read-only snapshot from your device. No file was uploaded or applied.</small>
   </>}
   {run&&<>
     <div className="nr-question">{run.source==='sonarqube'?'Prioritize my SonarQube findings':'Find unused TypeScript imports'}</div>
     <div className="nr-agent"><Moon fill="currentColor"/>NightOps <small>{run.mode==='fixture'?'Scripted':run.model} · Cycle {run.cycle}</small></div>
     <div className="nr-line"><motion.h2 key={status(run)} initial={reduced?false:{opacity:0}} animate={{opacity:1}} aria-live="polite">
       {!terminal.has(run.phase)&&!run.paused&&run.phase!=='approval'&&<LoaderCircle className="nr-spin"/>}{status(run)}
     </motion.h2><div className="spacer"/>
     {!terminal.has(run.phase)&&run.phase!=='approval'&&actions([run.paused?'resume':'pause','stop'])}</div>
     <motion.p key={run.events.length} initial={reduced?false:{opacity:0,y:4}} animate={{opacity:1,y:0}}>{run.events.at(-1)?.message}</motion.p>
     {run.events.length>1&&<details className="nr-activity"><summary><ChevronDown/>Activity · {run.events.length} steps</summary>
     <div className="nr-events">{[...run.events].reverse().map((e,i)=><div key={run.events.length-i}><small>{time(e.at)} · {label(e.phase)}</small><p>{e.message}</p></div>)}</div></details>}
     {run.tasks?.length>0&&<div className="nr-panel"><h2>SonarQube findings · {run.tasks.length}</h2>
       {run.free_tier_plan&&<p>Omega prioritization · {run.free_tier_plan.summary} · {run.free_tier_plan.issue_ids.join(', ')||'No findings selected'}</p>}
       <button disabled={busy||!online||!run.investigations?.length} onClick={planFindings}>Prioritize validated findings with free-tier Omega</button>
       {run.tasks.map(t=><div className="nr-check" key={t.issue_id}>
       <strong>{t.file||'No file'}{t.line?' · line '+t.line:''}</strong><span>{t.severity||'Severity unavailable'} · {t.rule||'Rule unavailable'}</span>
       <p>{t.message}</p>{t.repair_instructions&&<p>Repair instructions · {t.repair_instructions}</p>}
       {t.verification?.map(v=><p key={v}>Verification · {v}</p>)}
       {run.investigations?.filter(x=>x.issue_id===t.issue_id).map(x=><p key={x.base_commit}>Local source validated at {x.base_commit}. Sonar analysis revision: {x.sonar_revision==='unverified'?'not verified':x.sonar_revision}.</p>)}
       <button disabled={busy||!online} onClick={()=>investigate(t.issue_id)}>Validate local source</button>
       <button disabled={busy||!online} onClick={()=>submitRepair(t.issue_id)}>Submit repair job</button>
       <button disabled={busy||!online||!run.free_tier_plan?.issue_ids.includes(t.issue_id)} onClick={()=>void startRealRepair(t.issue_id)}>{t.file==='backend/shift.html'&&t.rule==='css:S4649'?'Start guarded Tirion repair':'Start real repair'}</button>
     </div>)}</div>}
     {run.diff&&<Diff text={run.diff}/>}
     {run.phase==='approval'&&<div className="nr-panel"><p>Allow download of this exact patch? Repository files stay unchanged.</p><div className="nr-line">{actions(['approve','decline'])}</div></div>}
     <div className="nr-line nr-links">{['report.json','log',...(run.phase==='approved'?['patch']:[])].map(a=><a key={a} download={run.id+'.'+a} href={'/api/runs/'+run.id+'/'+a}><Download/>{a}</a>)}</div>
   </>}
   </motion.div>
   {!viewing&&!repositoryAvailable&&composer}
   </div>
   {(viewing||repositoryAvailable)&&composer}
 </div>
}
