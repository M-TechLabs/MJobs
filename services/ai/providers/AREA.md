# AI Provider Implementations

Provider implementations live behind the provider-neutral contract in `services/ai/providers/__init__.py`.

## Remote transport boundary

AI provider request rates and concurrency can be bounded process-locally with
the optional environment settings `MJOBS_AI_CONCURRENCY_GLOBAL`,
`MJOBS_AI_PROVIDER_CONCURRENCY_LIMITS`, `MJOBS_AI_RATE_LIMIT_GLOBAL`,
`MJOBS_AI_RATE_LIMIT_OLLAMA`, `MJOBS_AI_RATE_LIMIT_OPENAI`,
`MJOBS_AI_RATE_LIMIT_LOCAL`, `MJOBS_AI_RATE_LIMIT_OPENAI_COMPATIBLE`,
`MJOBS_AI_RATE_LIMIT_AZURE_OPENAI`, and `MJOBS_AI_RATE_WINDOW_SECONDS`. Limits
are positive integers (default global concurrency `8`) and the window
is a positive finite number of seconds; invalid values fail closed when the
shared telemetry engine is initialized. Unset limits preserve legacy unlimited
rate behavior. An admitted request reserves capacity atomically, commits it
immediately before transport dispatch, and releases the reservation if cancelled
or expired before dispatch. These limits apply independently in each process.

OpenAI, OpenAI-compatible and Azure OpenAI endpoints require HTTPS for remote
hosts. Plain HTTP is allowed only for literal loopback IPs, such as
`127.0.0.1` or `[::1]`; hostnames (including `localhost`), private LAN addresses
and ambiguous numeric hosts cannot use this exception. Configure the provider's
HTTPS endpoint for a remote service. URL credentials, query strings, fragments,
whitespace, control characters and backslashes are rejected with a stable
configuration error before provider I/O. Valid endpoint path prefixes are preserved.

Completion requests never follow redirects, including when an injected HTTP
client normally follows them, so a redirect cannot replay a private prompt to
another origin. Proxies remain disabled. These controls do not enable a provider
or authorize paid calls; task defaults remain disabled. Synthetic transport and
profile-settings tests cover rejection, successful local/HTTPS requests, unchanged
settings/audit on failure and restart readback.

## Local Ollama boundary

`OllamaProvider` sends requests only to a numeric loopback IP over HTTP, with proxies disabled and a fixed `/api/generate` path. The optional `MJOBS_OLLAMA_BASE_URL` setting is validated before use. Request, schema, timeout, and response sizes are bounded; transport and response errors use stable codes without echoing prompts or provider bodies. An evaluation cancellation event closes an in-flight client connection and is classified separately from timeout and transport failure. Structured requests pass the caller's JSON Schema through Ollama's `format` field, then the task router validates the returned string again.

The provider is selected only when task configuration explicitly names `ollama`; all default tasks remain `disabled`. Tests use synthetic `httpx.MockTransport` responses and never require an installed model or make network requests.

## Saved profile OpenAI credentials

The durable scoring consumer can supply an explicitly selected profile's saved
key to `OpenAIProvider`. That path pins `https://api.openai.com/v1` and ignores
environment endpoint overrides. Credential source and ciphertext identity are
frozen at admission; rotation/deletion and unavailable decryption fail closed.
No fallback to another profile or runtime key occurs for a saved-key plan.
Legacy and runtime-configured plans preserve their existing transport settings.
Preview/history expose only the source and fixed destination. Synthetic tests
exercise the actual router/adapter and a separate worker process; live inference
and paid calls remain unverified and are never part of automated tests.

Optional process-local estimated-spend controls use JSON object settings
`MJOBS_AI_TASK_BUDGETS_USD` and `MJOBS_AI_PROVIDER_BUDGETS_USD` (task/provider
name to positive USD ceiling) plus `MJOBS_AI_BUDGET_WARNING_THRESHOLD` (finite
fraction strictly between zero and one, default `0.8`). Warnings are advisory;
ceilings reject the next call before transport. Unavailable cost provenance
under a scoped budget stops further calls in that scope instead of counting
unknown as zero. Each actual fallback request is charged once to its task and
provider scopes; the totals are not added together as a second charge. These
controls remain process-local estimates when shared admission is disabled and
reset when the process restarts. Stops apply to spend already recorded by the
engine; requests admitted concurrently before that spend is recorded can
overshoot a ceiling.

