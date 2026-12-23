import {CommandSubagentRunner, SubagentSupervisor, FileSubagentSessionStore} from '@future-agi/omega-core'
import {createHash} from 'node:crypto'
import {resolve} from 'node:path'

const sha = value => createHash('sha256').update(value).digest('hex')
const bounded = (value, limit) => typeof value === 'string' && Buffer.byteLength(value, 'utf8') <= limit
const ID = /^[0-9a-f]{32}$/
const SHA = /^[0-9a-f]{64}$/
const COMMIT = /^[0-9a-f]{40}$/
const SCHEMA = {type:'object',properties:Object.fromEntries(
  ['target_file','original_text','replacement_text','repair_explanation','expected_outcome','source_sha256']
    .map(name => [name,{type:'string'}])),
  required:['target_file','original_text','replacement_text','repair_explanation','expected_outcome','source_sha256'],
  additionalProperties:false}

// Fixed profile. The host's trusted Docker adapter enforces these exact args and
// never executes an arbitrary model-supplied command.
export function tirionArgs(timeout) {
  if (!Number.isInteger(timeout) || timeout < 1 || timeout > 180) throw Error('invalid timeout')
  return ['--mode','ask','--prompt','-','--format','result-json','--output-schema',JSON.stringify(SCHEMA),
    '--output-schema-retries','0','--prompt-permission-mode','fail-on-ask','--deny-tool','*',
    '--no-subagents','--no-memory-auto-save','--in-process','--shell-sandbox','external',
    '--max-model-requests','1','--max-output-tokens','1024','--ephemeral','--timeout',String(timeout),
    '--instructions-file','/nightops-work/nightops-instructions.txt',
    '--build-provider-profile','nightops-gateway','--build-base-model','openai/gpt-oss-20b']
}

export function validateDispatch(request) {
  if (!request || !ID.test(request.execution_id) || !SHA.test(request.source_sha256) ||
      !COMMIT.test(request.base_commit) || !ID.test(request.plan_run_id) || !SHA.test(request.plan_sha256) || request.target !== 'backend/shift.html' ||
      !bounded(request.issue_id, 256) || !request.issue_id ||
      !bounded(request.prompt, 16000) || !request.prompt ||
      !['fixture','live'].includes(request.mode) ||
      !Number.isInteger(request.timeout) || request.timeout < 1 || request.timeout > 180)
    throw Error('invalid delegated repair dispatch')
  return {execution_id:request.execution_id,base_commit:request.base_commit,target:request.target,
    source_sha256:request.source_sha256,issue_id:request.issue_id,mode:request.mode,
    plan_run_id:request.plan_run_id,plan_sha256:request.plan_sha256,
    prompt_sha256:sha(request.prompt)}
}

export async function delegateTirion(request, sandbox, storePath) {
  const admission = validateDispatch(request)
  const expectedMode = request.mode === 'fixture' ? 'nightops-fixture' : 'nightops-docker-none'
  if (sandbox.mode !== expectedMode || typeof sandbox.run !== 'function')
    throw Error('unverified sandbox adapter')
  const store = new FileSubagentSessionStore(resolve(storePath))
  const runner = new CommandSubagentRunner({defaultTimeoutMs:request.timeout*1000,previewChars:32})
  const supervisor = new SubagentSupervisor({runner,store,maxDepth:1,maxConcurrent:1})
  try {
    // Reconcile uncertain old sessions as failed rather than redelivering.
    await supervisor.sweepStaleSessions('Uncertain prior dispatch; never automatically retry')
    const duplicate = (await supervisor.list()).some(record => record.metadata?.execution_id === request.execution_id)
    if (duplicate) throw Error('duplicate execution')
    const profile = {id:'nightops-tirion',name:'Tirion code repair',runtime:'code-agent',
      command:'tirion',args:tirionArgs(request.timeout),timeoutMs:request.timeout*1000,
      allowedTools:[],description:'Single validated source replacement; all tools denied'}
    const started = await supervisor.start({task:'Repair admitted Sonar finding',profile,sandbox,
      stdin:request.prompt,timeoutMs:request.timeout*1000,traceValueFree:true,previewChars:32,
      metadata:admission,parent:{runId:request.plan_run_id,workflowRunId:request.execution_id,agentId:'nightops-omega-planner'}})
    const done = await supervisor.wait(started.id)
    const result = done.result
    if (done.status !== 'succeeded' || !result || result.exitCode !== 0 || result.cancelled ||
        result.timedOut || !bounded(result.stdout,65536))
      throw Error('Tirion delegation failed closed')
    return {protocol:'nightops.omega-tirion.receipt/v1',admission,omega_session_id:done.id,
      status:done.status,started_at:result.startedAt,ended_at:result.endedAt,
      output_sha256:sha(result.stdout),output:result.stdout,sandbox_mode:expectedMode}
  } finally {supervisor.dispose()}
}


/** Trusted stdio adapter: the host executes the fixed container command. This
 * process never receives provider credentials and cannot launch host programs. */
export async function bridgeMain(storePath, input, emit) {
  const message = await input()
  const request = message?.request
  validateDispatch(request)
  if (request.mode !== 'live') throw Error('bridge CLI accepts live guarded dispatch only')
  const sandbox = {mode:'nightops-docker-none',async run(command) {
    if (command.command !== 'tirion' || JSON.stringify(command.args) !== JSON.stringify(tirionArgs(request.timeout))
        || command.stdin !== request.prompt) throw Error('unexpected command profile')
    await emit({kind:'run_request',execution_id:request.execution_id,prompt_sha256:sha(command.stdin),
      command:command.command,args:command.args})
    const reply = await input()
    if (reply?.kind !== 'run_result' || !reply.result) throw Error('missing host result')
    const r=reply.result
    if (!Number.isInteger(r.exitCode) || typeof r.timedOut !== 'boolean' || !bounded(r.stdout,65536)
        || !bounded(r.stderr,1024)) throw Error('invalid host result')
    return r
  }}
  const receipt = await delegateTirion(request,sandbox,storePath)
  await emit({kind:'receipt',receipt})
}

async function cli() {
  const {createInterface} = await import('node:readline')
  const lines = createInterface({input:process.stdin,crlfDelay:Infinity})[Symbol.asyncIterator]()
  const input = async () => {
    const {value,done} = await lines.next()
    if (done || !bounded(value,131072)) throw Error('invalid input frame')
    return JSON.parse(value)
  }
  const emit = async value => {
    const line = JSON.stringify(value)
    if (!bounded(line,131072)) throw Error('oversized output frame')
    await new Promise((resolve,reject) => process.stdout.write(line+'\n',error=>error?reject(error):resolve()))
  }
  await bridgeMain(process.argv[2],input,emit)
  process.stdin.destroy()
}

if (process.argv[1]) {
  const {pathToFileURL} = await import('node:url')
  if (pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
    cli().catch(() => {process.stdout.write('{"kind":"bridge_failed"}\n');process.exitCode=1;process.stdin.destroy()})
  }
}
