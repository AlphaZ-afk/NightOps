/** SYNTHETIC fixture contracts only; never model or remote execution. */
import test from 'node:test'
import assert from 'node:assert/strict'
import {validRepository,validBase,validRunId,validDigest,safeText,safeRelativePath,recordedTime,eventProjection,testResult,
 snapshotProjection,allTestsPassed,capabilities,discoverRequest,replacementRequest,prReadRequest} from './genericActivity.mjs'
const ID='a'.repeat(32),BASE='b'.repeat(40),HASH='c'.repeat(64),OTHER='d'.repeat(64)
const AT='2026-12-24T03:09:00+05:30'
const REPO='https://github.com/example/project'
const profile={id:'python-pytest',paths:['tests'],status:'supported',reason:null}
const testRow={profile:'python-pytest',status:'passed',passed_count:12,exit_code:0,duration_seconds:4,timed_out:false,cleanup_ok:true,
 snapshot_sha256:HASH,image_id:'sha256:'+HASH,network:'none',root_readonly:true,no_host_mounts:true,uid:65534}
const raw=()=>({schema_version:1,id:ID,repository_url:REPO,base_commit:BASE,manifest_sha256:HASH,mode:'read_only',status:'discovered',
 test_profiles:[profile],candidate_paths:[{path:'src/main.py',source_sha256:HASH}],stacks:['Python'],limitations:['No live inference'],
 events:[{at_utc:AT,kind:'discovery',status:'completed',detail:'Pinned manifest recorded.'}]})
const baseline=()=>({...raw(),mode:'offline_test',status:'baseline_passed',baseline_results:[testRow]})
const candidate=()=>({...baseline(),status:'candidate_verified',candidate_results:[testRow],candidate:{target_path:'src/main.py',source_sha256:HASH,
 candidate_sha256:OTHER,patch_sha256:HASH,provenance:'operator-supplied structured replacement; not AI output'}})

test('exact repository/base/run validation',()=>{
 assert(validRepository(REPO))
 for(const url of ['https://github.com/x/y?token=x','https://example.com/x/y','http://github.com/x/y','https://user@github.com/x/y',
   'https://github.com/x/..','https://github.com/x/project.git','https://github.com/x/y/z',null])assert(!validRepository(url))
 assert(validBase(BASE));assert(!validBase(BASE.toUpperCase()));assert(!validBase(null))
 assert(validRunId(ID));assert(!validRunId('../x'));assert(validDigest(HASH));assert(!validDigest('bad'))
 assert.equal(discoverRequest(REPO,BASE,false),null)
 assert.deepEqual(discoverRequest(REPO,BASE,true),{repository_url:REPO,base_commit:BASE,read_only_confirmed:true})
})

test('display sanitization and relative paths',()=>{
 const clean=safeText('token=abcdef Bearer abcdef gsk_abcdefghijklmnop https://other.test/key C:\\Users\\name\\file /home/user/doc\u0000')
 for(const privateText of ['abcdef','gsk_','other.test','Users','/home/user','\u0000'])assert(!clean.includes(privateText))
 assert.equal(safeText(null),''); assert.equal(safeText('abcdef',3),'abc')
 assert.equal(safeRelativePath('src/main.py'),'src/main.py')
 for(const p of ['../x','/root/x','a/../x','C:/x','a/.git/config','.env','a/.env.production','x\\y','',null])assert.equal(safeRelativePath(p),null)
})

test('no invented time or event text',()=>{
 assert.equal(recordedTime(AT),'2026-12-23T21:39:00.000Z')
 assert.equal(recordedTime('2026-12-24T03:09:00'),null);assert.equal(recordedTime('bad'),null)
 assert.equal(eventProjection({kind:'run',status:'ok'}),null)
 assert.equal(eventProjection({at_utc:AT,kind:'',status:'ok'}),null)
 assert.equal(eventProjection({at_utc:AT,kind:'run'}).detail,'No additional detail recorded.')
 assert.equal(eventProjection({at_utc:AT,kind:'constructor'}).stage,'Recorded checkpoint')
 assert.equal(eventProjection({at_utc:AT,kind:'repository_discovery'}).stage,'Repository scanner')
})

test('projection gives real evidence and ignores arbitrary fields',()=>{
 const r=raw();r.api_key='gsk_abcdefghijklmnop';r.events.push({kind:'bogus'});r.candidate_paths.push({path:'../x',source_sha256:HASH})
 const s=snapshotProjection(r);assert.equal(s.events.length,1);assert.equal(s.candidates.length,1)
 assert(!JSON.stringify(s).includes('api_key'));assert.equal(s.repo,REPO)
 assert.deepEqual(capabilities(s),{baseline:true,patch:false,binding:true,verified:false,pr:false})
 for(const changed of [{id:'bad'},{base_commit:'bad'},{manifest_sha256:null},{repository_url:'https://outside.test/x'},{schema_version:2}]){
  assert.equal(snapshotProjection({...r,...changed}),null)
 }
})

