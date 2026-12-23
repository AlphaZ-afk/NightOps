/** Read-only projection of generic runner receipts. Unknown/malformed evidence never grants controls. */
const SHA = /^[0-9a-f]{40}$/
const HASH = /^[0-9a-f]{64}$/
const RUN = /^[0-9a-f]{32}$/
const REPO = /^https:\/\/github\.com\/[A-Za-z0-9][A-Za-z0-9-]{0,38}\/[A-Za-z0-9_.-]{1,100}$/
const PROFILE = new Set(['python-pytest','node-test'])
const STATES = new Set(['discovered','held','baseline_running','baseline_passed','candidate_running','candidate_verified'])
const obj = v => v && typeof v === 'object' && !Array.isArray(v) ? v : {}
const rows = v => Array.isArray(v) ? v.filter(x=>x&&typeof x==='object'&&!Array.isArray(x)) : []
const int = v => Number.isInteger(v) && v >= 0
export const validRunId = v => typeof v==='string' && RUN.test(v)
export const validBase = v => typeof v==='string' && SHA.test(v)
export const validDigest = v => typeof v==='string' && HASH.test(v)
export function validRepository(v){
 if(typeof v!=='string'||!REPO.test(v))return false
 const name=v.split('/').at(-1)
 return name!=='.'&&name!=='..'&&!name.toLowerCase().endsWith('.git')
}
export function safeText(value, max=260){
 if(typeof value!=='string')return ''
 return value.replace(/[\u0000-\u001f\u007f-\u009f]/g,' ')
   .replace(/https?:\/\/[^\s]+/gi,'[link omitted]')
   .replace(/(?:[A-Za-z]:[\\/]|\/(?:home|Users|root|tmp|var|etc)\/)[^\s]+/g,'[path omitted]')
   .replace(/\b(?:gh[pousr]_[A-Za-z0-9_]{10,}|gsk_[A-Za-z0-9_-]{10,}|sk-[A-Za-z0-9_-]{10,})\b/gi,'[credential omitted]')
   .replace(/\b(?:api[_ -]?key|token|secret|password|authorization)\s*[:=]\s*[^\s,;]+/gi,'[credential omitted]')
   .replace(/\bBearer\s+[A-Za-z0-9._~-]+/gi,'[credential omitted]').slice(0,max)
}
export function safeRelativePath(value){
 if(typeof value!=='string'||value.length>240||!(/^[A-Za-z0-9_.@+-]+(?:\/[A-Za-z0-9_.@+-]+)*$/).test(value))return null
 const pieces=value.split('/')
 return pieces.some(x=>x==='.'||x==='..'||x.toLowerCase()==='.git'||/^\.env(?:\.|$)/i.test(x))?null:value
}
export function recordedTime(value){
 if(typeof value!=='string'||!(/T.*(?:Z|[+-]\d\d:\d\d)$/).test(value))return null
 const ms=Date.parse(value)
 return Number.isFinite(ms)?new Date(ms).toISOString():null
}
export function eventProjection(event){
 const e=obj(event)
 const at=recordedTime(e.at_utc)
 const kind=safeText(e.kind,70)
 const status=safeText(e.status,50)
 if(!at||!kind)return null
 const stages={repository_discovery:'Repository scanner',binding_verified:'GitHub / Sonar binding',
  baseline_running:'Docker verification',baseline_tests:'Docker verification',baseline_hold:'Docker verification',
  candidate_running:'Docker verification',candidate_tests:'Docker verification',candidate_hold:'Docker verification',
  pr_gate_verified:'Independent PR quality gate'}
 return {at,kind,status,stage:Object.hasOwn(stages,kind)?stages[kind]:'Recorded checkpoint',detail:safeText(e.detail)||'No additional detail recorded.'}
}
export function testResult(value){
 const r=obj(value)
 if(!PROFILE.has(r.profile)||!['passed','failed'].includes(r.status))return null
 const bounded=r.network==='none'&&r.root_readonly===true&&r.no_host_mounts===true&&r.uid===65534
 const complete=bounded&&typeof r.timed_out==='boolean'&&typeof r.cleanup_ok==='boolean'&&validDigest(r.snapshot_sha256)
    &&typeof r.image_id==='string'&&/^sha256:[0-9a-f]{64}$/.test(r.image_id)&&int(r.passed_count)
    &&typeof r.duration_seconds==='number'&&Number.isFinite(r.duration_seconds)&&r.duration_seconds>=0
    &&(r.exit_code===null||Number.isInteger(r.exit_code))
 const passed=complete&&r.status==='passed'&&r.exit_code===0&&!r.timed_out&&r.cleanup_ok
 return {profile:r.profile,status:passed?'passed':complete&&r.status==='failed'?'failed':'unverified',
    passedCount:complete?r.passed_count:null,exitCode:complete?r.exit_code:null,duration:complete?r.duration_seconds:null,
    network:bounded?'none':null,noHostMounts:bounded?true:null,cleanup:complete?r.cleanup_ok:null,timedOut:complete?r.timed_out:null,
    snapshot:complete?r.snapshot_sha256:null,image:complete?r.image_id:null}
}
export function snapshotProjection(value){
 const v=obj(value)
 if(!validRunId(v.id)||!validRepository(v.repository_url)||!validBase(v.base_commit)||!validDigest(v.manifest_sha256)
   ||(v.schema_version!==undefined&&v.schema_version!==1))return null
 const mode=['read_only','offline_test','fixture'].includes(v.mode)?v.mode:'unknown'
 const status=STATES.has(v.status)?v.status:'unknown'
 const profiles=rows(v.test_profiles).filter(p=>PROFILE.has(p.id)).map(p=>({
   id:p.id,status:p.status==='supported'?'supported':'held',paths:Array.isArray(p.paths)?p.paths.map(safeRelativePath).filter(Boolean):[],
   reason:safeText(p.reason)}))
 const candidates=rows(v.candidate_paths).map(c=>({path:safeRelativePath(c.path),sourceSha:c.source_sha256}))
   .filter(c=>c.path&&validDigest(c.sourceSha))
 const baseline=rows(v.baseline_results).map(testResult).filter(Boolean)
 const candidateResults=rows(v.candidate_results).map(testResult).filter(Boolean)
 const candidate=obj(v.candidate)
 const boundCandidate=candidates.some(c=>c.path===candidate.target_path&&c.sourceSha===candidate.source_sha256)
    &&validDigest(candidate.candidate_sha256)&&validDigest(candidate.patch_sha256)
 const binding=obj(v.binding)
 const bindingVerified=binding.status==='verified'&&binding.repository_url===v.repository_url
    &&binding.base_commit===v.base_commit&&binding.analysis_revision===v.base_commit&&binding.permission==='read_only'
    &&recordedTime(binding.checked_utc)
 const pr=obj(v.pr_gate)
 const prBound=boundCandidate&&pr.status==='verified'&&pr.evidence_mode==='live_read_only_api'
   &&pr.repository===v.repository_url.replace('https://github.com/','')&&pr.base_sha===v.base_commit
   &&int(pr.pr_number)&&pr.pr_number>0&&validBase(pr.head_sha)&&pr.head_sha!==v.base_commit
   &&pr.sonar_gate==='OK'&&pr.merge_performed===false&&recordedTime(pr.observed_at)
   &&pr.candidate_patch_sha256===candidate.patch_sha256&&pr.candidate_source_sha256===candidate.candidate_sha256
   &&obj(pr.sonar_pr_analysis).sha===pr.head_sha&&obj(pr.quality_workflow).head_sha===pr.head_sha
   &&obj(pr.offline_workflow).head_sha===pr.head_sha
 const events=rows(v.events).map(eventProjection).filter(Boolean)
 return {id:v.id,repo:v.repository_url,base:v.base_commit,manifest:v.manifest_sha256,mode,status,profiles,candidates,baseline,candidateResults,
   stacks:Array.isArray(v.stacks)?v.stacks.filter(s=>typeof s==='string').map(s=>safeText(s,60)).slice(0,20):[],
   limitations:Array.isArray(v.limitations)?v.limitations.filter(s=>typeof s==='string').map(s=>safeText(s)).slice(0,20):[],
   events,binding:bindingVerified?{status:'verified',checked:recordedTime(binding.checked_utc),revision:binding.analysis_revision,project:safeText(binding.sonar_project,100)}:null,
   pr:prBound?{number:pr.pr_number,head:pr.head_sha,base:pr.base_sha,checked:recordedTime(pr.observed_at)}:null,
   candidate:boundCandidate?{path:candidate.target_path,sourceSha:candidate.source_sha256,contentSha:candidate.candidate_sha256,patchSha:candidate.patch_sha256,provenance:safeText(candidate.provenance)}:null}
}
export function allTestsPassed(results,profiles){
 const expected=profiles.filter(p=>p.status==='supported').map(p=>p.id)
 return expected.length>0&&expected.length===profiles.length&&new Set(expected).size===expected.length&&results.length===expected.length
    &&expected.every(id=>results.filter(r=>r.profile===id&&r.status==='passed').length===1)
}
export function capabilities(snapshot){
 if(!snapshot||!['read_only','offline_test'].includes(snapshot.mode))return {baseline:false,patch:false,binding:false,verified:false,pr:false}
 const baseline=allTestsPassed(snapshot.baseline,snapshot.profiles)
 const supported=snapshot.profiles.length>0&&snapshot.profiles.every(p=>p.status==='supported')
 const busy=['baseline_running','candidate_running'].includes(snapshot.status)
 const verified=snapshot.status==='candidate_verified'&&baseline&&!!snapshot.candidate&&allTestsPassed(snapshot.candidateResults,snapshot.profiles)
 return {baseline:snapshot.status==='discovered'&&supported,patch:snapshot.status==='baseline_passed'&&baseline&&snapshot.candidates.length>0,
   binding:!busy&&['discovered','baseline_passed','candidate_verified'].includes(snapshot.status)&&!snapshot.binding,
   verified,pr:verified&&!!snapshot.binding}
}
export function discoverRequest(repository,base,confirmed){
 if(!validRepository(repository)||!validBase(base)||confirmed!==true)return null
 return {repository_url:repository,base_commit:base,read_only_confirmed:true}
}
export function replacementRequest(snapshot,path,original,replacement,confirmed){
 const selected=snapshot?.candidates.find(c=>c.path===path)
 if(!capabilities(snapshot).patch||!selected||confirmed!==true||typeof original!=='string'||typeof replacement!=='string'
    ||!original.trim()||!replacement.trim()||original===replacement||new TextEncoder().encode(original).length>16000
    ||new TextEncoder().encode(replacement).length>16000)return null
 return {manifest_sha256:snapshot.manifest,approve_patch:true,target_path:selected.path,
    original_text:original,replacement_text:replacement,source_sha256:selected.sourceSha}
}

export function prReadRequest(snapshot,number,head,confirmed){
 if(!capabilities(snapshot).pr||confirmed!==true||!validBase(head)||head===snapshot.base||typeof number!=='string'||!/^\d{1,9}$/.test(number)||Number(number)<=0)return null
 return {manifest_sha256:snapshot.manifest,approve_pr_read:true,pr_number:Number(number),head_sha:head}
}