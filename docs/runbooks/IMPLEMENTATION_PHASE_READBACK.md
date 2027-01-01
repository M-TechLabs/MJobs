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
- `evidence_bindings` is required and must contain exactly one
  `{path, sha256}` entry for every evidence path cited by a criterion, with no
  orphan or duplicate binding. A file binding is the exact SHA-256 of its
  canonical bytes: text files have CRLF normalized to LF so a Windows
  `core.autocrlf` checkout and a Linux CI checkout validate the same ledger,
  while files containing NUL bytes are hashed byte-for-byte. File bindings
  record a full commit SHA; directory bindings also record a sorted manifest of
  relative POSIX paths and canonical file SHA-256 values, excluding transient
  hidden and cache entries. The binding digest for a directory always covers
  this manifest. When a recorded commit is readable, it must be an ancestor of
  HEAD and the bound file or directory contents must match that commit. In a
  shallow clone where the recorded commit is unavailable, validation reports
  the limitation on stderr and verifies the recorded digest or manifest. An
  unreadable commit in a full clone fails. Commit-bound bindings describe the
  recorded snapshot, so later additions or edits in the live path do not make
  them stale. The recorded binding commit must already be present on `origin/main`.
  Any evidence file added or changed by this PR must instead have its own live
  file binding. The local
  evidence consumer rejects stale, unbound, orphan, duplicate or malformed
  evidence before deriving any disposition.
- Optional `protected_receipts` entries bind a receipt by exact SHA-256,
  evidence ID and path; the validator also requires the receipt JSON to declare
  docs-only scope, no canonical acceptance change, issue #291 staying OPEN and
  read-only/no-publication safety, and requires every receipt to be cited by a
  readback criterion. Missing, mismatched, duplicated or unreferenced receipts
  fail closed.
- A phase disposition is `BLOCKED` if any criterion is blocked, else `PARTIAL` if
  any criterion is partial, else `NOT_RUN` if any criterion was not run, else
  `PASS`.

## Current readback (2026-12-28, source `5fb0f2f62c50e9de579cb932380f618f8868f5e6`)

The ledger records 23 phases and 144 criteria: 20 PASS (baseline inspection,
architecture documentation and bounded audit items executed in the readback),
104 PARTIAL, 3 NOT_RUN and 17 BLOCKED. Phase dispositions are 2 PASS, 15 PARTIAL,
1 NOT_RUN (live-only Phase U) and 5 BLOCKED (phases C, K, L, M and N).
Named dependencies are OPEN issues #172 (persistent browser profiles), #110 (AI
and document/answer consumer wiring and inference) and #173 (remote
authentication/authorization, edge TLS and session-cookie evidence), plus #156
which is live CLOSED/completed (2026-12-28T20:16:49Z on protected main
`467b6131b74d1247d3c0bea6b0b9deae3541d88e`) and recorded as CLOSED with its
completion evidence not rerun on this readback source. The readback source merges current live protected
main `76efdef452c344ddf3639c8a9ee02c313f5008f4` at
`5fb0f2f62c50e9de579cb932380f618f8868f5e6` (tree
`6334eb967981cd0183c92a3ff6410a8dc63c25bb`), earlier protected main
`c556cfebc14ad62e61aab27ef839063f17a1f5f4` at
`ee82d909dd401461d08ee5173650bce8aa9a0123`, earlier protected main
`c90cb6d0a014fa2e704ddd369671bdc349fe8265` at `6355195ac640311e945254902104a6116a2fc180`,
and the preserved readback branch `6ac64e792efe79848913384fd3997393f76d3250` at
`f099ef3842777c4cdef491849e289b0e9bb39bd8`, preserving candidate
`37b3c3a92334bfc45ff974b26c0e7cecbcf4a86e` and the prior local history
(including protected main `7a3cfb810dfa60e2c7328bed4dca2db243757e76` through
merge `3825bc29516c61b5e464e14c824119de1064f843` and exact
`dd62407c809f4a5686095e4af8c1376df56a76b9`). The local evidence consumer now
binds all 198 cited evidence files/directories by exact SHA-256 and rejects stale
or unbound evidence; the 20 normal-caller readback unit tests cover valid
fixtures, protected receipt binding, stale/unbound/orphan/duplicate/malformed
evidence refusal and checked-in ledger/document equality. Phase T and V
criteria cite and byte-bind the #2304 protected merge-group receipt for exact run
51942623519/job 160596524556 on `03f41d965`/tree `4ecdc90d`; Phase F `scheduler`
and all nine Phase T criteria were re-derived to PARTIAL with recorded evidence
(no `blocked_by`) after #156 closed, because the #156 closure checks were not
rerun on this readback source and live-only sustained operation remains NOT_RUN.
Phase V remains PARTIAL because local exact-readback-source deployment gates and
installed/production/live observations are still unproven.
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
`LOCAL_EXECUTED` while remaining PARTIAL; Phase T stays PARTIAL with recorded
evidence after #156 closure. None of these local proofs completes Phase T or replaces the
Compose/production/live gates. The Phase W manual mock-data/dead-code reviews
remain NOT_RUN and historical passes stay attributed to their recorded
revisions, not this readback source.

Issue #291 stays open. Do not promote canonical matrix result, close the issue or
claim `Closes #291` from this readback. Update the ledger and regenerate the
Markdown only when the underlying evidence changes, then re-run the normal-caller
tests and the repository read-only validators.

The 198 evidence bindings use checkout-independent canonical bytes and were
refreshed after the freshness review NO-GO at
`0db81e11bcb6c5cd986c533b89c09442990b9160` on live protected main
`76efdef452c344ddf3639c8a9ee02c313f5008f4` merged at
`5fb0f2f62c50e9de579cb932380f618f8868f5e6`: the seven bindings changed by that
merge (`apps/api/main.py`, `apps/web/src`,
`services/discovery/search_semantics.py`, `services/documents`, `tests/browser`,
`tests/integration`, `tests/unit`) plus the refreshed supporting evidence document
were rebound without changing the phase-gate validator or weakening tests. All
prior #2304 candidate bytes are preserved except the named canonical-binding,
ledger and documentation fixes.

After the freshness review NO-GO comment `8166032978` at
`e7191d913522ddc08a44dea5b959841aa503bb46`, live issue #156 state was refreshed
(CLOSED/completed) and the affected Phase F `scheduler` and nine Phase T criteria
were re-derived from BLOCKED to PARTIAL with recorded evidence, regenerating the
ledger, supporting evidence document and this runbook; the supporting evidence
document binding was refreshed to the edited canonical bytes. The exact-head
hosted CI failure on `e7191d913` (run `52395161321`, job `162069481278`) was
diagnosed as an inherited 5-second DB-bound timeout flake under CI load (17
`DatabaseOperationTimeout: DATABASE_NETWORK_TIMEOUT` failures and one wrapped 503)
in unchanged existing tests, not PR-caused; no product bounds were weakened.