test('invalid and held profiles refuse actions',()=>{
 const r=raw();r.test_profiles=[{...profile,status:'held',reason:'No configured runner'}, {id:'shell-exec',status:'supported'}]
 r.status='held';const s=snapshotProjection(r)
 assert.equal(s.profiles.length,1);assert.equal(s.profiles[0].reason,'No configured runner')
 assert.deepEqual(capabilities(s),{baseline:false,patch:false,binding:false,verified:false,pr:false})
 assert.equal(capabilities(snapshotProjection({...raw(),mode:'fixture'})).baseline,false)
 assert.equal(capabilities(snapshotProjection({...raw(),test_profiles:[profile,{id:'node-test',status:'held'}]})).baseline,false)
 assert.equal(capabilities(snapshotProjection({...raw(),status:'baseline_running'})).binding,false)
 assert.equal(capabilities(snapshotProjection({...raw(),mode:'unknown'})).baseline,false)
 assert.equal(capabilities(null).verified,false)
})

test('test result needs all guarded evidence',()=>{
 assert.equal(testResult(testRow).status,'passed')
 for(const change of [{network:'host'},{uid:0},{root_readonly:false},{no_host_mounts:false},{exit_code:1},{timed_out:true},{cleanup_ok:false},
   {snapshot_sha256:'bad'},{image_id:'bad'},{passed_count:-1},{duration_seconds:NaN}]){
  assert.equal(testResult({...testRow,...change}).status,'unverified')
 }
 assert.equal(testResult({...testRow,profile:'shell'}),null)
 assert.equal(testResult({...testRow,status:'failed',exit_code:1}).status,'failed')
 assert(allTestsPassed([testResult(testRow)],[profile]))
 assert(!allTestsPassed([testResult(testRow),testResult(testRow)],[profile]))
 assert(!allTestsPassed([],[]))
})

test('explicit structured replacement only after exact baseline evidence',()=>{
 const s=snapshotProjection(baseline())
 assert(capabilities(s).patch)
 assert.deepEqual(replacementRequest(s,'src/main.py','old','new',true),{manifest_sha256:HASH,approve_patch:true,target_path:'src/main.py',original_text:'old',replacement_text:'new',source_sha256:HASH})
 for(const args of [['src/main.py','old','new',false],['other.py','old','new',true],['src/main.py','old','old',true],['src/main.py','', 'new',true],['src/main.py','old','x'.repeat(16001),true]])assert.equal(replacementRequest(s,...args),null)
 const fail=snapshotProjection({...baseline(),baseline_results:[{...testRow,cleanup_ok:false}]})
 assert(!capabilities(fail).patch);assert.equal(replacementRequest(fail,'src/main.py','old','new',true),null)
})

test('verified candidate is not inferred from status alone',()=>{
 assert(capabilities(snapshotProjection(candidate())).verified)
 for(const change of [{candidate:null},{candidate:{...candidate().candidate,source_sha256:OTHER}},{candidate_results:[]},{baseline_results:[]}]){
  assert(!capabilities(snapshotProjection({...candidate(),...change})).verified)
 }
 assert(!capabilities(snapshotProjection({...candidate(),mode:'fixture'})).verified)
})

test('read-only binding must match repository and exact revision',()=>{
 const binding={status:'verified',repository_url:REPO,base_commit:BASE,sonar_project:'example_project',analysis_revision:BASE,permission:'read_only',checked_utc:AT}
 const verified=snapshotProjection({...raw(),binding});assert.equal(verified.binding.status,'verified')
 assert(!capabilities(verified).binding)
 for(const change of [{analysis_revision:'a'.repeat(40)},{repository_url:'https://github.com/other/project'},{permission:'write'},{checked_utc:'bad'}])
  assert.equal(snapshotProjection({...raw(),binding:{...binding,...change}}).binding,null)
})

test('PR check is explicit read only, bound to tested candidate and actual exact head',()=>{
 const head='d'.repeat(40)
 const binding={status:'verified',repository_url:REPO,base_commit:BASE,sonar_project:'example_project',analysis_revision:BASE,permission:'read_only',checked_utc:AT}
 const verified=snapshotProjection({...candidate(),binding})
 assert(capabilities(verified).pr)
 assert.deepEqual(prReadRequest(verified,'14',head,true),{manifest_sha256:HASH,approve_pr_read:true,pr_number:14,head_sha:head})
 for(const [n,h,a] of [['14',head,false],['0',head,true],['-1',head,true],['14',BASE,true],['14','invalid',true],[14,head,true]])
  assert.equal(prReadRequest(verified,n,h,a),null)
 assert.equal(prReadRequest(snapshotProjection(candidate()),'14',head,true),null)
 const proof={status:'verified',evidence_mode:'live_read_only_api',repository:'example/project',base_sha:BASE,pr_number:14,head_sha:head,
   sonar_gate:'OK',merge_performed:false,observed_at:AT,candidate_patch_sha256:HASH,candidate_source_sha256:OTHER,
   sonar_pr_analysis:{sha:head},quality_workflow:{head_sha:head},offline_workflow:{head_sha:head}}
 assert.equal(snapshotProjection({...candidate(),binding,pr_gate:proof}).pr.number,14)
 for(const bad of [{repository:'other/project'},{head_sha:BASE},{merge_performed:true},{evidence_mode:'fixture'},
   {candidate_source_sha256:HASH},{candidate_patch_sha256:OTHER},{observed_at:'bad'},{quality_workflow:{head_sha:BASE}},
   {offline_workflow:{}},{sonar_pr_analysis:{sha:BASE}},{status:'unknown'},{pr_number:0}]){
  assert.equal(snapshotProjection({...candidate(),binding,pr_gate:{...proof,...bad}}).pr,null)
 }
})