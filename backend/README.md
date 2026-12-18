# NightOps backend analysis

The local API runs a TypeScript compiler scan followed by Omega Scanner, Planner and Reviewer agents. Fixture mode uses scripted Omega responses and never receives provider credentials. Live mode sends candidate import information and compiler evidence to the configured model provider; review the data-sharing implications before enabling it. No repository files are modified; approved patches are downloadable.

Set `OMEGA_MODEL` to an Omega-supported `vendor:model` identifier and set the corresponding provider credential, such as `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GROQ_API_KEY`, `GOOGLE_API_KEY`, or `GEMINI_API_KEY`. Availability depends on the installed Omega provider. Do not put credentials in model names or repository files.

Optional environment variables:

- `NIGHTOPS_TOKEN_BUDGET`: per-job estimated token allowance (default 120000).
- `NIGHTOPS_CALL_TOKENS`: conservative reservation per live agent attempt (default 4096). Input is bounded using a UTF-8 byte estimate and output is capped at up to 512 tokens. Reservations are not refunded, including on failures or restarts; this is not a provider-enforced aggregate token or monetary limit.
- `NIGHTOPS_EXECUTION_SECONDS`: wall-clock job deadline, including pauses and retries (default 21660).

Job checkpoints and timestamped events are persisted in the configured run store. A server restart resumes eligible jobs; an external process manager is still needed to restart the server itself. Rate-limit failures retry with exponential backoff, up to three attempts per phase. Agent output is validated before handoff; no shell or repository modification tools are provided to the agents.
