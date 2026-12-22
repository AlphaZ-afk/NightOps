// Closed diagnostic categories only. Never return provider messages or credentials.
export function classifyProviderError(error) {
  try {
    const seen = new Set()
    const queue = [error]
    const records = []
    while (queue.length && seen.size < 8) {
      const current = queue.shift()
      if (!current || typeof current !== 'object' || seen.has(current)) continue
      seen.add(current)
      const status = Number(current.status ?? current.statusCode ?? current.response?.status)
      const code = typeof current.code === 'string' ? current.code.slice(0, 128) : ''
      const message = typeof current.message === 'string' ? current.message.slice(0, 2048) : ''
      records.push({status, code, name: current.name, text: `${code} ${message}`})
      queue.push(current.cause, current.error, current.response?.data?.error)
    }
    // Structured quota codes take precedence over a generic 429 status.
    for (const {code} of records) {
      const normalized = code.replace(/([a-z])([A-Z])/g, '$1_$2')
      if (/(?:^|[^a-z0-9])quota(?:$|[^a-z0-9])/i.test(normalized)) return 'quota_exhausted'
    }
    for (const {status, name, text} of records) {
      if (name === 'TimeoutError' || /(?:timed? out|timeout).{0,30}(?:model|provider|request)|(?:model|provider|request).{0,30}(?:timed? out|timeout)/i.test(text)) return 'provider_timeout'
      if (status === 429 || /(?:\b429\b|rate.?limit|too many requests)/i.test(text)) return 'rate_limited'
      if (/(?:\bquota\b|insufficient.?credit|payment required)/i.test(text)) return 'quota_exhausted'
      if (status === 401 || status === 403 || /(?:\b401\b|\b403\b|unauthorized|forbidden|invalid.api.key|authentication)/i.test(text)) return 'authentication_failure'
      if (status === 404 || /(?:model.not.found|model.unavailable|unknown.model|model.decommissioned)/i.test(text)) return 'model_unavailable'
      if (/(?:ECONNREFUSED|ECONNRESET|ENOTFOUND|EAI_AGAIN|ENETUNREACH|EHOSTUNREACH|ETIMEDOUT|CERT_|certificate|fetch failed|network error|socket hang up)/i.test(text)) return 'network_connectivity_failure'
    }
  } catch {
    // A malformed error must never escape into diagnostic output.
  }
  return 'unavailable'
}

export function classifyModelResponse(response) {
  if (!response || typeof response !== 'object') return 'invalid_response'
  if (response.outputTruncation?.reason === 'output_limit' || response.truncation?.kind === 'max_tokens') return 'output_token_exhaustion'
  if (response.outputTruncation || response.truncation || response.truncated || response.stopReason ||
      typeof response.content !== 'string' || !response.content.trim() || Buffer.byteLength(response.content) > 4096) return 'invalid_response'
  return null
}
