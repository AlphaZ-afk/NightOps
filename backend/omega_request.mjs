// Bound generated tokens and input bytes by the already-reserved per-call budget.
export function modelSettings(request, instructions) {
  const proposal = request.role === 'proposal'
  const outputCap = 1536
  const remaining = request.maxTokens - Buffer.byteLength(request.input) - Buffer.byteLength(instructions)
  const maxOutputTokens = Math.min(outputCap, Math.floor(request.maxTokens / 2), remaining)
  if (!Number.isSafeInteger(maxOutputTokens) || maxOutputTokens < (proposal ? 1 : 512)) {
    throw Error('Input budget')
  }
  const settings = {maxOutputTokens}
  // Omega's run-model-settings.d.ts supports reasoningEffort. Its Groq adapter
  // documents 'low' for gpt-oss; do not impose this option on other models.
  if (request.model === 'groq:openai/gpt-oss-20b') settings.reasoningEffort = 'low'
  return settings
}

// Omega ModelUsage documents reasoning as separate from visible output.
export function reportedUsage(usage) {
  if (!usage) return null
  const result = {inputTokens: usage.inputTokens, outputTokens: usage.outputTokens}
  for (const field of ['reasoningTokens', 'totalTokens']) {
    if (usage[field] !== undefined) result[field] = usage[field]
  }
  return result
}
