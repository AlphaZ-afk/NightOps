'use client'
import {useEffect,useState,Fragment} from 'react'
import {Moon,ArrowUpRight,Menu,X,Zap,GitBranch,CodeXml,ShieldCheck,FlaskConical,GitPullRequest,Boxes} from 'lucide-react'

import {motion,useReducedMotion,useScroll,useTransform,useInView} from 'framer-motion'
import {ScanLine,Workflow,ClipboardCheck,Pause,Play,ChevronRight,Check} from 'lucide-react'
import {useRef} from 'react'

const fleet=[
 ['Scanner',ScanLine,'Finds retry loops, outdated dependencies and failing tests.','4 findings'],
 ['Planner',Workflow,'Ranks the findings by impact and narrows the patch to one issue.','Issue #42 selected'],
 ['Developer',CodeXml,'Adds a retry limit and a test for a server that stays offline.','2 files changed'],
 ['QA',FlaskConical,'Runs the regression suite against the proposed patch.','48 tests passed'],
 ['Security',ShieldCheck,'Checks the diff for unsafe access and new dependency risks.','No new findings'],
 ['Reviewer',ClipboardCheck,'Compares the diff with the issue and leaves the final decision to you.','PR #284 ready']
] as const
const traces=[
 ['src/client.ts','Timeout after 10s','Retry limit missing','Issue #42 opened'],
 ['Impact   /   High','Scope   /   API client','Risk   /   Low','Assign to Developer'],
 ['src/client.ts','− while (failed) {','+ while (failed && tries < 3) {','+   tries += 1'],
 ['client.test.ts','✓ Stops after three attempts','✓ Returns on first success','✓ Handles offline upstream'],
 ['fix/issue-42 → main','+ 12 additions   − 3 deletions','✓ Quality gate passed','Waiting for approval']
]
function Reveal({children,id,still}:{children:React.ReactNode,id:string,still:boolean}){
 return <motion.div id={id} className="story" initial={false} whileInView={{opacity:1,y:0}} animate={still?{opacity:1,y:0}:{opacity:0,y:55}} viewport={{once:true,amount:.08}} transition={{duration:.8,ease:[.22,1,.36,1]}}>{children}</motion.div>
}
function Universe({still}:{still:boolean}){
 return <div className="dust" aria-hidden>{Array.from({length:55},(_,i)=><motion.div key={i} style={{left:(i*83%101)+'%',top:(i*i*13%103)+'%'}} animate={still?{opacity:.38}:{y:[8,-74],opacity:[0,.65,0]}} transition={{duration:5+i%8,delay:-i*.83,repeat:Infinity}}/>)}</div>
}
// Deterministic geometry keeps the server and browser skies aligned.
function noise(i:number){
 const n=Math.sin(i*127.1+311.7)*43758.545
 return n-Math.floor(n)
}
function Stars({still}:{still:boolean}){
 return <div className="cosmos" aria-hidden>
 {[0,1,2].map(k=><motion.div className="starsheet" key={k}
 style={{boxShadow:Array.from({length:230},(_,i)=>{
 const j=i+300*k
 return (noise(j)*108).toFixed(3)+'vw '+(noise(j+900)*108).toFixed(3)+'vh 0 '+(i%31===0?'.6px':'0')+' rgba(211,225,255,'+(.25+noise(j+1900)*.73).toFixed(2)+')'
 }).join(',')}}
 animate={still?{opacity:.8,x:0,y:0}:{opacity:[.45,1,.55,.9,.45],x:[0,-36,0],y:[0,-22,0]}}
 transition={{duration:14+k*7,repeat:Infinity,ease:'easeInOut'}}/>)}
 {Array.from({length:17},(_,i)=><motion.div key={i} className="spark" style={{left:(noise(i+99)*100).toFixed(2)+'%',top:(noise(i+81)*95).toFixed(2)+'%'}} animate={still?{opacity:.6}:{opacity:[.18,1,.18],scale:[.4,1,.4]}} transition={{duration:3+i%4,delay:-i*.67,repeat:Infinity}}/>)}
 {!still&&[0,1,2,3].map(i=><motion.div key={i} className="meteor" style={{left:[23,96,55,80][i]+'%',top:[4,34,0,2][i]+'%'}} initial={{opacity:0}} animate={{x:[0,-360],y:[0,180],opacity:[0,1,0]}} transition={{duration:1.5,repeat:Infinity,repeatDelay:10,delay:i*2.9,ease:'easeOut'}}/>)}
 </div>
}
const hills=Array.from({length:5},(_,k)=>{
 const pts=Array.from({length:601},(_,i)=>{
 const x=i*2,edge=Math.abs(x-600)/600
 const height=118+k*39-edge*(110+k*15)+(18+edge*20)*Math.sin(x*.011+3*k)+11*Math.sin(x*.035+k)+5*Math.sin(x*.09+k)+noise(i+900*k)*6
 return [x,Math.round(height)]
 })
 const trees=pts.map(([x,y],i)=>{
 const h=Math.round((4+noise(i+k)*19)*(k-1)*Math.pow(Math.abs(x-600)/600,2))
 return h<3?'':'M'+x+' '+(y-h)+'l-'+Math.ceil(h*.14)+' '+(h+8)+'h'+Math.ceil(h*.28)+'Z'
 }).join('')
 return 'M'+pts.map(p=>p.join(' ')).join('L')+'V400H0Z'+trees
})
function Aurora({active}:{active:boolean}){
 return <svg className="ribbons" viewBox="0 0 1440 400" preserveAspectRatio="none">
 <defs><linearGradient id="skyline"><stop stopColor="#80baff"/><stop offset=".23" stopColor="#64ddff"/><stop offset=".53" stopColor="#909eff" stopOpacity=".12"/><stop offset=".82" stopColor="#93d6ff"/><stop offset="1" stopColor="#608bff"/></linearGradient></defs>
 {[0,1].map(k=><motion.g key={k} animate={active?{x:[-42,40,-42],y:[-12,14,-12],scaleY:[1,1.22,1]}:{x:0,y:0}} transition={{duration:14+6*k,ease:'easeInOut',repeat:Infinity}}>
 {Array.from({length:29},(_,i)=><path key={i} d={'M-110 '+(110+i*4+k*30)+' C280 '+(360-i*2)+' 450 '+(16+i*6)+' 740 '+(202+i*2)+' S1110 '+(425-i*6)+' 1550 '+(80+i*4+k*42)} stroke="url(#skyline)" strokeWidth={k?3:.85} opacity={.22-i*.006} fill="none"/>)}
 </motion.g>)}
 </svg>
}
export function Landscape({still}:{still:boolean}){
 const {scrollY}=useScroll()
 const rise=useTransform(scrollY,[0,900],[0,145])
 const ref=useRef<HTMLDivElement>(null)
 const active=useInView(ref)&&!still
 return <div className="scenery" ref={ref} aria-hidden>
 <Stars still={!active}/><Aurora active={active}/>
 {[0,1].map(i=><motion.div key={i} className={'veil veil'+i} animate={!active?{opacity:.45}:{x:['-10%','12%','-10%'],scaleY:[.8,1.2,.8],opacity:[.38,.85,.38]}} transition={{duration:12+i*7,repeat:Infinity,ease:'easeInOut'}}/>)}
 <motion.div className="lunar" style={{y:still?0:rise}}>
 <motion.div className="moonlight" animate={active?{scale:[.9,1.12,.9],opacity:[.52,.95,.52]}:{opacity:.7}} transition={{repeat:Infinity,duration:8}}/>
 <svg viewBox="0 0 160 160">
 <defs>
 <radialGradient id="luna" cx=".22" cy=".78" r=".78"><stop stopColor="#fffef2"/><stop offset=".55" stopColor="#d3e6ff"/><stop offset="1" stopColor="#80a6fd"/></radialGradient>
 <mask id="phase"><circle cx="80" cy="80" r="72" fill="white"/><circle cx="108" cy="56" r="70" fill="black"/></mask>
 </defs>
 <circle cx="80" cy="80" r="72" fill="#152451" opacity=".44"/>
 <g mask="url(#phase)"><circle cx="80" cy="80" r="72" fill="url(#luna)"/>
 {Array.from({length:150},(_,i)=><circle key={i} cx={Math.round(noise(i)*155)} cy={Math.round(noise(i+101)*150)} r={i%11===0?5:1.6} fill="#5f81c9" opacity=".09"/>)}</g>
 </svg></motion.div>
 <svg className="ranges" viewBox="0 0 1200 400" preserveAspectRatio="none">
 {hills.map((d,i)=><motion.path key={i} d={d} fill={['#586fb8','#394f90','#202f68','#101d42','#050b20'][i]} initial={{y:0}} animate={active?{y:[0,10-i*2,0]}:{y:0}} transition={{duration:12+i,repeat:Infinity,ease:'easeInOut'}}/>)}
 </svg>
 <div className="lake">{[0,1,2].map(k=><motion.div className="ripples" key={k} style={{boxShadow:Array.from({length:66},(_,i)=>{const j=k*70+i;return Math.round((noise(j)-.5)*(35+i*2))+'px '+(i*2)+'px 1px rgba(192,217,255,'+(.6*noise(j+10)).toFixed(2)+')'}).join(',')}} animate={active?{x:[-8,8,-8],opacity:[.3,1,.3]}:{opacity:.6}} transition={{duration:3+k,repeat:Infinity}}/>)}</div>
 </div>
}
const links=['Overview','How it works','Agent fleet','Use cases','Workspace tour']
const flow=[
 ['Scan','When a request times out, the client calls the same endpoint again. The loop has no exit if the service stays offline.','The fourth request is the clue.'],
 ['Plan','Of four findings, the planner puts this one first. A single outage can tie up every worker waiting for a response.','Issue #42 takes priority.'],
 ['Develop','The patch caps the client at three attempts. It lives on a separate branch so the main branch stays untouched.','A limit, in two lines.'],
 ['Test','QA keeps the upstream service offline and counts each request. After the third failure the client returns an error.','48 tests passed.'],
 ['Review','The reviewer checks the retry limit against the original issue. You get the diff, test output and security findings together.','PR #284 is yours to review.']]
