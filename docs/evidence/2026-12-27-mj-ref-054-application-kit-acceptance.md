# Acceptance evidence: #465 / MJ-REF-054 Application Kit

## Current canonical candidate update (2026-12-28)

This section supersedes the 2026-12-27 remote-state notes below as the current
candidate record. Canonical ready PR #2350 carries exact tested source
revision `85204f3c16d180de19d7310add36a40a5035d569` (tree
`089bca9a1f2647ed281f351ab9b7470770c32937`) on `MulattoTech/sweep-1255-465`.
It preserves the verified #2323 fold and `expected_profile_version` binding
(all seven unique #2323 commits remain ancestors) and was tested with live
main `8cdb6f40857610f7ea06def7b647aec585210f02`; before publication the
then-live main `fd49c00a234553d2323cedbd53c5517cadf2f7a0` also merged cleanly
(merge projection trees `21f50e38b8111a3f9344214ec2a16bc32d83cab9` and
`35dfe75f2b4eddcc2cf21d3450f9375059e3133e` from starting head
`168fb1efb004f73a54492408dd1be63fcbc4b1d3`).

The kit-local UI/request-handling continuation adds:

- Ownership guards for on-demand application binding readback and prepare
  fresh-revision readback: late responses from a previous application or
  revision are ignored, a selection change during revision readback cannot
  issue a late prepare POST for the previous application, duplicate binding
  loads are serialized, and a server `409 APPLICATION_KIT_INPUTS_CHANGED`
  revokes stale reviewed-answer state while preserving draft text for a
  deliberate re-review. Three Vitest regressions failed before the fix and
  pass after it.
- A mounted headless Chromium restart/readback case using only synthetic local
  SQLite data: kit-local reviewed answers are prepared through the built UI,
  the API and SQLite store are stopped/disposed and reopened from disk, the
  saved manifest and exact answer TXT bytes are read back with GET-only
  traffic and no submission controls, and a second reviewed answer prepares
  version 2 under the restarted binding while version 1 stays immutable. The
  test also asserts no submit/send/apply request, zero external requests,
  `PREPARED` state with null `submitted_at`/`confirmation`, and no queued
  operations or attempts.

Exact-head commands and results on
`85204f3c16d180de19d7310add36a40a5035d569`:

| Command | Result |
| --- | --- |
| Focused kit pytest (11 files: manifest, manifest route, binding integrity, durable paths, generation, generation rejection, historical recovery, body lineage, reopen, reviewed-answer binding, manifest migration) | 57 passed in 65.73s |
| Targeted web Vitest (5 kit files + `application-answer-matching-root-retry.test.tsx`) | 6 files / 64 tests passed in 34.99s |
| `npm --prefix apps/web run build` | typecheck and Vite production build passed in 451 ms (`dist/assets/index-DNz5nS11.js` 1,841.98 kB; existing chunk advisory only) |
| Affected state-machine/preview regression | 37 passed, 620 subtests passed in 17.46s |
| Catalogue validation, progress journal validation, progress dashboard check, `git diff --check`, `commit_provenance --commit 85204f3c1` | PASS / PASS / CURRENT / PASS / PASS (3 source files) |
| Mounted headless Chromium under named slot lease (8 tests: manifest, downloads, download failures, prepare recovery, readback recovery, durable reopen, reviewed answers, reviewed-answer restart/readback) | 8 passed in 64.72s; slot-1 claimed at 2026-12-28T12:52:43Z and released with exit 0; loopback-only synthetic SQLite; screenshot directory unset; fixture server/Chromium cleanup |
| Guarded disposable PostgreSQL 17 (`python -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 5 -- .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_application_kit_manifest_postgres_465.py`) | 4 passed, 6 subtests passed in 9.39s; fixture `mjobs-fixture-8021c87d623c`, container `3ca116341c07e1181335d15a46756da58cc0ee74c923e008660179d815e2ef77`, image `sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f` on loopback `127.0.0.1:43755`; disposed; guard audit exit 0 and empty |

All three acceptance criteria remain proven by the existing focused
unit/route/migration/browser/PostgreSQL evidence plus this ownership and
restart/readback continuation. Real external application submission remains
OFF. Hosted CI / PR secret scan on the published exact head, fresh independent
non-author exact-head review, audit-go/queue/auto-merge, and issue #465
closure remain Lead/owner gates. Held #391, #2299 and held-answer paths are
untouched; this slice changed only kit-local UI/test files plus kit-specific
evidence.

The 2026-12-27 chronology, recovered receipts, and NO-GO record below remain
the historical record for `05214ca1e64550f6ff93bedad568a86b017211f7` and
`e4e444d8e848516872b62c1148205fc52251db78`; their statements about draft PR
state are superseded by this section.

Recorded 2026-12-27 UTC; chronology and receipt correction recorded after
NO-GO on `e4e444d8e848516872b62c1148205fc52251db78`. Tested source revision
`05214ca1e64550f6ff93bedad568a86b017211f7` (tree
`5a006f2b22faeaaf971c08b83cb9ce28748ca795`) on
`MulattoTech/sweep-1255-465`. It is based on protected main
`a1c66ff5db7bbe88622dc9fea73140ca28c009c1` and retains the prior reviewed
Application Kit binding, retry, historical-lineage and failed-readback repairs
from `09a22822a5`, `72f45b0837`, `0cbf5b5916`, `1aba252bc8` and `53b1b7ff81`.
Only synthetic local data was used. External application submission and
provider calls remained off; no real employer transaction, paid service,
window/dialog, host change, deployment or destructive cleanup was performed.
The prior exact head `e4e444d8e848516872b62c1148205fc52251db78` (tree
`b913d08b7652e570fcd615a2f1d0e0f9ff5e6d53`) is NO-GO; draft PR #2350 remains
at that remote head as a draft with `Refs #465` only, and this local correction
candidate makes no remote mutation or scan.

## Criteria decision

| Criterion | Result | Evidence on exact tested source |
| --- | --- | --- |
| Prepare selected tailored resume, cover letter, draft answers and follow-up draft in a job-linked package. | PASS | `tests/unit/test_application_kit_generation_465.py` generates all four artifacts through the mounted API; `test_application_kit_manifest_route_465.py` binds the latest reviewed answer export and content-addressed follow-up draft; `tests/integration/test_application_kit_manifest_postgres_465.py` persists both immutable versions and downloads the exact follow-up on PostgreSQL; `tests/browser/test_application_kit_downloads_465.py` and the new `test_application_kit_durable_reopen_465.py` prepare through the mounted UI/API and download exact matched bytes. |
| Persist an idempotent versioned manifest linking every artifact to source facts, job/profile inputs and selected versions. | PASS | `test_application_kit_manifest_465.py` proves canonical/idempotent identity and source/job/version lineage; `test_application_kit_binding_integrity_465.py` and the new PostgreSQL reopened-readback case reject tampered, missing-bound and failed-bound persisted records and keep normal history readable; the new `test_application_kit_historical_recovery_465.py` proves reopened immutable artifact downloads and honest stale lineage after profile/job edits; concurrent prepare serializes to one version on SQLite and PostgreSQL. |
| Expose missing/unsupported artifacts and sensitive answers for review; one click prepares the kit and never authorizes submission. | PASS | Route, browser manifest, download-failure, prepare/readback recovery and durable-reopen tests render missing/unsupported/sensitive states, keep `mode: PREPARATION_ONLY` with `submission_authorized: false` and `send_authorized: false`, expose no submit/send/apply control, leave application state `PREPARED` with `submitted_at` null, and create no queued operation. |

## Prerequisite honesty

All issue prerequisites are recorded `PASS` in the canonical matrices:
`MJ-REQ-094`, `MJ-REQ-095`, `MJ-REQ-096`, `MJ-REQ-100`, `MJ-REQ-121`,
`MJ-REQ-136`, `MJ-REQ-137`, `MJ-REQ-197` and `MJ-REF-024`.

`MJ-REQ-137` chronology verified from Git history: on main
`db234fbbe19f14575f0f0a992c598088c47ee01e`, `planning/CAPABILITY_MATRIX.json`
shows `MJ-REQ-137` as `PARTIAL` (its incomplete invalid-edge/PostgreSQL note
was still current there). The actual canonical `PASS` promotion is commit
`075795991cf0def5318627df92fb781b3f8aa8fd` (`docs(planning): reconcile
CAPABILITY_MATRIX.json for 55 closed issues`), whose parent is
`db234fbbe19f14575f0f0a992c598088c47ee01e` and which is an ancestor of this
tested revision; it adds the PostgreSQL/replay/browser evidence links and the
`docs/evidence/2026-12-25-capability-matrix-reconciliation.md` acceptance
record. Issue #138 is `CLOSED` at `2026-12-24T17:11:59Z`. The historical
record `docs/evidence/2026-12-24-mj-req-137-postgres-replay-browser.json`
contains all four criteria as `PASS` (including guarded PostgreSQL 17
concurrency/replay and headless Chromium confirmation consumers) while its
top-level `"status": "PARTIAL"` and limitation preserve the earlier snapshot;
the older JSON is not relabeled as a PASS acceptance record.
`MJ-REQ-100` / issue #101 is `CLOSED` at `2026-12-25T14:42:40Z`.

## New local tests added for durable ordinary recovery

- `tests/unit/test_application_kit_historical_recovery_465.py` generates a
  complete kit, edits the current profile and job, reopens SQLite, verifies the
  saved manifest stays exact and all bound document/answer artifacts download
  with their recorded digests, while the current preview reports stale lineage
  and changed follow-up bytes refuse with `409 APPLICATION_KIT_FOLLOW_UP_CHANGED`.
- `tests/browser/test_application_kit_durable_reopen_465.py` prepares a
  complete kit through the built web UI/API, stops the API and disposes the
  SQLite store, reopens from disk with a fresh server and headless Chromium
  context, and verifies the saved manifest and all four artifact TXT downloads
  match the original bytes with only GET traffic and no submission controls or
  writes.
- `tests/integration/test_application_kit_manifest_postgres_465.py` runs
  guarded PostgreSQL 17 cases in private disposable schemas: versioned
  follow-up persistence and reopened exact readback/download, two-client
  concurrent prepare serialization to one version/audit, and reopened
  tampered/failed-bound manifest refusal with `409 APPLICATION_KIT_MANIFEST_CHANGED`.
  No additional distinct ordinary saved-kit data/recovery gap was found in
  these audited paths.

## Executed commands and results

Runtime pins: Python 3.12.10, pytest 9.2.0, Node
`v27.0.0-alpha.0.0.0`, npm 12.2.3, git 2.56.1.windows.2, web build
Vite 8.4.4 / Vitest 5.0.3 from the existing locked `apps/web` install
(`requirements.lock` and web lockfile unchanged). No dependency install or
lockfile change was made.

Original headless Chromium and disposable PostgreSQL 17 command/results
receipts with source bindings, runtime pins, fixture/container identities and
cleanup proof are recovered in
`docs/evidence/2026-12-27-mj-ref-054-application-kit-receipts.json`.

| Command | Result on `05214ca1e64550f6ff93bedad568a86b017211f7` |
| --- | --- |
| `python -m pytest -q -p no:cacheprovider tests/unit/test_application_kit_manifest_465.py tests/unit/test_application_kit_manifest_route_465.py tests/unit/test_application_kit_binding_integrity_465.py tests/unit/test_application_kit_durable_paths_465.py tests/unit/test_application_kit_generation_465.py tests/unit/test_application_kit_generation_rejection_465.py tests/unit/test_application_kit_historical_recovery_465.py tests/integration/test_application_kit_manifest_migration_465.py` | 40 passed in 30.15s |
| `npm --prefix apps/web run build` | typecheck and Vite production build passed in 314 ms; only the existing large-chunk advisory |
| `npm --prefix apps/web test -- --run src/application-kit-review.test.tsx src/application-kit-review-interactions.test.tsx src/application-kit-review-controls.test.tsx src/application-kit-generation-failure.test.tsx src/application-kit-readback-recovery.test.tsx` | 5 files, 36 tests passed |
| `python -m pytest -q -p no:cacheprovider tests/browser/test_application_kit_manifest_465.py tests/browser/test_application_kit_downloads_465.py tests/browser/test_application_kit_download_failures_465.py tests/browser/test_application_kit_prepare_recovery_465.py tests/browser/test_application_kit_readback_recovery_465.py tests/browser/test_application_kit_durable_reopen_465.py` | 6 passed in 43.08s (headless Chromium, built web, loopback-only) |
| `python -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 5 -- python -m pytest -q -p no:cacheprovider tests/integration/test_application_kit_manifest_postgres_465.py` | 4 passed, 6 subtests passed in 7.66s; fixture `mjobs-fixture-1a9a2de81b38` on image `sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f`, verified disposed, audit empty |
| `python -m pytest -q -p no:cacheprovider tests/unit/test_application_state_machine_137.py tests/unit/test_application_state_contract.py tests/integration/test_application_preview.py` | 37 passed, 620 subtests passed in 10.18s |
| `python -m tools.verification.commit_provenance --commit 05214ca1e64550f6ff93bedad568a86b017211f7` | PASS: provenance complete for 3 source files |

Acceptance record/planning checks were run after updating the reference-gap
matrix and are recorded with the final docs commit in the PR body. The local
`main` ref was not edited and no shared or malformed Orca ref was touched.
Held #391 verification: all 16 source paths recorded in
`docs/evidence/2026-12-24-mj-ref-021-company-workspace-acceptance.json` have
identical Git blob hashes between protected base
`a1c66ff5db7bbe88622dc9fea73140ca28c009c1` and this branch; the changed-path
list contains no #391 company workspace/context path and no #2299 UI shell
(`apps/web/src/main.tsx`, shared shells/tokens) path.

## Limits and skipped work

- Exact head `e4e444d8e848516872b62c1148205fc52251db78` is NO-GO; draft PR #2350
  remains draft and `Refs #465`. Hosted **CI / required**, independent
  exact-head review and a one-use secret-scan grant remain pending on the final
  local correction candidate; no remote mutation was made.
- Gitleaks was NOT_RUN because no explicit one-use scan grant was provided in
  this assignment; no paid service, CodeQL, Docker/WSL restart or deployment
  was used.
- Full `tests/unit`, full browser suite, Redis/RQ runtime and real
  ATS/provider/live-deployment checks are NOT_RUN for this slice. Real external
  application submission remains OFF.
- Browser evidence is local headless Chromium against local SQLite synthetic
  fixtures; PostgreSQL evidence is the bounded disposable PostgreSQL 17 fixture
  above. Neither is a hosted or production acceptance claim.
- #2299, #391 and their path holds were untouched.
