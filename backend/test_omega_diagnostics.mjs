// Offline tests: no provider, Docker, or external network is used.
import assert from 'node:assert/strict'
import test from 'node:test'
import {classifyModelResponse, classifyProviderError} from './omega_diagnostics.mjs'

const secret = 'credential-must-never-appear'
for (const [error, category] of [
  [{cause: {code: 'ENOTFOUND', message: secret}}, 'network_connectivity_failure'],
  [{cause: {code: 'ECONNREFUSED', message: secret}}, 'network_connectivity_failure'],
  [{status: 401, message: secret}, 'authentication_failure'],
  [{status: 429, message: secret}, 'rate_limited'],
  [{name: 'TimeoutError', message: secret}, 'provider_timeout'],
  [{code: 'insufficient_quota', message: secret}, 'quota_exhausted'],
  [{code: 'quota_exceeded', message: secret}, 'quota_exhausted'],
  [{code: 'quota-exhausted', message: secret}, 'quota_exhausted'],
  [{code: 'insufficientQuota', message: secret}, 'quota_exhausted'],
  [{status: 429, response: {data: {error: {code: 'insufficient_quota'}}}, message: secret}, 'quota_exhausted'],
  [{status: 429, message: secret}, 'rate_limited'],
  [{code: 'request_count_exceeded', message: secret}, 'unavailable'],
  [{status: 404, message: secret}, 'model_unavailable'],
  [{message: secret}, 'unavailable'],
]) {
  test(`provider error maps to ${category}`, () => {
    const result = classifyProviderError(error)
    assert.equal(result, category)
    assert.ok(!result.includes(secret))
  })
}

test('provider output truncation is distinct from an incomplete run', () => {
  assert.equal(classifyModelResponse({content: '{', outputTruncation: {reason: 'output_limit'}}), 'output_token_exhaustion')
  assert.equal(classifyModelResponse({content: '{', truncation: {kind: 'max_tokens'}}), 'output_token_exhaustion')
  assert.equal(classifyModelResponse({content: '{}', stopReason: 'model_call_limit'}), 'invalid_response')
  assert.equal(classifyModelResponse({content: '{}', truncated: true}), 'invalid_response')
  assert.equal(classifyModelResponse({content: ''}), 'invalid_response')
  assert.equal(classifyModelResponse({content: '{}'}), null)
})
