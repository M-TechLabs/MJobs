# Acceptance evidence: #465 / MJ-REF-054 Application Kit

Recorded 2026-12-27 UTC. Tested source revision
`05214ca1e64550f6ff93bedad568a86b017211f7` (tree
`5a006f2b22faeaaf971c08b83cb9ce28748ca795`) on
`MulattoTech/sweep-1255-465`. It is based on protected main
`a1c66ff5db7bbe88622dc9fea73140ca28c009c1` and retains the prior reviewed
Application Kit binding, retry, historical-lineage and failed-readback repairs
from `09a22822a5`, `72f45b0837`, `0cbf5b5916`, `1aba252bc8` and `53b1b7ff81`.
Only synthetic local data was used. External application submission and
provider calls remained off; no real employer transaction, paid service,
window/dialog, host change, deployment or destructive cleanup was performed.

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

`MJ-REQ-137` is recorded `PASS` in `planning/CAPABILITY_MATRIX.json` on main
`db234fbbe19f14575f0f0a992c598088c47ee01e`, which is an ancestor of this
tested revision (`git merge-base --is-ancestor db234fbbe19f14575f0f0a992c598088c47ee01e HEAD`
exited 0); issue #138 is `CLOSED` at `2026-12-24T17:11:59Z`. The historical
record `docs/evidence/2026-12-24-mj-req-137-postgres-replay-browser.json`
contains all four criteria as `PASS` (including guarded PostgreSQL 17
concurrency/replay and headless Chromium confirmation consumers) but still
carries its earlier top-level `"status": "PARTIAL"` and a limitation that the
matrices were not changed in that commit. The later
`docs/evidence/2026-12-25-capability-matrix-reconciliation.md` and
`planning/REQUIREMENT_INDEX.json` record the accepted promotion of MJ-REQ-137
to `PASS`. That chronology is preserved here; the older JSON is not relabeled
as a PASS acceptance record. `MJ-REQ-100` / issue #101 is `CLOSED` at
`2026-12-25T14:42:40Z`.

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

## Limits and skipped work

- Hosted **CI / required**, independent exact-head review and a hosted scan
  remain pending coordinator publication/timing and fresh budgets; no push or
  PR mutation was made before those gates.
- Gitleaks was NOT_RUN because no scan grant was provided in this assignment;
  no paid service, CodeQL, Docker/WSL restart or deployment was used.
- Full `tests/unit`, full browser suite, Redis/RQ runtime and real
  ATS/provider/live-deployment checks are NOT_RUN for this slice. Real external
  application submission remains OFF.
- Browser evidence is local headless Chromium against local SQLite synthetic
  fixtures; PostgreSQL evidence is the bounded disposable PostgreSQL 17 fixture
  above. Neither is a hosted or production acceptance claim.
- #2299, #391 and their path holds were untouched.
