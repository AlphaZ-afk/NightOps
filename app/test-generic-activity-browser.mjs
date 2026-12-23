/** Synthetic API fixture browser contract; no live backend or provider calls. */
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import {fileURLToPath} from 'node:url'
import {chromium} from 'playwright-core'

const browserPath=process.env.NIGHTOPS_UI_BROWSER
const source=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'../out')
const localOrigin='http://127.0.0.1:9876'
const RID='a'.repeat(32),BASE='b'.repeat(40),HASH='c'.repeat(64),PATCH='d'.repeat(64)
const REPO='https://github.com/example/fixture'
const HEAD='e'.repeat(40)
const AT='2026-12-24T03:09:00+05:30'
const event=(kind,detail)=>({at_utc:AT,kind,status:'completed',detail})
const result={profile:'python-pytest',status:'passed',passed_count:12,exit_code:0,duration_seconds:1,timed_out:false,cleanup_ok:true,
 snapshot_sha256:HASH,image_id:'sha256:'+HASH,network:'none',root_readonly:true,no_host_mounts:true,uid:65534}
const initial={schema_version:1,id:RID,repository_url:REPO,base_commit:BASE,manifest_sha256:HASH,mode:'read_only',status:'discovered',
 stacks:['Python'],test_profiles:[{id:'python-pytest',paths:['tests'],status:'supported',reason:null}],
 candidate_paths:[{path:'src/main.py',source_sha256:HASH}],limitations:['SYNTHETIC API TEST FIXTURE ONLY; not real execution.'],
 events:[event('discovery','Synthetic manifest receipt.')]}
const contentType={'.html':'text/html; charset=utf-8','.js':'text/javascript; charset=utf-8','.css':'text/css; charset=utf-8','.woff2':'font/woff2','.json':'application/json','.svg':'image/svg+xml','.png':'image/png'}

