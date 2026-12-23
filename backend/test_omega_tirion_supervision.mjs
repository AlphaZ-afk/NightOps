import test from 'node:test'
import assert from 'node:assert/strict'
import {mkdtemp,rm} from 'node:fs/promises'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {delegateTirion,tirionArgs} from './omega_tirion_supervision.mjs'
const request={execution_id:'a'.repeat(32),source_sha256:'b'.repeat(64),base_commit:'c'.repeat(40),
  target:'backend/shift.html',issue_id:'fixture',plan_run_id:'d'.repeat(32),plan_sha256:'e'.repeat(64),mode:'fixture',prompt:'Offline fixture - no provider call',timeout:10}

test('actual Omega supervisor records one offline fixture delegation and refuses replay',async()=>{
  const dir=await mkdtemp(join(tmpdir(),'omega-tirion-fixture-'))
  try{
    let calls=0
    const sandbox={mode:'nightops-fixture',async run(command){
      calls++; assert.equal(command.command,'tirion')
      assert.deepEqual(command.args,tirionArgs(10))
      assert.equal(command.stdin,request.prompt)
      assert.ok(command.args.includes('fail-on-ask'))
      assert.ok(command.args.includes('--deny-tool'))
      return {exitCode:0,stdout:'fixture-output',stderr:'',timedOut:false}
    }}
    const receipt=await delegateTirion(request,sandbox,join(dir,'sessions.json'))
    assert.equal(receipt.status,'succeeded'); assert.equal(receipt.admission.mode,'fixture')
    assert.equal(receipt.sandbox_mode,'nightops-fixture');assert.equal(receipt.output,'fixture-output')
    assert.ok(receipt.omega_session_id)
    await assert.rejects(delegateTirion(request,sandbox,join(dir,'sessions.json')),/duplicate/)
    assert.equal(calls,1)
  }finally{await rm(dir,{recursive:true,force:true})}
})
test('refuses use of local sandbox for live operations',async()=>{
  await assert.rejects(delegateTirion({...request,mode:'live'},{mode:'local',run(){throw Error('must not call')}},'unused.json'),/unverified/)
})
test('failed or cancelled fixture cannot produce successful receipt',async()=>{
  const dir=await mkdtemp(join(tmpdir(),'omega-tirion-failure-'))
  try{
    const sandbox={mode:'nightops-fixture',async run(){return {exitCode:130,stdout:'',stderr:'',timedOut:false,cancelled:true}}}
    await assert.rejects(delegateTirion(request,sandbox,join(dir,'sessions.json')),/failed closed/)
  }finally{await rm(dir,{recursive:true,force:true})}
})


test('stdio bridge admits exact fixed profile and returns real Omega session receipt for mock host',async()=>{
  const {bridgeMain}=await import('./omega_tirion_supervision.mjs')
  const dir=await mkdtemp(join(tmpdir(),'omega-tirion-bridge-test-'))
  try{
    const replies=[{request:{...request,mode:'live'}},{kind:'run_result',
      result:{exitCode:0,stdout:'mock-host-output',stderr:'',timedOut:false}}]
    const messages=[]
    await bridgeMain(join(dir,'sessions.json'),async()=>replies.shift(),async value=>messages.push(value))
    assert.equal(messages[0].kind,'run_request')
    assert.equal(messages[0].command,'tirion')
    assert.equal(messages[1].kind,'receipt')
    assert.equal(messages[1].receipt.output,'mock-host-output')
    assert.ok(messages[1].receipt.omega_session_id)
  }finally{await rm(dir,{recursive:true,force:true})}
})
test('stdio bridge cannot turn a missing host result into successful receipt',async()=>{
  const {bridgeMain}=await import('./omega_tirion_supervision.mjs')
  const dir=await mkdtemp(join(tmpdir(),'omega-tirion-bridge-failure-'))
  try{
    const replies=[{request:{...request,mode:'live'}},{kind:'missing'}]
    const messages=[]
    await assert.rejects(bridgeMain(join(dir,'sessions.json'),async()=>replies.shift(),async value=>messages.push(value)),/failed closed/)
    assert.deepEqual(messages.map(x=>x.kind),['run_request'])
  }finally{await rm(dir,{recursive:true,force:true})}
})
