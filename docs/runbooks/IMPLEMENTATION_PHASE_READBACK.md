# Implementation phase readback (MJ-REQ-290 / #291)

`tools.verification.implementation_phase_readback` is a read-only validator and
renderer for the Phase A-W checklist in
[`docs/spec/areas/delivery_control.md`](../spec/areas/delivery_control.md)
section 290. It never edits canonical planning matrices, runs product tests,
calls GitHub or the network, or authorizes issue closure. Its ledger records
readback observations; canonical acceptance remains governed by the capability
matrix and the issue's own evidence process.

## Run

From the repository root:

```text
python -m tools.verification.implementation_phase_readback --check
python -m tools.verification.implementation_phase_readback --format json
python -m tools.verification.implementation_phase_readback --format markdown
python -m tools.verification.implementation_phase_readback --check --require-complete
```

Use `--root <path>` against a fixture checkout in tests; the default root is the
repository containing the module. The command never writes to the root. Exit
codes are `0` for a valid readback (and, with `--require-complete`, every
criterion PASS), `1` for validation or input errors, and `2` when the readback is
valid but `--require-complete` still sees any non-PASS criterion. The
`--check --require-complete` exit-2 path is expected while #291 remains open.

## Data files

- Ledger: `planning/acceptance/MJ-REQ-290-phase-readback.json`
- Generated readback: `docs/evidence/2026-12-27-mj-req-290-implementation-phase-readback.md`
- Supporting read-only baseline and bounded-audit record:
  `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json`
- Reconciled protected merge-group receipt from #2304 (exact bytes preserved):
  `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json`
- Tests: `tests/unit/test_implementation_phase_readback.py`

The ledger names the tested source commit/tree, host resource reading, open
dependencies, executed checks and one item per specification checklist criterion.
The validator parses section 290 on every run and requires the ledger to match
its phase letters, titles and criterion text in exact order. Missing, duplicate,
reordered or invented criteria fail closed.

## Semantics

- `PASS` requires `verification: LOCAL_EXECUTED`, at least one existing
  non-empty repository evidence path, no `gap` and no `blocked_by`. Recorded or
  source-only evidence can never be `PASS`, so code presence or a historical
  receipt cannot be relabeled as current-revision execution.
- `PARTIAL` records existing evidence plus a concrete gap. `NOT_RUN` records an
  unexecuted check and a concrete gap. `BLOCKED` also requires `blocked_by` issue
  numbers that appear as `OPEN` entries in `open_dependencies` and a concrete
  gap.
- Every claimed evidence path must be a relative POSIX path inside the root and
  must resolve to an existing non-empty file or non-empty directory. Traversal,
  absolute paths, backslashes, symlink escapes, empty files and empty
  directories are rejected.
- Optional `protected_receipts` entries bind a receipt by exact SHA-256,
  evidence ID and path; the validator also requires the receipt JSON to declare
  docs-only scope, no canonical acceptance change, issue #291 staying OPEN and
  read-only/no-publication safety, and requires every receipt to be cited by a
  readback criterion. Missing, mismatched, duplicated or unreferenced receipts
  fail closed.
- A phase disposition is `BLOCKED` if any criterion is blocked, else `PARTIAL` if
  any criterion is partial, else `NOT_RUN` if any criterion was not run, else
  `PASS`.

## Current readback (2026-12-28, source `a44ab5900514ccad77196e82bd3a6e1f18da3ab9`)

The ledger records 23 phases and 144 criteria: 20 PASS (baseline inspection,
architecture documentation and bounded audit items executed in the readback),
94 PARTIAL, 3 NOT_RUN and 27 BLOCKED. Phase dispositions are 2 PASS, 13 PARTIAL,
1 NOT_RUN (live-only Phase U) and 7 BLOCKED (phases C, F, K, L, M, N and T).
Named open dependencies are #172 (persistent browser profiles), #110 (AI and
document/answer consumer wiring and inference), #156 (continuous pipeline and
mock end-to-end flow) and #173 (remote authentication/authorization, edge TLS
and session-cookie evidence). The readback source merges protected main
`7a3cfb810dfa60e2c7328bed4dca2db243757e76` through merge
`3825bc29516c61b5e464e14c824119de1064f843` onto the preserved prior local
history (including protected main `02354ee0c7a438a42127c30d3ac776f9a3cb4ff8`
through merge `650d44ed64b2c9659655ea170ca4cf41d3a0e5cc` and exact
`dd62407c809f4a5686095e4af8c1376df56a76b9`, which merged protected main
`8a1abcbd7c0914d3c549312a1f6c89209b14e648`). Phase T and V
criteria cite and byte-bind the #2304 protected merge-group receipt for exact run
51942623519/job 160596524556 on `03f41d965`/tree `4ecdc90d`; Phase T remains
BLOCKED by #156 and Phase V remains PARTIAL because local exact-readback-source
deployment gates and installed/production/live observations are still unproven.
A focused local fixture slice (`tests/integration/test_e2e_acceptance_workflow_slice.py`,
4 passed) exercised discovery, company/ATS discovery, enumeration, dedupe,
scoring and document preparation on this source. A separate mounted-API normal
caller (`tests/integration/test_phase_t_public_api_readback_291.py`, 1 passed)
exercised mock discovery, company/ATS discovery and enrollment, employer
enumeration, dedupe, scoring, document preparation and readback through public
JSON routes plus the real worker entrypoint, with no browser, Docker, provider
or application submission. A second distinct mounted-API normal caller
(`tests/integration/test_phase_t_mock_application_confirmation_291.py`, 1 passed)
continued a prepared synthetic mock application through the per-application
answer review gate, a non-submitting dry run, explicit mock submission,
confirmation readback and idempotent retry against the owned loopback fixture,
using only headless local Chromium with no Docker, external provider or real
submission. A third distinct mounted-API normal caller failure/restart witness
(`tests/integration/test_phase_t_failure_restart_291.py`, 1 passed on this
source) forced a confirmation-receipt outage after explicit mock submission,
read back durable DEAD_LETTERED and SUBMISSION_UNCONFIRMED state with blocked
blind retry, restarted the mounted API/store, and reconciled CONFIRMED once
through the public confirmation-check route without relaunching headless
Chromium or submitting twice. Phase C `Redis/task system`, Phase R `history`/
`audit`/`confirmation` and Phase V `worker checks` record that local witness as
`LOCAL_EXECUTED` while remaining PARTIAL; Phase T stays BLOCKED with recorded
evidence. None of these local proofs completes Phase T or replaces the
Compose/production/live gates. The Phase W manual mock-data/dead-code reviews
remain NOT_RUN and historical passes stay attributed to their recorded
revisions, not this readback source.

Issue #291 stays open. Do not promote canonical matrix result, close the issue or
claim `Closes #291` from this readback. Update the ledger and regenerate the
Markdown only when the underlying evidence changes, then re-run the normal-caller
tests and the repository read-only validators.
