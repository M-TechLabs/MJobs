# CI coverage and provider completeness policy

Issue [#400](https://github.com/MulattoTech/MJobs/issues/400) uses a bounded
coverage gate for critical AI paths and a deterministic provider/task fixture
matrix. These checks run without live job websites or live AI providers.

## Coverage scope and floors

`tools/ci/coverage_policy.json` is the machine-readable source of truth. Coverage
is measured only for the explicitly listed production files below; it is not a
claim about repository-wide coverage. The gate aggregates covered and total lines
across the selected files (weighted by each file's line count) and fails if any
source is absent, duplicated, malformed, or unsafe.

| Area | Selected production files | Measurement | Minimum |
| --- | --- | --- | ---: |
| Backend AI contracts | `services/ai/tasks.py`, `services/ai/prompt_versioning.py`, `services/ai/structured_output.py`, `services/ai/providers/__init__.py` | Statement lines, collected with coverage.py branch measurement enabled | 85% |
| Frontend AI settings | `src/ai-provider-settings.tsx`, `src/ai-prompt-versioning.tsx` under `apps/web` | V8 line coverage | 60% |

The source-revision-identified initial local evidence is recorded in
[`docs/evidence/2026-11-04-web-9907da-ref030-coverage.md`](evidence/2026-11-04-web-9907da-ref030-coverage.md):
on base `45fe33e6fd06acbadaf5d1199a7ce168d40c4baf`, it reports 354/394 backend
lines (89.85%) and 19/30 frontend lines (63.33%). A later version of this policy
document stated 364/405 backend lines (89.88%) without identifying a source
revision or report; that figure is retained here as an unverified historical
claim and is not reconciled to the 45fe33e6 measurement. Do not use it as a
source-bound baseline. The floors remain the explicit 85% backend and 60%
frontend thresholds in `tools/ci/coverage_policy.json`.

The separately scoped local measurement on candidate
`e9f5fe1251ecb3a2fac23dc54235cd1c3ef08c79` is preserved in
[`docs/evidence/2026-12-12-ref030-local-e9f5fe12.json`](evidence/2026-12-12-ref030-local-e9f5fe12.json).
It measures only the named backend and frontend AI targets; the frontend result
uses two focused test modules rather than the full web suite. Neither local
measurement represents repository-wide coverage or hosted CI acceptance.

Generated, vendor, private, and dependency code is outside the selected source
scope. The gate rejects source paths containing `generated`, `vendor`,
`node_modules`, `private`, `dist`, `build`, or `.venv`; it also rejects absolute
and parent-traversal paths. Frontend collection additionally excludes tests and
generated/build/dependency directories in `apps/web/vite.config.ts`.

The gate emits a bounded JSON receipt with the aggregate result and per-file
line counts. Its regression tests cover floors, incomplete/ambiguous reports,
unsafe paths, malformed counts, and pass/fail/error receipts.

## Provider/task completeness

`tools/ci/provider_task_matrix.json` declares all enabled provider names and
the eight AI tasks. CI checks that the declarations match the provider factory
and task/schema registry, then requires exactly one valid offline fixture for
each provider/task pair. The current six providers and eight tasks produce 48
checked combinations. Prompt sources, schemas, synthetic inputs, and bounded
results are validated; routing uses a fake in-process provider. This describes
the current declared deterministic matrix; it does not establish that this
revision has passed the full CI workflow or hosted acceptance.

Reproduce this bounded check locally without live providers or network calls
from the repository root, writing the receipt to a private scratch path outside
the repository (PowerShell):

```powershell
python -B -m tools.ci.provider_task_matrix --output $env:TEMP\mjobs-provider-task-matrix.json
```

The command prints a machine-readable receipt and writes it to the supplied
output path. A valid receipt reports 6 providers, 8 tasks, 48 pairings and
`live_model_calls: 0`; it also identifies two caller-fixture-only tasks:
`requirement_extraction` and `company_summarization`. Those tasks use prompts
supplied by the fixture caller; the matrix does not demonstrate integrated
source-owned prompt producers or shipped defaults for them. The command checks
only this offline matrix and does not run coverage collection or the full CI
workflow.

No live model or network call is made by this check. A passing receipt reports
`live_model_calls: 0`. Caller-fixture-only tasks are identified in the receipt
and do not imply a shipped default prompt or live-provider capability. Changes
to supported providers or tasks must update the matrix and its regression tests.
Historical dated evidence that records earlier task or pair counts remains a
record of those source revisions; consult this policy and the checked-in
manifest for the current declared matrix, and do not rewrite old receipts as
current evidence.

## CI artifacts

Repository GitHub Actions are disabled, so the artifact names below describe
the retained workflow's historical design and are reference only; they are not
produced by a current hosted run. Operator-owned local checks, as described in
[`docs/PR_PUBLICATION_POLICY.md`](PR_PUBLICATION_POLICY.md), are the current
evidence path. The retained fast CI workflow, when it was enabled, uploaded
machine-readable receipts even when a gate failed:

- `unit-results` contains `backend-coverage.json`,
  `backend-coverage-gate.json`, and `provider-task-matrix.json` alongside the
  unit result files.
- `frontend-coverage` contains Vitest's `coverage-summary.json` and
  `frontend-coverage-gate.json`.

Both artifacts are retained for seven days. Coverage reports contain source
paths and counts; provider/task fixtures use fictional data and are checked for
credential-like values. A local pass is implementation evidence only; hosted
checks and independent review remain separate acceptance gates.
