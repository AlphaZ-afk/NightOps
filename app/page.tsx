'use client'
import {useState,useEffect,useRef} from 'react'
import {motion,useReducedMotion} from 'framer-motion'
import {Moon,PanelLeft,SquarePen,GitBranch,FolderGit2,ArrowUp,Pause,Play,Square,Check,ShieldCheck,LoaderCircle,Terminal,ArrowUpRight,X,FileCode2,Download,ChevronDown} from 'lucide-react'
import RunWorkspace from './RunWorkspace'
import Landing,{Landscape} from './Landing'
import {repos,titles,changes,fixtures} from './data'

type Entry={user:boolean,text:string}
type Run={id:string,repo:number,task:string,mode:string,step:number,elapsed:number,paused:boolean,stop:string,notes:Entry[],write:boolean,pr:boolean}
const key='nightops.threads.v1'
const steps=['Mapping the repository','Tracing the failure','Preparing a patch','Waiting for permission','Applying the patch','Running regression tests','Checking the diff','Waiting for permission','Preparing the pull request','Complete']
function gate(r:Run){return r.step===3||r.step===7}
function done(r:Run){return !!r.stop||r.step===9}
function running(r:Run){return !r.paused&&!gate(r)&&!done(r)}
function status(r:Run){return r.stop||(r.paused?'Paused':steps[r.step])}
function advance(r:Run):Run{
 if(!running(r))return r
 const elapsed=r.elapsed+1
 if(elapsed%4)return {...r,elapsed}
 if(r.step===2&&r.mode==='Investigate')return {...r,elapsed,step:3,stop:'Analysis complete'}
 return {...r,elapsed,step:r.step+1}
}
function create(repo:number,task:string,mode:string):Run{
 return {id:Date.now().toString(36),repo,task,mode,step:0,elapsed:0,paused:false,stop:'',notes:[],write:false,pr:false}
}
function summary(r:Run){
 const [problem,fix]=changes[r.repo]
 return [r.step>=2?problem+'. '+fix+'.':'Investigation incomplete.',r.write?(r.step>=5?'Patch applied on the demo branch.':'Patch authorized but not applied.'):'No files changed.',r.step>=6?fixtures[r.repo][3]+' tests passed.':'Tests not completed.',r.step===9?'Draft PR #'+(284-r.repo)+' is ready for human review. No merge performed.':'No pull request created.'].join(' ')
}
export default function App(){
 const [route,set]=useState('')
 useEffect(()=>{
  function sync(){
   const h=location.hash.slice(1)
   set(h==='workspace'||h==='demo'||h==='review-284'?h:'')
   requestAnimationFrame(()=>{if(!h||h==='workspace'||h==='demo'||h==='review-284')window.scrollTo(0,0);else document.getElementById(h)?.scrollIntoView()})
  }
  sync();window.addEventListener('hashchange',sync)
  return ()=>window.removeEventListener('hashchange',sync)
 },[])
 if(route==='workspace')return <RunWorkspace/>
 return route?<Workspace key={route} review={route==='review-284'}/>:<Landing/>
}
function Workspace({review}:{review:boolean}){
 const [runs,save]=useState<Run[]>(()=>{try{return JSON.parse(localStorage.getItem(key)||'[]')}catch{return []}})
 const [id,select]=useState(review?'example':'')
 const [repo,pick]=useState(0),[mode,choose]=useState('Fix'),[draft,type]=useState(''),[history,show]=useState(false),[quiet,mute]=useState(false),[warn,warning]=useState(false)
 const reduce=useReducedMotion()
 const end=useRef<HTMLDivElement>(null),input=useRef<HTMLTextAreaElement>(null)
 const example:Run={...create(0,titles[0],'Fix'),id:'example',elapsed:28,step:9,write:true,pr:true}
 const r=id==='example'?example:runs.find(v=>v.id===id)
 const i=r?.repo??repo
 const [path,test,proof,total,count]=fixtures[i]
 const [problem,fix,before,after]=changes[i]
 const pending=runs.filter(v=>gate(v)&&!done(v)).length
 const busy=runs.filter(running).length
 useEffect(()=>{try{localStorage.setItem(key,JSON.stringify(runs))}catch{warning(true)}},[runs])
 useEffect(()=>{if(!busy)return;const tick=setInterval(()=>save(prev=>prev.map(advance)),1000);return()=>clearInterval(tick)},[busy])
 useEffect(()=>{end.current?.scrollIntoView({behavior:reduce?'instant':'smooth',block:'end'})},[id,r?.step,r?.notes.length,r?.stop,reduce])
 useEffect(()=>{const close=(e:KeyboardEvent)=>{if(e.key==='Escape')show(false)};window.addEventListener('keydown',close);return()=>window.removeEventListener('keydown',close)},[])
 function open(next:string){select(next);show(false);type('')}
 function update(delta:Partial<Run>){save(prev=>prev.map(v=>v.id===id?{...v,...delta}:v))}
 function start(text:string){
  const run=create(i,text,mode)
  save(prev=>[run,...prev]);open(run.id)
 }
 function send(){
  const text=draft.trim()
  if(!text)return
  if(!r||r.id==='example')return start(text)
  let reply=done(r)?summary(r):status(r)+'. '+(gate(r)?'Choose an option on the permission request above.':'I’ll pause before the next action that requires permission.')
  if(/test|evidence|why/i.test(text))reply=r.step>=2?proof+' '+test+(r.step>=6?' passed.':' has not run yet.'):'The trace is still in progress.'
  else if(/file|scope|diff/i.test(text))reply='The demo is scoped to '+path+' and '+test+'. No other files are in scope.'
  else if(!/status|progress|report|summary/i.test(text))reply='This scripted demo supports status, evidence and file questions. Start a new task to try another repository scenario.'
  update({notes:[...r.notes,{user:true,text},{user:false,text:reply}]});type('')
 }
 function report(v:Run){
  const body=['NightOps · Simulated run',repos[i],v.task,status(v),summary(v),v.step>=2?proof:'',v.step>=3?path+'\n- '+before+'\n+ '+after:'',test,v.write?'Patch approved':'No patch approval',v.pr?'PR approved':'No PR approval'].join('\n\n')
  const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([body],{type:'text/plain'}));a.download=repos[i]+'-report.txt';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)
 }
 const composer=<div className="composeWrap">
 <div className="composer">
 <textarea ref={input} rows={r?2:3} aria-label="Message NightOps" placeholder={r&&id!=='example'?'Ask about progress, files or test evidence…':'Describe a bug or ask NightOps to investigate…'} value={draft} onChange={e=>type(e.target.value)} onKeyDown={e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.nativeEvent.isComposing){e.preventDefault();send()}}}/>
 <div className="controls">
 <label><FolderGit2/>{r?repos[i]:<select aria-label="Repository" value={i} onChange={e=>{pick(+e.target.value);type('')}}>{repos.map((name,n)=><option key={name} value={n}>{name}</option>)}</select>}</label>
 {!r&&<label><ShieldCheck/><select aria-label="Mode" value={mode} onChange={e=>choose(e.target.value)}><option>Fix</option><option>Investigate</option></select></label>}
 <span><GitBranch/>{r?.write?'nightops/'+r.id:'main'}</span>
 <button className="send" aria-label="Send" disabled={!draft.trim()} onClick={send}><ArrowUp/></button>
 </div></div>
 <small>{warn?'Browser storage unavailable. Runs will not persist.':r?'Simulation only · Runs advance while this workspace is open.':'Demo · Each repository replays one sample issue. No real files are changed.'}</small>
 </div>
 return <div className={'studio '+(r?'thread':'empty')}>
 <div className="backdrop"><Landscape still={quiet||!!reduce||!!r}/></div>
 <div className="topline">
 <button title="Task history" aria-label="Task history" onClick={()=>show(!history)}><PanelLeft/>{(busy+pending)>0&&<sup>{busy+pending}</sup>}</button>
 <a href="#overview" title="Landing page"><Moon fill="currentColor"/>NightOps</a>
 <small>Demo</small>
 <div className="spacer"/>
 {location.port==="8472"&&<a href="/shift" style={{fontSize:13}}>Night Shift</a>}
 {!r&&!reduce&&<button title="Toggle animation" onClick={()=>mute(!quiet)}>{quiet?<Play/>:<Pause/>}</button>}
 <button className="fresh" onClick={()=>{pick(i);open('');input.current?.focus()}}><SquarePen/>New task</button>
 </div>
 {!r?<div className="welcome">
 <motion.div initial={reduce?false:{opacity:0,y:14}} animate={{opacity:1,y:0}} transition={{duration:.65}}>
 <h1>What should we <em>fix tonight?</em></h1>
 <p>I’ll trace the issue, show you the patch and ask before making changes.</p>
 {composer}
 <div className="prompts">{[mode==='Fix'?titles[i]:'Investigate '+titles[i].toLowerCase(),'Trace the failing test','Plan a safe fix'].map((t,n)=><button key={t} onClick={()=>{type(n?t+' for '+titles[i].toLowerCase()+'.':t);input.current?.focus()}}>{t}<ArrowUpRight/></button>)}</div>
 {!!runs.length&&<button className="recent" onClick={()=>show(true)}>Recent tasks · {busy} running · {pending} waiting for approval <ChevronDown/></button>}
 </motion.div></div>:<>
 <div className="runbar"><div><b>{repos[i]}</b><small>{status(r)} · {r.elapsed}s</small></div>
 {!done(r)&&<>{!gate(r)&&<button onClick={()=>update({paused:!r.paused})}>{r.paused?<Play/>:<Pause/>}{r.paused?'Resume':'Pause'}</button>}<button onClick={()=>update({stop:'Stopped',paused:false})}><Square/>Stop</button></>}</div>
 <div className="conversation">
 <div className="bubble">{r.task}</div>
 <h2><Moon fill="currentColor"/>NightOps</h2>
 <p>I’m replaying the <b>{titles[i]}</b> example in {repos[i]}. {r.mode==='Fix'?'I’ll ask before editing files and again before opening a draft PR.':'I’ll stop after the diagnosis. No edits.'}</p>
 <details className="plan"><summary>Plan · {r.mode==='Fix'?'Investigate, patch, verify and report':'Read-only investigation'}</summary>Map the repository, isolate the failure and inspect the relevant test.{r.mode==='Fix'&&' After approval, apply the smallest patch, run regression checks and request permission to open a draft.'}</details>
 {r.step>=1&&<details><summary><Check/>Mapped {count} files across {repos[i]}</summary><code>{path}<br/>{test}</code></details>}
 {r.step>=2&&<><details><summary><Terminal/>Reproduced the failure</summary>{proof}</details><p><b>Finding</b> · {problem}. {proof}</p></>}
 {r.step>=3&&<><p><b>Proposed fix</b> · {fix}.</p><pre><FileCode2/>{path}<br/><del>− {before}</del><br/><ins>+ {after}</ins><br/>{test} · regression coverage</pre></>}
 {r.write&&<small>✓ You approved this patch</small>}
 {r.step>=5&&<details><summary><Check/>Patched 2 files on the demo branch</summary>{path} · {test}</details>}
 {r.step>=6&&<details><summary><Check/>{total} tests passed</summary>Simulated regression suite · {test} passed · 0 failures</details>}
 {r.step>=7&&<p>The diff is limited to the implementation and its regression test. No new security findings in this sample.</p>}
 {r.pr&&<small>✓ You approved a draft PR</small>}
 {r.step===9&&<p><GitBranch/> Draft PR #{284-i} · {titles[i]} → main</p>}
 {gate(r)&&!done(r)&&<motion.div className="permission" initial={{opacity:.4}} animate={{opacity:1}}>
 <h3><ShieldCheck/>{r.step===3?'Allow changes to these two files?':'Open a draft pull request?'}</h3>
 <p>{r.step===3?'Apply the proposed patch and run the tests in this simulation.':'Share the simulated diff and test report for review. This will not merge anything.'}</p>
 <div><button className="allow" onClick={()=>update(r.step===3?{step:4,write:true}:{step:8,pr:true})}>{r.step===3?'Allow patch':'Create draft'}</button><button onClick={()=>update({stop:r.step===3?'Patch declined':'Draft declined'})}>Decline</button></div>
 </motion.div>}
 {running(r)&&<div className="working" role="status"><LoaderCircle/>{status(r)}…</div>}
 {done(r)&&<div className="finalReport"><h3>{status(r)} · Run report</h3><p>{summary(r)}</p><button onClick={()=>report(r)}><Download/>Save report</button></div>}
 {r.notes.map((entry,n)=><div key={n} className={entry.user?'bubble':'answer'}>{entry.text}</div>)}
 <div ref={end}/></div>
 {composer}</>}
 {history&&<div className="overlay"><button type="button" aria-label="Dismiss history" style={{position:"absolute",inset:0,width:"100%",height:"100%",background:"transparent"}} onClick={()=>show(false)}/><motion.div className="archives" initial={{x:-60}} animate={{x:0}} style={{position:"relative"}}>
 <h2>Task history<button aria-label="Close" onClick={()=>show(false)}><X/></button></h2>
 <button onClick={()=>open('')}><SquarePen/>New task</button>
 {runs.map(v=><button key={v.id} onClick={()=>open(v.id)}><div><b>{v.task}</b><small>{repos[v.repo]} · {status(v)}</small></div></button>)}
 <button onClick={()=>open('example')}>Example report · PR #284</button></motion.div></div>}
 </div>
}