The checked-in `compose.yml` forwards the optional settings
`MJOBS_AI_CONCURRENCY_GLOBAL`, `MJOBS_AI_PROVIDER_CONCURRENCY_LIMITS`,
`MJOBS_AI_TASK_BUDGETS_USD`, `MJOBS_AI_PROVIDER_BUDGETS_USD`,
`MJOBS_AI_BUDGET_WARNING_THRESHOLD`, `MJOBS_AI_RATE_LIMIT_GLOBAL`,
`MJOBS_AI_RATE_LIMIT_OLLAMA`, `MJOBS_AI_RATE_LIMIT_OPENAI`,
`MJOBS_AI_RATE_LIMIT_LOCAL`, `MJOBS_AI_RATE_LIMIT_OPENAI_COMPATIBLE`,
`MJOBS_AI_RATE_LIMIT_AZURE_OPENAI`,
`MJOBS_AI_RATE_WINDOW_SECONDS` and `MJOBS_AI_SHARED_ADMISSION_REQUIRED` through
the shared `x-runtime` environment anchor, so the API, `ai-worker` and other
runtime workers receive the same values while `migrate` does not. `.env.example`
documents safe defaults that preserve current behavior: empty task and provider
budget maps, warning threshold `0.8`, empty global and per-provider rate limits,
rate window `60` seconds, and `MJOBS_AI_SHARED_ADMISSION_REQUIRED=false`. These
controls never enable a provider, authorize paid calls or enable external
submission. Recreate the runtime services with `docker compose up -d` after
changing `.env`; restart native processes to reload their environment. Shared
admission requires `MJOBS_DATABASE_URL` (the Compose runtime entrypoint derives
it from the runtime credential file) and a migrated durable schema; configured
budget maps then use the shared budget ledger, while disabled shared admission
keeps the process-local behavior described above. Invalid values fail closed
when the shared telemetry engine is initialized.

When shared admission is enabled with the migrated budget ledger, the same
task/provider/workspace ceilings reserve an integer USD-micro liability per
attempt through `AdmissionBudget` (task scopes included), settle known cost
when the attempt finishes, and keep an unknown-cost dispatched liability held as
uncertain instead of refunding it. An observed cost or token-derived estimate
above the reserved liability is recorded in full rather than clamped, marks the
hold `over_liability`, emits an `AI_BUDGET_OVER_LIABILITY` warning, and blocks
further budgeted admission on that scope; an unknown cost emits
`AI_BUDGET_UNCERTAIN` and likewise blocks the scope until disposition.
Provider-billed cost is preferred for settlement when the configured provider
response supplies a valid finite nonnegative `usage.cost` in USD; otherwise the
documented price-table estimate is used only when usage and pricing are both
complete. Missing usage, unpriced models, or missing per-attempt liability
bounds fail closed under a shared budget. OpenAI-compatible and Azure requests
carry a bounded `max_tokens` output cap so the pre-dispatch liability estimate
is finite. Committed spend and warning gates survive the RQ work-horse fork
because they are read from the shared ledger rather than inherited process
memory; summary per-task and per-provider budget spend is read from that ledger
for configured scopes. Budget warnings are emitted as fixed `AI_BUDGET_WARNING`
records with sanitized task/provider names and amounts only; prompts, responses,
models, and credentials are never logged.

Blocked `uncertain` and `over_liability` holds need an explicit operator
disposition; nothing clears them implicitly by time or retry. The durable
store exposes read-only `list_blocked_budget_holds` and atomic
`dispose_blocked_budget_hold`, and `python -m cli.ai_budget_disposition`
provides the same `list`, `settle`, and `acknowledge` workflow using only
`MJOBS_DATABASE_URL`. `settle` records a verified nonnegative USD cost (at most
six decimal places) for every hold row of one dispatched attempt, moving its
reserved liability to settled spend; a verified cost above reserved liability
records the full cost and returns the hold to `over_liability`, keeping the
scope blocked. `acknowledge` clears only already-booked `over_liability` holds,
preserving the full settled cost. Both operations require the requested
workspace/provider/task scope to cover every hold row of that attempt, fail
closed on a wrong owner or state, and are not repeatable once applied. With
shared budgets active, the durable ledger remains authoritative for process
local unknown-cost checks so an operator settlement unblocks subsequent calls
without a restart. Outputs contain only ledger identifiers, states, and
integer USD-micro amounts; prompts, responses, models, and credentials never
enter the ledger or operator output. Actual provider invoice reconciliation,
persisted fallback-chain settings, and deployed PostgreSQL/Redis validation
remain unverified.