const cases=[
 ['Reliability','The API that never answers.','A stalled endpoint keeps the worker busy long after the caller gives up.','Limit attempts to three, then return the error.','3 attempts','No fourth request','atlas-api'],
 ['Checkout','Two clicks. One order.','A second click lands while the first payment request is still in flight.','Lock the submit action while payment is pending and replay the double click.','1 order','Duplicate blocked','web-console'],
 ['Security','The token that outlived logout.','An unexpired token can still pass validation after a user signs out.','Hold the patch for review until a test proves that revoked tokens are rejected.','Review held','Revocation test missing','auth-core']]
function Silk({still,variant}:{still:boolean,variant:number}){
 return <svg className="silk" viewBox="0 0 600 290" preserveAspectRatio="none" aria-hidden>
 <defs><linearGradient id="glacier"><stop stopColor="#808afa"/><stop offset=".45" stopColor="#c5efff"/><stop offset=".68" stopColor="#4bafff"/><stop offset="1" stopColor="#a2bcff"/></linearGradient></defs>
 {[0,1].map(k=><motion.g key={k} animate={still?{y:0}:{y:[0,k?-15:16,0],scaleY:[1,1.13,1]}} transition={{repeat:Infinity,duration:6+k*3,ease:'easeInOut'}}>
 {Array.from({length:32},(_,i)=>{
 const v=i*3, h=variant*65
 const d='M-30 '+(145+v*.5)+' C140 '+(k?260-v:300-v)+' 175 '+(k?20+v+h: -70+v+h)+' 310 '+(k?165-v*.6:78+v)+' S490 '+(k?320-v-h:350-v-h)+' 630 '+(94+v*.7)
 return <path key={i} d={d} stroke="url(#glacier)" fill="none" strokeWidth=".9" opacity={.68-i*.017}/>
 })}</motion.g>)}
 </svg>
}
const stack=[['GitHub',GitBranch],['TypeScript',CodeXml],['Python',Boxes],['Go',Zap],['SonarQube',ShieldCheck],['Testing',FlaskConical]] as const
function Timeline({still,step,select}:{still:boolean,step:number,select:(i:number)=>void}){
 return <div className="signal">
 <svg viewBox="0 0 1000 136" preserveAspectRatio="none" aria-hidden>
 <defs><linearGradient id="flux" x2="0" y2="1"><stop stopColor="#6cbfff" stopOpacity=".75"/><stop offset="1" stopColor="#487aff" stopOpacity="0"/></linearGradient></defs>
 {Array.from({length:200},(_,i)=>{
 const x=i*5
 const amp=6+Math.abs(Math.sin(i*2.44))*50*Math.pow(Math.cos(i*Math.PI/40),4)
 const h=Math.round(amp*(i/40<step+.52?1:.36))
 return <motion.rect key={i} x={x} width="2" rx="1" fill="url(#flux)" initial={false} animate={{height:h*2,y:68-h}} transition={{delay:still?0:i*.001,duration:still?0:.45}}/>
 })}
 <path d="M0 68H1000" stroke="#badeff" opacity=".25"/>
 <motion.path d="M0 68H1000" stroke="#99d9ff" strokeWidth="2" initial={false} animate={{pathLength:step/4}} transition={{duration:still?0:.65}}/>
 </svg>
 {flow.map(([name],i)=><button key={name} aria-label={'Show '+name} aria-pressed={step===i} style={{left:i*25+'%'}} onClick={()=>select(i)}>{step===i&&!still&&<motion.div animate={{scale:[1,3.5],opacity:[.9,0]}} transition={{repeat:Infinity,duration:2}}/>}</button>)}
 </div>
}
function Brand(){return <a className="word" href="#overview"><Moon fill="white"/>NightOps</a>}
export default function Landing(){
 const [open,set]=useState(false),[step,pick]=useState(0)
 const [scene,selectScene]=useState(0)
 const preference=useReducedMotion()
 const [ready,setReady]=useState(false)
 useEffect(()=>setReady(true),[])
 const reduce=ready && preference
 const [paused,freeze]=useState(false),[agent,choose]=useState(0),[running,setAuto]=useState(true)
 const still=!!reduce||paused
 const auto=running&&!still
 const demo=useRef<HTMLDivElement>(null)
 const visible=useInView(demo)
 const {scrollYProgress}=useScroll()
 const lift=useTransform(scrollYProgress,[0,.24],[0,-80])
 useEffect(()=>{
  if(!auto||!visible)return
  const id=setTimeout(()=>pick(n=>(n+1)%5),6000)
  return ()=>clearTimeout(id)
 },[auto,step,visible])
 return <div className={still?"landing stopped":"landing"} id="overview"><Stars still={still}/>
 <div className="frame">
 <div className="mast"><Brand/><div className={'links '+(open?'shown':'')}>{links.map(l=><a key={l} href={'#'+l.toLowerCase().replaceAll(' ','-')} onClick={()=>set(false)}>{l}</a>)}</div>
 <a className="pill" href="#demo">Open demo</a><button aria-label="Menu" aria-expanded={open} onClick={()=>set(!open)}>{open?<X/>:<Menu/>}</button></div>
 <div className="sky">
 <Landscape still={still}/>
 {!reduce&&<button className="freeze" aria-label={paused?'Play animations':'Pause animations'} onClick={()=>freeze(!paused)}>{paused?<Play/>:<Pause/>}</button>}
 <motion.div className="pitch" style={{y:still?0:lift}}><div className="tag"><Zap/> Autonomous engineering</div>
 <motion.h1 initial={still?false:{opacity:.2,y:28}} animate={{opacity:1,y:0}} transition={{duration:1.1}}>Your engineering team<br/><em>never sleeps.</em></motion.h1>
 <p>NightOps agents scan your code, fix issues and run tests overnight. You review the pull requests in the morning.</p>
 <a href="#workspace" className="pill">Open agent workspace <ArrowUpRight/></a></motion.div>
 <div className="stack">{stack.map(([l,I])=><div key={l}><I/>{l}</div>)}</div>
 </div></div>
 <Reveal id="how-it-works" still={still}>
 <div className="kicker">01   /   Night shift   ·   atlas-api</div>
 <h2>A timeout at <em>11:04 pm.</em></h2>
 <p>A service goes offline. The client retries forever. Follow the sixteen minutes between the first alert and a patch ready for review.</p>
 <div className="consoleDemo" ref={demo}>
 <div className="bar"><GitBranch/> RUN-902 <code> / NIGHT SHIFT DEMO</code><button aria-label={auto?'Pause walkthrough':'Play walkthrough'} onClick={()=>setAuto(!auto)}>{auto?<Pause/>:<Play/>}</button></div>
 <Timeline step={step} still={still||!visible} select={i=>{setAuto(false);pick(i)}}/><div className="chronicle"><div className="journey">{flow.map(([name],i)=><button key={name} aria-pressed={step===i} onClick={()=>{setAuto(false);pick(i)}}><code>{['23:04','23:06','23:12','23:16','23:20'][i]}</code>{name}{i===step&&<motion.div className="underlineStep" layoutId="activeStep"/>}</button>)}</div>
 <motion.div className="readout" key={step} initial={still?false:{opacity:0,y:12}} animate={{opacity:1,y:0}}>
 <div><div className="kicker">{['23:04','23:06','23:12','23:16','23:20'][step]} / {['Scanner','Planner','Developer','QA + Security','Reviewer'][step]}</div><h3>{flow[step][2]}</h3><p>{flow[step][1]}</p><button className="advance" onClick={()=>{setAuto(false);pick((step+1)%5)}}>{step===4?'Replay incident':'Next · '+flow[(step+1)%5][0]}<ChevronRight/></button></div>
 <div className={step===2?"sample patch":"sample"}>{traces[step].map((line,i)=><motion.div key={line} initial={still?false:{opacity:0,x:12}} animate={{opacity:1,x:0}} transition={{delay:i*.13}}><code>0{i+1}</code>{line}</motion.div>)}</div>
 </motion.div></div>
 {auto&&visible&&<motion.div key={'tick'+step} className="tick" initial={{scaleX:0}} animate={{scaleX:1}} transition={{duration:6,ease:'linear'}}/>}
 </div></Reveal>
 <Reveal id="agent-fleet" still={still}>
 <div className="duo"><div><div className="kicker">02 / Agent fleet</div><h2>Behind the<br/><em>pull request.</em></h2>
 <p>Six agents worked on PR #284. Select one to see what it found, changed or verified.</p>
 <motion.div className="agentBio" key={agent} initial={still?false:{opacity:0,x:-15}} animate={{opacity:1,x:0}}><h3>{fleet[agent][0]}</h3><p>{fleet[agent][2]}</p><div className="result"><Check/>{fleet[agent][3]}</div></motion.div></div>
 <div className="galaxy"><Universe still={still}/><div className="nucleus"><Moon fill="white"/></div>
 <motion.div className="relay" initial={false} animate={{rotate:agent*60}} transition={{duration:still?0:.75,ease:[.22,1,.36,1]}}>{!still&&<motion.div animate={{top:['96%','0%'],opacity:[0,1,0]}} transition={{duration:2.5,repeat:Infinity}}/>}</motion.div>
 {[1,2,3].map(i=><motion.div className="orbit" key={i} style={{width:i*25+'%'}} animate={{rotate:still?0:360}} transition={{repeat:Infinity,duration:10+i*5,ease:'linear'}}/>)}
 {fleet.map(([name,Icon],i)=>{let a=i*Math.PI/3-Math.PI/2
 return <button key={name} style={{left:(50+37.5*Math.cos(a)).toFixed(3)+'%',top:(50+37.5*Math.sin(a)).toFixed(3)+'%'}} aria-pressed={i===agent} onClick={()=>choose(i)}><Icon/>{name}</button>})}</div></div>
 </Reveal>
 <Reveal id="use-cases" still={still}>
 <div className="kicker">03 / Case files</div>
 <h2>Three bugs. <em>Three different calls.</em></h2>
 <div className="caseLayout"><div className="caseTabs">{cases.map(([name,title],i)=><button aria-pressed={scene===i} key={name} onClick={()=>selectScene(i)}><div><div className="kicker">0{i+1} / {name}</div><h3>{title}</h3></div><ArrowUpRight/></button>)}</div>
 <motion.div className="fileView" key={scene} initial={still?false:{opacity:0,y:14}} animate={{opacity:1,y:0}} transition={{duration:.55}}>
 <div className="bar"><GitBranch/>{cases[scene][6]}<code>EXAMPLE</code></div>
 <div className="artwork"><Silk variant={scene} still={still}/><div className="verdict">{cases[scene][4]}<small>{cases[scene][5]}</small></div></div>
 <div className="finding"><p>{cases[scene][2]}</p><p>{cases[scene][3]}</p></div>
 </motion.div></div></Reveal>
 <Reveal id="workspace-tour" still={still}>
 <div className="kicker">04 / Your morning brief</div>
 <h2>Your <em>7 am</em> handoff.</h2>
 <p>One patch is ready. Three findings remain in the backlog. Review the change to atlas-api before it reaches your main branch.</p>
 <div className="morning">
 <div className="report"><div className="bar"><Moon/> Shift report <code>DEMO / atlas-api</code></div>
 <div className="reportBody"><div className="kicker">Repository health · 12 weeks</div>
 <h3>96 / 100</h3>
 <svg viewBox="0 0 400 115" role="img" aria-label="Example health score rising from 72 to 96">
 <defs><linearGradient id="mist" x2="0" y2="1"><stop stopColor="#90cfff" stopOpacity=".45"/><stop offset="1" stopColor="#6f87ff" stopOpacity="0"/></linearGradient></defs>
 <path d="M0 90L36 82L72 89L108 62L144 68L180 44L216 50L252 30L288 38L324 26L360 31L397 8V115H0Z" fill="url(#mist)"/>
 <motion.path d="M0 90L36 82L72 89L108 62L144 68L180 44L216 50L252 30L288 38L324 26L360 31L397 8" fill="none" stroke="#b5e4ff" strokeWidth="2" initial={{pathLength:still?1:0}} whileInView={{pathLength:1}} transition={{duration:2}}/></svg>
 {['4 issues discovered','48 tests passed','1 pull request awaiting review'].map((l,i)=><motion.div className="result" key={l} initial={still?false:{opacity:0,x:18}} whileInView={{opacity:1,x:0}} transition={{delay:i*.18}}><Check/>{l}</motion.div>)}<a href="#review-284" className="reviewLink">Review PR #284 <ArrowUpRight/></a></div></div>
 <div className="guide">{[
 ['Choose a repository','Pick one of six sample codebases. Each has a different reproducible issue, from a retry loop to a duplicate checkout.'],
 ['Investigate or fix','Investigate stops at a diagnosis and a proposed change. Fix asks before applying the patch and running simulated tests.'],
 ['Follow the evidence','Expand the plan and command results in the conversation. Ask about files, evidence or status without interrupting the run.'],
 ['Decide what happens next','Review the diff and allow or decline the patch. If the checks pass, decide separately whether to open a draft pull request.'],
 ['Return to a task','History is stored in this browser. Simulations advance while the workspace is open. You can pause, resume or stop a run and save a text report.']
 ].map(([label,detail],i)=><details key={label} open={i===0}><summary>{label}</summary><p>{detail}</p></details>)}</div>
 </div></Reveal>
 <Reveal id="integrations" still={still}>
 <div className="eclipse"><Universe still={still}/><motion.div className="horizon" initial={still?false:{y:75}} whileInView={{y:0}} transition={{duration:1.8}}/>
 <div className="kicker">05 / Agent workspace</div>
 <h2>Take the <em>night shift.</em></h2><p>Check local TypeScript, plan SonarQube repairs or open a saved report. You decide whether to export a patch.</p>
 <a href="#workspace" className="pill">Open NightOps <ArrowUpRight/></a></div></Reveal>
 <div className="mast"><Brand/><a href="#overview">Back to top ↑</a></div>
 </div>
}