test('synthetic browser fixture: one regular workspace, exact approvals and restored history',{skip:!browserPath,timeout:120000},async()=>{
 const browser=await chromium.launch({executablePath:browserPath,headless:true,args:['--disable-background-networking','--disable-component-update','--disable-sync','--no-first-run']})
 let saved=null
 const actions=[]
 try{
  const context=await browser.newContext({viewport:{width:1366,height:900}})
  await context.route('**/*',async route=>{
   const req=route.request(),url=new URL(req.url())
   if(url.origin!==localOrigin)return route.abort()
   const name=url.pathname
   function json(value,status=200){return route.fulfill({status,contentType:'application/json',body:JSON.stringify(value)})}
   if(name==='/api/generic/runs')return json({runs:saved?[saved]:[]})
   if(name==='/api/generic/runs/'+RID&&req.method()==='GET')return json(saved||{},saved?200:404)
   if(name==='/api/generic/discover'&&req.method()==='POST'){
    const body=req.postDataJSON()
    assert.deepEqual(body,{repository_url:REPO,base_commit:BASE,read_only_confirmed:true})
    actions.push('discover');saved=structuredClone(initial);return json(saved,201)
   }
   if(name==='/api/generic/runs/'+RID+'/baseline'&&req.method()==='POST'){
    assert.deepEqual(req.postDataJSON(),{manifest_sha256:HASH,approve_tests:true})
    actions.push('baseline');saved={...saved,status:'baseline_passed',mode:'offline_test',baseline_results:[result],events:[...saved.events,event('baseline','Synthetic baseline receipt.')]};return json(saved)
   }
   if(name==='/api/generic/runs/'+RID+'/verify-patch'&&req.method()==='POST'){
    assert.deepEqual(req.postDataJSON(),{manifest_sha256:HASH,approve_patch:true,target_path:'src/main.py',original_text:'old',replacement_text:'new',source_sha256:HASH})
    actions.push('verify-patch');saved={...saved,status:'candidate_verified',candidate_results:[result],candidate:{target_path:'src/main.py',source_sha256:HASH,candidate_sha256:PATCH,patch_sha256:PATCH,provenance:'operator-supplied structured replacement; not AI output'},events:[...saved.events,event('candidate','Synthetic candidate receipt.')]};return json(saved)
   }
   if(name==='/api/generic/runs/'+RID+'/binding'&&req.method()==='POST'){
    assert.deepEqual(req.postDataJSON(),{manifest_sha256:HASH,approve_binding:true})
    actions.push('binding');saved={...saved,binding:{status:'verified',repository_url:REPO,base_commit:BASE,sonar_project:'example_fixture',analysis_revision:BASE,permission:'read_only',checked_utc:AT},events:[...saved.events,event('binding','Synthetic binding receipt.')]};return json(saved)
   }
   if(name==='/api/generic/runs/'+RID+'/pr-gate'&&req.method()==='POST'){
    assert.deepEqual(req.postDataJSON(),{manifest_sha256:HASH,approve_pr_read:true,pr_number:9,head_sha:HEAD})
    actions.push('pr-gate');saved={...saved,pr_gate:{status:'verified',evidence_mode:'live_read_only_api',repository:'example/fixture',base_sha:BASE,head_sha:HEAD,pr_number:9,sonar_gate:'OK',merge_performed:false,observed_at:AT,candidate_patch_sha256:PATCH,candidate_source_sha256:PATCH,sonar_pr_analysis:{sha:HEAD},quality_workflow:{head_sha:HEAD},offline_workflow:{head_sha:HEAD}},events:[...saved.events,event('pr_gate','Synthetic PR check receipt.')]};return json(saved)
   }
   if(name==='/api/runs')return json({runs:[],root:'fixture',model:''})
   if(name==='/api/workspace/connection')return json({status:'not_configured',checked:AT})
   if(name==='/api/repair-demos'||name==='/api/real-repairs')return json({demos:[],repairs:[]})
   if(name.startsWith('/api/'))return json({detail:'Fixture endpoint not provided'},404)
   if(req.method()!=='GET')return route.abort()
   const file=path.resolve(source,'.'+(name==='/'?'/index.html':name))
   if(file!==source&&!file.startsWith(source+path.sep))return route.abort()
   try{return route.fulfill({status:200,contentType:contentType[path.extname(file)]||'application/octet-stream',body:await fs.readFile(file)})}
   catch{return route.fulfill({status:404,body:'Not found'})}
  })
  const p=await context.newPage()
  await p.goto(localOrigin+'/#workspace',{waitUntil:'domcontentloaded'})
  await p.getByRole('textbox',{name:'GitHub repository URL'}).fill(REPO)
  await p.getByRole('textbox',{name:'Exact commit SHA'}).fill(BASE)
  const discover=p.getByRole('button',{name:'Discover',exact:true})
  assert(await discover.isDisabled())
  await p.getByLabel('I approve read-only inspection of this exact repository and revision.').check()
  await discover.click()
  await p.getByText('Synthetic manifest receipt.',{exact:true}).waitFor()
  const prompt=p.getByRole('textbox',{name:'Describe a check'})
  assert(await prompt.isVisible())
  const box=await prompt.boundingBox()
  assert(box&&box.y>=0&&box.y+box.height<=900,'Main composer is present in the normal workspace viewport')
  assert(await p.getByText('SYNTHETIC API TEST FIXTURE ONLY; not real execution.',{exact:true}).count()===1)
  const baseline=p.getByRole('button',{name:'Run baseline',exact:true})
  assert(await baseline.isDisabled())
  await p.getByLabel('Approve fixed offline tests in an isolated, network-disabled snapshot.').check()
  await baseline.click()
  await p.getByText('Synthetic baseline receipt.',{exact:true}).waitFor()
  await p.getByLabel('Approved candidate file').selectOption('src/main.py')
  await p.getByLabel('Exact original text').fill('old')
  await p.getByLabel('Replacement text').fill('new')
  const verify=p.getByRole('button',{name:'Verify candidate',exact:true})
  assert(await verify.isDisabled())
  await p.getByLabel('Approve this exact replacement and offline verification in a disposable snapshot.').check()
  await verify.click()
  await p.getByText('Synthetic candidate receipt.',{exact:true}).waitFor()
  await p.getByRole('heading',{name:'candidate verified',exact:true}).waitFor()
  assert.deepEqual(actions,['discover','baseline','verify-patch'])
  const bind=p.getByRole('button',{name:'Check binding',exact:true})
  assert(await bind.isDisabled())
  await p.getByLabel('Approve read-only checks against the configured GitHub and SonarQube services.').check()
  await bind.click()
  await p.getByText('Synthetic binding receipt.',{exact:true}).waitFor()
  await p.getByLabel('Existing PR number').fill('9')
  await p.getByLabel('Exact existing PR head SHA').fill(HEAD)
  const check=p.getByRole('button',{name:'Verify PR checks',exact:true})
  assert(await check.isDisabled())
  await p.getByLabel('Approve read-only verification of this exact existing PR and candidate revision.').check()
  await check.click()
  await p.getByText('Synthetic PR check receipt.',{exact:true}).waitFor()
  assert.deepEqual(actions,['discover','baseline','verify-patch','binding','pr-gate'])
  await p.reload({waitUntil:'domcontentloaded'})
  await p.getByText('Synthetic candidate receipt.',{exact:true}).waitFor()
  assert.deepEqual(actions,['discover','baseline','verify-patch','binding','pr-gate'])
  assert(await p.getByText('Even verified offline tests do not establish an independent model review, passing PR gate, or merge approval.').isVisible())
  // Explicit fixture data cannot unlock real controls.
  saved={...saved,mode:'fixture',status:'discovered'}
  await p.reload({waitUntil:'domcontentloaded'})
  await p.getByText('Scripted fixture (not live evidence)',{exact:false}).waitFor()
  assert.equal(await p.getByRole('button',{name:'Run baseline',exact:true}).count(),0)
  assert.deepEqual(actions,['discover','baseline','verify-patch','binding','pr-gate'])
 }finally{await browser.close()}
})
