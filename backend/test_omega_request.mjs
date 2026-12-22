// Offline contract tests; never invokes a model or a provider.
import test from 'node:test'
import assert from 'node:assert/strict'
import {modelSettings, reportedUsage} from './omega_request.mjs'

for (const role of [undefined, 'proposal', 'planning']) {
  const label = role ?? 'review'
  test(`${label} receives bounded output and supported low effort`, () => {
    const request = {role, model: 'groq:openai/gpt-oss-20b', input: 'x'.repeat(800), maxTokens: 4096}
    const instructions = 'a'.repeat(500)
    const settings = modelSettings(request, instructions)
    assert.equal(settings.maxOutputTokens, 1536)
    assert.equal(settings.reasoningEffort, 'low')
    assert.ok(Buffer.byteLength(request.input) + Buffer.byteLength(instructions) + settings.maxOutputTokens <= request.maxTokens)
  })

  test(`${label} respects smaller and insufficient budgets`, () => {
    const request = {role, model: 'groq:openai/gpt-oss-20b', input: 'x'.repeat(3000), maxTokens: 4096}
    assert.equal(modelSettings(request, 'x'.repeat(500)).maxOutputTokens, 596)
    assert.throws(() => modelSettings(request, 'x'.repeat(1096)), /Input budget/)
    if (role !== 'proposal') assert.throws(() => modelSettings(request, 'x'.repeat(600)), /Input budget/)
  })

  test(`${label} does not set unverified effort for other models`, () => {
    const request = {role, model: 'groq:other-model', input: 'data', maxTokens: 4096}
    assert.equal(modelSettings(request, 'instructions').maxOutputTokens, 1536)
    assert.equal(modelSettings(request, 'instructions').reasoningEffort, undefined)
  })
}

test('Omega usage retains separate reasoning and total fields only when reported', () => {
  assert.equal(reportedUsage(undefined), null)
  assert.deepEqual(reportedUsage({inputTokens: 10, outputTokens: 20}), {inputTokens: 10, outputTokens: 20})
  assert.deepEqual(reportedUsage({inputTokens: 10, outputTokens: 20, reasoningTokens: 5, totalTokens: 35}),
    {inputTokens: 10, outputTokens: 20, reasoningTokens: 5, totalTokens: 35})
  assert.deepEqual(reportedUsage({inputTokens: 10, outputTokens: 20, reasoningTokens: null}),
    {inputTokens: 10, outputTokens: 20, reasoningTokens: null})
})
