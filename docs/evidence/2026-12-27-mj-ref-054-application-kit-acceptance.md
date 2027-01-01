# Acceptance evidence: #465 / MJ-REF-054 Application Kit

## 2026-12-28 held-path disjoint reshape for PR #2205 (current record)

Following the NO-GO correction, the remaining held overlap with PR #2205
(OPEN draft, owner `@MulattoTech`, head
`8d18b4eaaa23acbc98fa8ecb4b057b2bbfe457e5`, merge-base
`02cfbbf46e6c8a5c927a4c238925e55d6155051b`) in
`services/applications/kit_manifest.py` was reshaped into a textually
disjoint candidate without modifying #2205. The three-line
`_draft_answers_artifact` call site in `_build_manifest_on_connection` is
restored byte-identical to main (the lines #2205 edits to pass
`profile=profile`) and the `_draft_answers_artifact` signature is unchanged;
archive-name marking and answer-export digest/failure gating moved before the
active-document loop with equivalent manifest/failure results. A 3-way merge
of the reshaped file with #2205's file (base `02cfbbf`) exited 0 with no
conflict, and the merged file compiles with #2205's `profile=` call
site/signature plus #465 gating preserved.

Reshape worktree verification (exact reshape commit head/tree and merge
projections against live main
`69c77d8ec97c736602d3627be81e2d79c5c04e57` and #2205 head are reported in the
PR #2350 body because a commit cannot contain its own SHA):

| Command | Result |
| --- | --- |
| Focused Application Kit unit pytest (10 changed unit files) | 71 passed in 94.28s |
| Affected state-machine/preview regression | 37 passed, 620 subtests passed in 14.07s |
| 3-way file merge vs held #2205 file (`git merge-file -p`) + `py_compile` merged | exit 0 clean / py_compile exit 0 |
| `git diff --check` | PASS |
| Web Vitest/build, mounted Chromium, PostgreSQL fixture | NOT_RUN on reshape head: no web source changed; heavy fixtures not rerun under lease/RAM rules; prior tree `02ad5a016393ca4027dcb899969ca8e85e118c0c` evidence is not restated as reshape-head evidence |

In-repo record: [disjoint reshape evidence](2026-12-28-mj-ref-054-2205-disjoint-reshape.json).
Named holds #2299, #2269, #2019, #2205 and parked #2249 remain at observed
heads; held paths `apps/web/src/main.tsx` and
`services/applications/mock_adapter.py` are unchanged; external submission
remains OFF. #2205 clearance/confirmation, hosted `CI / required` on the exact
reshape head, fresh independent non-author GO, audit-go/queue/auto-merge,
merge and #465 closure remain Lead/owner gates.

## 2026-12-28 independent review NO-GO correction (prior record)

Independent non-author exact-head review comment
https://github.com/M-TechLabs/MJobs/pull/2350#issuecomment-8161799284 returned
comment-only NO-GO on exact head
`c5cf6234797265c14ff25e0cf1bd2aaf3cdae406` against live protected main
`69c77d8ec97c736602d3627be81e2d79c5c04e57` (merge-base
`c90cb6d0a014fa2e704ddd369671bdc349fe8265`, clean merge projection tree
`23135051481814255ce56e525f70ff55c476bf9e`). No blocking code defect was
found; the review required policy/ownership/governance corrections. This
correction changes no runtime, test, lockfile or dependency bytes: the
runtime/test source tree remains
`e6eaea9d34b1578fff4cef68789e51dbb98e8b5a` (tree
`02ad5a016393ca4027dcb899969ca8e85e118c0c`), carried by prior head
`c5cf6234797265c14ff25e0cf1bd2aaf3cdae406` (tree
`050bfea1b3ed3879216279da1b64dc56682e857b`).

Corrections recorded in the follow-up commit on PR #2350:

- **Closure keyword:** PR body uses `Refs #465` only, never
  `Closes`/`Fixes`/`Resolves`; issue closure remains an integration-owner
  action after merge with complete acceptance evidence.
- **Canonical acceptance/dashboard promotion reverted:** restored
  `planning/REFERENCE_GAP_MATRIX.json`, `planning/REQUIREMENT_INDEX.json`,
  `docs/PROGRESS_CARD.json` and `docs/PROGRESS_DASHBOARD.md` to live protected
  main `69c77d8ec97c736602d3627be81e2d79c5c04e57`. `MJ-REF-054` remains
  `PARTIAL` in the canonical matrix and the dashboard remains at main's
  `41 PASS / 14 PARTIAL / 69.5%`; this PR no longer promotes canonical
  acceptance. Non-canonical evidence records and the agent handoff are
  retained. The integration owner records formal PASS/closure after merge.
- **Held #2019 overlap removed:** restored `planning/SESSION_HANDOFF.md` to
  live main; held PR #2019 (draft, head
  `8b0b21aa00017b79a66465cfc29b7d2a3b32c442`) is unchanged.
- **Parked #2249 overlap removed:** restoring
  `planning/REFERENCE_GAP_MATRIX.json` removes the shared-file overlap with
  parked PR #2249 (draft, head `9ff4a3e6d71f9d22612b3728e95aaf7aae266d16`);
  its head is unchanged.
- **Held #2205 overlap recorded (cannot be removed without losing #465
  behavior):** PR #2205 (OPEN draft, author/owner `@MulattoTech`, no assignee,
  head `8d18b4eaaa23acbc98fa8ecb4b057b2bbfe457e5`, merge-base
  `02cfbbf46e6c8a5c927a4c238925e55d6155051b`) overlaps
  `services/applications/kit_manifest.py`. #2205 adds a `profile: dict`
  parameter to `_draft_answers_artifact` and passes `profile=profile` at its
  call site for one-time owner-answer approval/ordering behavior; this PR
  changes the same call site and surrounding `_build_manifest_on_connection`
  gating for valid answer-export digest checks, excluded archived/failed
  draft answers and active selected replacement documents. Removing this
  overlap would drop required #465 preparation/lineage behavior. This branch
  leaves #2205's head and other paths untouched and preserves its
  answer-approval/reuse ordering boundary, but the same-file overlap requires
  **clearance/serialization by Lead/integration owner and PR #2205 owner**:
  whichever PR lands second must rebase preserving both #2205's
  `profile=profile` call site/signature change and this PR's archive-aware
  digest call-site gating, then rerun the #2205 owner-approval ordering tests
  and #465 kit tests. No #2205 clearance is claimed; #2350 is not mergeable
  until this hold is serialized or cleared.
- **Other holds:** #2299 (`05117977e308b805777bc0f51481da30f3c80196`), #2269
  (`a22be4973abbcaa424adfd6c38a4ade6c6cfe6077`) and #2376
  (`4e5420e5eb5047b8003e2409d9c612761d212c41`) have zero file overlap and
  unchanged heads; held paths `apps/web/src/main.tsx` and
  `services/applications/mock_adapter.py` are unchanged; external submission
  remains OFF.
- **Inherited CI failure:** on prior head `c5cf62347`, hosted `CI / required`
  was red solely on inherited shared teardown test
  `tests/unit/test_database_lifecycle_bounds_004.py::DatabaseLifecycleBoundsTests::test_control_read_connect_timeout_fails_closed_as_unavailable`
  (`OSError: [Errno 39] Directory not empty: '/tmp/mjobs-db-bounds-jeokjwmv'`),
  with the shared fix in GO-ready PR #2376 (head
  `4e5420e5eb5047b8003e2409d9c612761d212c41`, not merged). The shared test
  was not edited; new-head hosted CI must be observed fresh and is not
  described as green.

Verification of the correction worktree (runtime/test tree
`02ad5a016393ca4027dcb899969ca8e85e118c0c`, identical to reviewed
`e6eaea9d34b1578fff4cef68789e51dbb98e8b5a`):

| Command | Result |
| --- | --- |
| Focused Application Kit unit pytest (10 changed unit files) | 71 passed in 92.60s |
| Targeted web Vitest (5 kit files + `application-answer-matching-root-retry.test.tsx`) | 6 files / 69 tests passed in 37.93s |
| `npm --prefix apps/web run build` | PASS in 406 ms; `index-CDm9mMr0.js` 1,845,655 bytes sha256 `01cf3cc14cc84dc1fc523f94043d561d7849beb1f8db8dd22728ac2f928d449f`; `index-CQcYaQye.css` 266,940 bytes sha256 `ac7f668ee718dd5816121ec7ff5da3b444bfe8fe3755d71acfab21a56e5b232d` |
| Affected state-machine/preview regression | 37 passed, 620 subtests passed in 11.95s |
| `catalogue`, `progress validate`, `progress_dashboard --check`, `git diff --check` | PASS / PASS / CURRENT / PASS |
| Merge projection against live main `69c77d8ec97c736602d3627be81e2d79c5c04e57` | Rechecked after the correction commit; exact head/tree reported in PR #2350 body |

Prior source-bound heavy evidence on byte-identical runtime/test source
`e6eaea9d34b1578fff4cef68789e51dbb98e8b5a` remains valid and was not rerun
under heavy-fixture lease rules for this documentation-only correction:
mounted headless Chromium 12 passed in 110.57s and guarded disposable
PostgreSQL 17 9 passed / 6 subtests in 22.46s. Details in
`docs/evidence/2026-12-28-mj-ref-054-no-go-correction.json`.

## 2026-12-28 active replacement document selection during archive withdrawal (current record)

This section supersedes the prior candidate sections below as the current
candidate record while preserving their tested revisions and history. Canonical
ready PR #2350 now carries exact tested source revision
`e6eaea9d34b1578fff4cef68789e51dbb98e8b5a` (tree
`02ad5a016393ca4027dcb899969ca8e85e118c0c`) on `MulattoTech/sweep-1255-465`,
following prior head `1a2bfef6d78b92d4a009c11146ee5c9e54d66f85`. Live main
`fd49c00a234553d2323cedbd53c5517cadf2f7a0` merged cleanly in projection tree
`d3c8df7d684acb1f666bd0d75a1c201f543fe6c6`.

This kit-local continuation finishes archive withdrawal and restoration handling
when an archived required generated document and a different valid replacement
of the same kind/version coexist:

- Kit-local `_build_manifest_on_connection` filters archived generated documents
  out of `active_documents` before artifact binding, instead of iterating every
  document and leaving a `DOCUMENT_ARCHIVED` failure that poisons a valid
  selected replacement. Answer exports are selected from `version desc, id desc`
  order using the latest active export; archived exports are considered only
  when no active export exists. Archived required artifact names still produce
  clean missing `generation_failed: DOCUMENT_ARCHIVED` entries only when no
  active artifact or failure already explains that artifact.
- Persisted readback and historical manifest validation are unchanged: archived
  bound historical artifacts still surface through partial `invalid_artifacts`
  while active replacement documents bind strictly in a new immutable manifest
  version. Stale identical reviewed-answer retries still return truthful
  `409 APPLICATION_KIT_MANIFEST_CHANGED` without side effects, follow-up refusal
  stays strict (old invalid `409`, unresolved `404`), and current expected
  version recovery binds the replacement and pending reviewed answer in one
  new version with repeated retries reusing it exactly once.
- Baseline reproduction: the new SQLite regression failed before the fix with
  preview cover-letter state `review_required` instead of `ready` because the
  archived document poisoned selection of the valid active replacement. Added
  the SQLite regression
  `test_reopened_different_valid_document_selected_during_archive_withdrawal_rebinds_once`
  and guarded PostgreSQL regression
  `test_reopened_selected_replacement_document_rebinds_pending_retry_once`.
  The scenario archives required cover letter A through the ordinary
  document-library route, inserts a valid replacement B sorting before A,
  reopens, verifies preview selects B ready, stale retries expecting 1/2
  conflict 409, answer text downloads exact bytes, follow-up 1/2/3 refuses
  409/404/404, expected-version 3 retry appends v4 binding B and draft-answer
  v3, repeated retries 3/4/4 return v4 unchanged, historical rows 1/2/3 stay
  byte-identical, exports are [1,2,3], audits are 4 prepared / 2 exported / 1
  archived, and application stays PREPARED with no operations/attempts.
- The earlier 2026-12-28 headless browser attempt was aborted by the temporary
  Lead maintenance hold immediately after claiming slot-1 before pytest
  started, recorded as NOT_RUN and released with no process remaining. After
  the hold release, one fresh eligible named lease and host admission ran the
  exact-head mounted headless Chromium suite to completion; no other browser
  lease was started.

Exact-head commands and results on
`e6eaea9d34b1578fff4cef68789e51dbb98e8b5a`:

| Command | Result |
| --- | --- |
| Lock-matched Python preflight (`prepare-worker-python.ps1`, exact expected head) | PASS: isolated Python 3.12.10, `pip check` clean |
| Focused kit pytest (11 files, including new active replacement archive regression) | 74 passed in 87.25s |
| Targeted web Vitest (5 kit files + `application-answer-matching-root-retry.test.tsx`) | 6 files / 69 tests passed in 32.21s |
| `npm --prefix apps/web run build` | PASS in 437 ms; typecheck + Vite; `dist/assets/index-CDm9mMr0.js` 1,845,655 bytes (sha256 `01cf3cc14cc84dc1fc523f94043d561d7849beb1f8db8dd22728ac2f928d449f`); existing chunk advisory only |
| Affected state-machine/preview regression | 37 passed, 620 subtests passed in 10.97s |
| Guarded disposable PostgreSQL 17 under named lease (`test_application_kit_manifest_postgres_465.py`) | 9 passed, 6 subtests passed in 22.46s; fixture `mjobs-fixture-e1e9e239bdb7`, container `fc23f87454b22271afb6f73d774ac0bac7c867118e20773406cf117921d4aec1` on `127.0.0.1:12106`; disposed; guard audit exit 0 and empty; slot-2 claimed at 2026-12-28T17:13:08Z and released with exit 0 |
| Mounted headless Chromium under one fresh named slot lease (12 tests across 7 application-kit browser files) | 12 passed in 110.57s; slot-1 claimed at 2026-12-28T17:31:54Z after fresh host admission and released at 2026-12-28T17:33:50Z with exit 0; loopback-only synthetic SQLite; screenshot dir unset; no containers/Redis/live provider |
| Catalogue, progress validate, progress_dashboard check, `git diff --check`, `commit_provenance --commit e6eaea9d3` | PASS / PASS / CURRENT / PASS / PASS (3 source files) |

Details and receipts: `docs/evidence/2026-12-28-mj-ref-054-archive-replacement-selection.json`;
PG logs `H:/DEV/MJobs-campaign/handoffs/pr2350-e6eaea9d-pg*.txt` and browser log
`H:/DEV/MJobs-campaign/handoffs/pr2350-e6eaea9d-browser-release.txt`.
Owned only kit-local service/465 tests plus kit-specific evidence/handoff; no
#1/#148 document generator, #108 answers, #136 validation, #2019/#2205 answer
execution/gates/autofill, #459 campaign, held shell, shared document-archive
module, supporting-documents, shared endpoint/source-graph, queue/audit/owner
hold or runner/settings changed. Named holds #2299, #2269, #2019 and #2205 and
parked #2249 remain untouched at their observed heads. Hosted CI / PR secret
scan, fresh independent non-author exact GO, audit-go/queue/auto-merge and issue
#465 closure remain Lead/owner gates; external submission stays OFF and
full/Redis/RQ/live-provider checks remain NOT_RUN. Prior archive
withdrawal/restoration, reopen identical-retry, repeated-partial, partial
repair, regenerated-artifact, partial readback, manifest-version concurrency,
reviewed-answer ownership and 2026-12-27 chronology sections below remain as
superseded historical candidate records.

## Prior required artifact archive withdrawal and restoration recovery (2026-12-28, superseded as current record)

This section supersedes the prior candidate sections below as the current
candidate record while preserving their tested revisions and history. Canonical
ready PR #2350 now carries exact tested source revision
`5976eae94882b205bf7a8143892c256f247fa479` (tree
`9c66527ddcc6e42e926a7938db3e5691f3cdf893`) on `MulattoTech/sweep-1255-465`,
following prior head `5d3dbc88d41e7d290e41d9ccc46815080c56e3d8`. Live main
`fd49c00a234553d2323cedbd53c5517cadf2f7a0` merged cleanly in projection tree
`98ab2b88b67793a79100c05622ae6e1a961148ea`.

This kit-local continuation completes recovery when identical reviewed-answer
edits are pending across a valid unrelated regeneration and an intervening
required artifact withdrawal (document archive) or restoration (archive
restore):

- Kit-local `_archived_document_ids` reads application-scoped
  `DOCUMENT_ARCHIVED`/`DOCUMENT_ARCHIVE_RESTORED` audit events (exact
  profile/application ownership, latest timestamp/id precedence) for generated
  documents referenced by kit artifacts. No shared document archive,
  supporting-documents or generator module was edited.
- Persisted kit readback now reports an archived required generated document
  (resume, cover letter or answer export) as an invalid/withdrawn artifact in
  partial readback while keeping stored manifest rows, manifest identity,
  profile/job lineage and still-valid selected artifacts unchanged; restoring
  the document makes the same immutable version valid again without rewriting
  it. New preparation skips archived required documents and records a clean
  missing artifact with `generation_failed` / `DOCUMENT_ARCHIVED` for explicit
  review; restored documents bind again in a new preparation. Regenerated
  manifest validation allows explicit archived withdrawal when every remaining
  formerly invalid artifact is explained by `DOCUMENT_ARCHIVED` missing, while
  malformed, unbound or no-progress repairs still refuse `409`.
- While a required artifact is archived, stale identical reviewed-answer retries
  are refused `409 APPLICATION_KIT_MANIFEST_CHANGED` before answer export or
  manifest side effects, preserving stored immutable manifests, separately
  stored answer text and unresolved follow-up refusal. After restoration, the
  latest version is valid again and repeated identical stale retries return it
  `200` unchanged with no new manifest, export document, file write or audit.
  Archiving before an unrelated job-title plain regeneration lets that
  regeneration append a strict-valid version with the withdrawn required
  artifact missing for review while preserving the typed draft answer; after
  ordinary reopen stale retries return that version idempotently. Restoring the
  document makes the prior version valid again while the withdrawn latest
  version stays immutable; stale retries conflict safely, a current
  expected-version reviewed retry appends the restored-artifact version exactly
  once, and repeated retries idempotently reuse it.
- Baseline reproduction failed before the fix: after archiving the required
  cover-letter document through the ordinary document-library archive endpoint,
  latest kit readback omitted `invalid_artifacts` (KeyError) and stale retries
  returned success despite the withdrawal. Added two SQLite regressions
  (archive after regeneration with restore; archive before unrelated
  regeneration with restore and recovery) and a guarded PostgreSQL archive
  withdrawal/restoration retry regression; existing focused and web suites
  remain passing.

Exact-head commands and results on
`5976eae94882b205bf7a8143892c256f247fa479`:

| Command | Result |
| --- | --- |
| Lock-matched Python preflight (`prepare-worker-python.ps1`, exact expected head) | PASS: isolated Python 3.12.10, `pip check` clean |
| Focused kit pytest (11 files, including new archive withdrawal/restoration and pending-edit recovery regressions) | 73 passed in 82.51s |
| Targeted web Vitest (5 kit files + `application-answer-matching-root-retry.test.tsx`) | 6 files / 69 tests passed in 31.02s |
| `npm --prefix apps/web run build` | PASS in 367 ms; typecheck + Vite; `dist/assets/index-CDm9mMr0.js` 1,842.65 kB (sha256 `01cf3cc14cc84dc1fc523f94043d561d7849beb1f8db8dd22728ac2f928d449f`); existing chunk advisory only |
| Affected state-machine/preview regression | 37 passed, 620 subtests passed in 12.50s |
| Mounted headless Chromium under named slot lease (12 tests across 7 application-kit browser files) | 12 passed in 101.86s; slot-1 claimed at 2026-12-28T16:53:45Z and released with exit 0; loopback-only synthetic SQLite; screenshot dir unset; no containers/Redis/live provider |
| Guarded disposable PostgreSQL 17 (`python -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 5 -- .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_application_kit_manifest_postgres_465.py`) | 8 passed, 6 subtests passed in 16.80s; fixture `mjobs-fixture-834af4cf894b`, container `537b97db9e3c46c2138d1c8cde9a3dfa00201aad23fb9e5872bc3b9be47e1618`, image `sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f` on `127.0.0.1:42142`; disposed; guard audit exit 0 and empty; slot-1 claimed at 2026-12-28T16:53:15Z |
| Catalogue, progress validate, progress_dashboard check, `git diff --check`, `commit_provenance --commit 5976eae94` | PASS / PASS / CURRENT / PASS / PASS (3 source files) |

Details and receipts: `docs/evidence/2026-12-28-mj-ref-054-archive-withdrawal-recovery.json`.
Owned only kit-local service/465 tests; no #1/#148 document generator, #108
answers, #136 validation, #2019/#2205 answer execution/gates, #459 campaign,
held shell, shared document-archive module, supporting-documents, shared
endpoint, source-graph or unrelated inherited path changed. Named holds #2299,
#2269, #2019 and #2205 remain untouched at their observed heads and the PR
#2205 ordering boundary was preserved. Hosted CI / PR secret scan, fresh
independent non-author exact GO, audit-go/queue/auto-merge and issue #465
closure remain Lead/owner gates; external submission stays OFF and
full/Redis/RQ/live-provider checks remain NOT_RUN. Prior 2026-12-28 reopen
identical-retry, repeated-partial, partial repair, regenerated-artifact,
partial readback, manifest-version concurrency, reviewed-answer ownership and
2026-12-27 chronology sections below remain as superseded historical candidate
records.

## Prior reopen identical-retry recovery after unrelated preparation (2026-12-28, superseded as current record)

This section supersedes the prior candidate sections below as the current
candidate record while preserving their tested revisions and history. Canonical
ready PR #2350 now carries exact tested source revision
`ae44f044f8124ee378d9df7fd6e0e7ad04a867f8` (tree
`a3154b76f727c28ecca37b9921ea01903119d295`) on `MulattoTech/sweep-1255-465`,
following prior head `4a833be04e9293d39b66183ef11ee58d40fec361`. Live main
`fd49c00a234553d2323cedbd53c5517cadf2f7a0` merged cleanly in projection tree
`bd4812213e4c63e6eb6472b79a8d203ae2f76420`.

This kit-local continuation completes reviewable recovery through ordinary
reopen when an identical stale reviewed-answer retry arrives after a successful
partial repair and a later unrelated valid preparation:

- Reviewed-answer idempotency no longer requires the latest bound answer export
  document's recorded job fingerprint to equal the current job fingerprint when
  the latest manifest is strict-valid and the read-only preview manifest equals
  latest. It still requires entered reviewed answers to match the latest bound
  export content digest, recorded manifest items and current confidence policy,
  with matching profile revision; a later unrelated job-input preparation's
  artifact therefore stays visible as stale/review-required instead of forcing
  a conflict.
- `generate_application_kit` returns the persisted latest manifest directly for
  a matching stale-version idempotent retry after global-switch and application
  id validation, without answer export or manifest preparation side effects:
  no new manifest row, export document, file write or audit is created.
  Differing stale reviewed-answer edits still refuse `409
  APPLICATION_KIT_MANIFEST_CHANGED` before any export side effect; invalid
  expected values, pending missing-document generation and invalid latest
  manifests still refuse; current expected-version requests retain normal
  preparation behavior.
- Regression scenario: version 1 invalid `draft_answers`/`follow_up`; successful
  partial repair version 2 binds typed draft answers with follow_up clean
  missing (`409` old invalid follow-up, `404` new unresolved); later unrelated
  job-title plain preparation creates strict-valid version 3 with stale
  review-required artifacts and follow_up still unresolved (`409` version 1,
  `404` versions 2 and 3). After ordinary Store reopen, identical stale
  reviewed-answer retries with `expected_manifest_version` 1 or 2 both return
  version 3 `200` unchanged; manifests stay [1,2,3], answer export versions
  [1,2], audits 3, exact typed answer bytes download from the separately stored
  document, application remains `PREPARED` with no operations/attempts, and a
  differing stale edit still refuses `409`.
- The kit UI presents reused latest version 3 as Saved kit version 3 with
  "Stale profile or job input" review details, suppresses stale draft and
  missing follow-up downloads, retains typed question/answer text and checked
  review state in the editor, shows no alert and performs no extra manifest
  read.
- Baseline reproduction failed before the fix: the new SQLite reopen retry
  regression returned `409` instead of `200`. Added a guarded PostgreSQL
  reopen retry regression and a web review-state regression; existing stale
  differing edit, competing identical append, partial repair conflict and
  repeated partial regeneration suites remain passing.

Exact-head commands and results on
`ae44f044f8124ee378d9df7fd6e0e7ad04a867f8`:

| Command | Result |
| --- | --- |
| Lock-matched Python preflight (`prepare-worker-python.ps1`, exact expected head) | PASS: isolated Python 3.12.10, `pip check` clean |
| Focused kit pytest (11 files, including new reopen unrelated-preparation retry regression) | 71 passed in 91.08s |
| Targeted web Vitest (5 kit files + `application-answer-matching-root-retry.test.tsx`) | 6 files / 69 tests passed in 35.00s |
| `npm --prefix apps/web run build` | PASS in 763 ms; typecheck + Vite; `dist/assets/index-CDm9mMr0.js` 1,842.65 kB (sha256 `01cf3cc14cc84dc1fc523f94043d561d7849beb1f8db8dd22728ac2f928d449f`); existing chunk advisory only |
| Affected state-machine/preview regression | 37 passed, 620 subtests passed in 16.19s |
| Mounted headless Chromium under named slot lease (12 tests across 7 application-kit browser files) | 12 passed in 103.76s; slot-1 claimed at 2026-12-28T16:09:49Z and released with exit 0; loopback-only synthetic SQLite; screenshot dir unset; no containers/Redis/live provider |
| Guarded disposable PostgreSQL 17 (`python -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 5 -- .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_application_kit_manifest_postgres_465.py`) | 7 passed, 6 subtests passed in 14.48s; fixture `mjobs-fixture-d21ca8228811`, container `eafb897fa43f0e7245fc829dd69a2665be04c4820d19670ba69253c98e584aa1`, image `sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f` on `127.0.0.1:50955`; disposed; guard audit exit 0 and empty; slot-1 claimed at 2026-12-28T16:09:21Z |
| Catalogue, progress validate, progress_dashboard check, `git diff --check`, `commit_provenance --commit ae44f044f` | PASS / PASS / CURRENT / PASS / PASS (4 source files) |

Details and receipts: `docs/evidence/2026-12-28-mj-ref-054-reopen-identical-retry-recovery.json`.
Owned only kit-local service/UI-test/465 test paths; no #1/#148 document
generator, #108 answers, #136 validation, #459 campaign, #2205 edits, held
shell, supporting-documents, shared endpoint, source-graph or unrelated
inherited path changed. Named holds #2299, #2269, #2019 and #2205 remain
untouched at their observed heads and the PR #2205 ordering boundary was
preserved. Hosted CI / PR secret scan, fresh independent non-author exact GO,
audit-go/queue/auto-merge and issue #465 closure remain Lead/owner gates;
external submission stays OFF and full/Redis/RQ/live-provider checks remain
NOT_RUN. Prior 2026-12-28 repeated-partial, partial repair, regenerated-artifact,
partial readback, manifest-version concurrency, reviewed-answer ownership and
2026-12-27 chronology sections below remain as superseded historical candidate
records.

## Prior repeated partial regeneration and competing writers continuation (2026-12-28, superseded as current record)

This section supersedes the prior candidate sections below as the current
candidate record while preserving their tested revisions and history. Canonical
ready PR #2350 now carries exact tested source revision
`1ac4bb271815c02071c76c8f40d7b333e7cbadf8` (tree
`3c00610e13900f971436d021f1470403f851a5a2`) on `MulattoTech/sweep-1255-465`,
following prior head `a678ebcf67e2095a8ee3d0b5966362f3b93c283c`. Live main
`fd49c00a234553d2323cedbd53c5517cadf2f7a0` merged cleanly in projection tree
`a86d518b556ca3a21a9e9485da04c22fa0f30f10`.

This kit-local continuation advances recovery across repeated partial
regeneration with two competing writers repairing different artifacts:

- Kit-local manifest preparation validates invalid `expected_manifest_version`
  values first, then reuses an identical latest strict-valid manifest before
  evaluating a stale expected-version mismatch, so a retry or competing writer
  reproducing the winning manifest receives the existing immutable version
  with no new row/audit; any candidate differing from latest valid state still
  refuses `409 APPLICATION_KIT_MANIFEST_CHANGED`.
- Reviewed-answer generation allows a stale expected-version request to proceed
  only when the expected value is a valid positive integer, latest manifest is
  strict-valid, the read-only preview manifest equals latest manifest, no
  missing-document generation is pending, and supplied entered reviewed answers
  reproduce the latest bound answer export (content digest, recorded manifest
  items and current confidence policy match); otherwise it refuses `409` before
  any answer export side effect. A matching stale retry returns the winning
  version `200` with no new manifest version, export document, file write or
  audit.
- After reopen, a version with invalid `draft_answers` and unresolved
  `follow_up` missing binding is partially repaired by writer 1's reviewed
  answers into version 2 binding typed draft answers while follow_up stays
  clean missing (`404 APPLICATION_KIT_FOLLOW_UP_NOT_FOUND` for the new version,
  old invalid follow-up still `409 APPLICATION_KIT_MANIFEST_CHANGED`). Plain
  repeat preparation reuses version 2 idempotently. Once the application is
  applied, plain writer 2 repairs follow_up into version 3 while preserving
  typed reviewed draft answers, valid prior resume/cover artifacts and both
  historical versions; version 3 follow-up returns exact bytes, and stale
  expected-version 2 and current expected-version 3 reviewed-answer retries
  both return version 3 idempotently with answer export versions unchanged.
- Interleaving writer 1's reviewed-answer draft repair with writer 2's
  follow-up repair after status applies lets writer 2 append immutable version
  2 binding both repairs; writer 1 with stale expected version 1 reuses the
  identical winning version 2 `200` after its exported document validation
  matches. Only manifest versions [1,2] exist, typed answers and valid prior
  artifacts are preserved, follow-up bytes match and preparation never changes
  application state or authorizes submission/sending.
- Baseline reproduction failed before the fix: two new SQLite regressions
  returned `409` instead of `200`. Advanced the existing competing-append
  version check to the identical-winner `200` idempotent contract while still
  proving no version 3, extended the web conflict-refresh regression to retry
  with the refreshed expected version and retain reviewed text, and added a
  guarded PostgreSQL repeated-partial-regeneration/idempotent-retry test.

Exact-head commands and results on
`1ac4bb271815c02071c76c8f40d7b333e7cbadf8`:

| Command | Result |
| --- | --- |
| Lock-matched Python preflight (`prepare-worker-python.ps1`, exact expected head) | PASS: isolated Python 3.12.10, `pip check` clean |
| Focused kit pytest (11 files, including new repeated partial regeneration, competing writers and idempotent repair regressions) | 70 passed in 72.63s |
| Targeted web Vitest (5 kit files + `application-answer-matching-root-retry.test.tsx`) | 6 files / 68 tests passed in 26.51s |
| `npm --prefix apps/web run build` | PASS in 325 ms; typecheck + Vite; `dist/assets/index-CDm9mMr0.js` 1,842.65 kB (sha256 `01cf3cc14cc84dc1fc523f94043d561d7849beb1f8db8dd22728ac2f928d449f`); existing chunk advisory only |
| Affected state-machine/preview regression | 37 passed, 620 subtests passed in 12.22s |
| Mounted headless Chromium under named slot lease (12 tests across 7 application-kit browser files) | 12 passed in 111.16s; slot-2 claimed at 2026-12-28T15:36:45Z and released with exit 0; loopback-only synthetic SQLite; screenshot dir unset; no containers/Redis/live provider |
| Guarded disposable PostgreSQL 17 (`python -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 5 -- .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_application_kit_manifest_postgres_465.py`) | 6 passed, 6 subtests passed in 15.02s; fixture `mjobs-fixture-91232ca688fe`, container `403a3e0a1992c986838e3a6ed895fec2a0fcc5e053b8663c6f521d2e7847bd52`, image `sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f` on `127.0.0.1:49354`; disposed; guard audit exit 0 and empty; slot-1 claimed at 2026-12-28T15:35:11Z |
| Catalogue, progress validate, progress_dashboard check, `git diff --check`, `commit_provenance --commit 1ac4bb271` | PASS / PASS / CURRENT / PASS / PASS (5 source files) |

Details and receipts: `docs/evidence/2026-12-28-mj-ref-054-repeated-partial-idempotent-repair.json`.
Owned only kit-local service/UI-test/465 test paths; no #1/#148 document
generator, #108 answers, #136 pre-submit validation, #299 merge, #2205 edits,
supporting-documents, shared endpoint, source-graph or common shell changed.
Named holds #2299, #2269, #2019 and #2205 remain untouched at their observed
heads and the PR #2205 ordering boundary was preserved. Hosted CI / PR secret
scan, fresh independent non-author exact GO, audit-go/queue/auto-merge and
issue #465 closure remain Lead/owner gates; external submission stays OFF and
full/Redis/RQ/live-provider checks remain NOT_RUN. Prior 2026-12-28 partial
repair, regenerated-artifact, partial readback, manifest-version concurrency,
reviewed-answer ownership and 2026-12-27 chronology sections below remain as
superseded historical candidate records.

## Prior partial repair of multiple invalid artifacts continuation (2026-12-28, superseded as current record)

This section supersedes the prior candidate sections below as the current
candidate record while preserving their tested revisions and history. Canonical
ready PR #2350 now carries exact tested source revision
`4330397d2ee16bb0caf96d8712cbcaa6cc18255a` (tree
`671111f9397a070f645f5a29355e113041d3f47a`) on `MulattoTech/sweep-1255-465`,
following prior head `0c397e54b6d0d6756dfbc1cf74967e4b3c8496f7`. Live main
`fd49c00a234553d2323cedbd53c5517cadf2f7a0` merged cleanly in projection tree
`bf39df9e6432341042db34acf8556117ad1acebe`.

This kit-local continuation advances reopened kit repair when multiple selected
artifacts are invalid:

- Kit-local preparation now appends a new immutable repaired manifest version
  when a strict-valid candidate binds at least one formerly invalid artifact as
  a non-missing verified artifact while other formerly invalid artifacts remain
  explicit clean missing entries for review (for example a malformed document
  digest marked `generation_failed`). Identity tampering, candidate manifests
  with any remaining invalid artifact and repairs resolving zero formerly
  invalid artifacts remain `409 APPLICATION_KIT_MANIFEST_CHANGED` with no
  append; an invalid latest manifest is never returned as an idempotent
  success.
- Historical invalid versions remain immutable partial readback with unchanged
  still-valid selected artifacts, non-normalized invalid entries, preserved
  reviewed-answer export bytes and strict follow-up gating. Unresolved
  follow-up repair leaves a clean missing follow-up artifact (`404
  APPLICATION_KIT_FOLLOW_UP_NOT_FOUND`) while old invalid follow-up downloads
  remain `409 APPLICATION_KIT_MANIFEST_CHANGED`; a still-valid follow-up
  artifact stays downloadable exactly before job change and `409
  APPLICATION_KIT_FOLLOW_UP_CHANGED` afterwards. Preparation never changes
  application state or authorizes submission or sending.
- The kit-local UI re-reads the latest manifest after
  `APPLICATION_KIT_MANIFEST_CHANGED` (accepting only review-only
  `PREPARATION_ONLY` manifests), so another valid repair version that already
  won replaces stale partial readback with the winner's preserved valid
  downloads and explicit missing/failed review details while clearing stale
  review flags and retaining typed operator question/answer text; failed
  refresh falls back to the previous verified readback.
- Baseline reproduction failed before the fix: three new SQLite regressions
  returned `409` instead of `200`. Added SQLite, route, PostgreSQL, web and
  mounted browser partial-repair/conflict regressions; zero-progress repair
  remains refused while retaining the operator answer export text.

Exact-head commands and results on
`4330397d2ee16bb0caf96d8712cbcaa6cc18255a`:

| Command | Result |
| --- | --- |
| Lock-matched Python preflight (`prepare-worker-python.ps1`, exact expected head) | PASS: isolated Python 3.12.10, `pip check` clean |
| Focused kit pytest (11 files, including new partial repair, unresolved follow-up and conflict regressions) | 68 passed in 66.08s |
| Targeted web Vitest (5 kit files + `application-answer-matching-root-retry.test.tsx`) | 6 files / 68 tests passed in 24.57s |
| `npm --prefix apps/web run build` | PASS in 324 ms; typecheck + Vite; `dist/assets/index-CDm9mMr0.js` 1,842.65 kB (sha256 `01cf3cc14cc84dc1fc523f94043d561d7849beb1f8db8dd22728ac2f928d449f`); existing chunk advisory only |
| Affected state-machine/preview regression | 37 passed, 620 subtests passed in 9.89s |
| Mounted headless Chromium under named slot lease (12 tests including reopened partial-repair conflict winner refresh with retained operator text/lineage/follow-up gating) | 12 passed in 106.38s; slot-1 claimed at 2026-12-28T14:45:40Z and released with exit 0; loopback-only synthetic SQLite; screenshot dir unset; no containers/Redis/live provider |
| Guarded disposable PostgreSQL 17 (`python -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 5 -- .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_application_kit_manifest_postgres_465.py`) | 5 passed, 6 subtests passed in 9.56s; fixture `mjobs-fixture-d841ce52f35e`, container `1d77b5ec620ad43496c62caad1cb9e89fd55024a4ce12805e2ce7f586c63b1d6`, image `sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f` on `127.0.0.1:13557`; disposed; guard audit exit 0 and empty |
| Catalogue, progress validate, progress_dashboard check, `git diff --check`, `commit_provenance --commit 4330397d2` | PASS / PASS / CURRENT / PASS / PASS (7 source files) |

Details and receipts: `docs/evidence/2026-12-28-mj-ref-054-partial-repair-lineage.json`.
Owned only kit-local service/UI/465 test paths; no #1/#148 document generator,
#108 answers, #2205 edit, supporting-documents, shared endpoint, source-graph or
unrelated inherited path changed. Named holds #2299, #2269, #2019 and #2205
remain untouched at their observed heads and the PR #2205 ordering boundary was
preserved. Hosted CI / PR secret scan, fresh independent non-author exact GO,
audit-go/queue/auto-merge and issue #465 closure remain Lead/owner gates;
external submission stays OFF and full/Redis/RQ/live-provider checks remain
NOT_RUN. Prior 2026-12-28 regenerated-artifact, partial readback,
manifest-version concurrency, reviewed-answer ownership and 2026-12-27
chronology sections below remain as superseded historical candidate records.

## Prior regenerated invalid kit artifact continuation (2026-12-28, superseded as current record)

This section supersedes the prior candidate sections below as the current
candidate record while preserving their tested revisions and history. Canonical
ready PR #2350 now carries exact tested source revision
`092a5992658b0e779a6b3a50c673c029e91b814d` (tree
`d51020cd4a4bda7471e67b1046a5fbf1b0412996`) on `MulattoTech/sweep-1255-465`,
following prior head `bceb7d49610a2c2b75b05e2fe69711981e149c12`. Live main
`fd49c00a234553d2323cedbd53c5517cadf2f7a0` merged cleanly in projection tree
`d4a35daa411cea0eb749dd5b274c46e54c7398b5`.

This kit-local continuation advances reopened kit preparation after a formerly
selected artifact becomes invalid:

- Persisted-manifest preparation still strictly verifies signed identity,
  profile/job lineage and artifact key structure, then keeps any artifact-level
  invalid names. When the candidate manifest is itself strict-valid and
  bound-resolves every formerly invalid artifact to a non-missing verified
  artifact, preparation appends a new immutable manifest version. Identity
  tampering, malformed document digests and any candidate that leaves a
  formerly invalid artifact missing/invalid remain `409
  APPLICATION_KIT_MANIFEST_CHANGED` with no append; an invalid latest manifest
  is never returned as an idempotent success.
- Old invalid versions remain immutable and partial-readback readable with
  unchanged still-valid selected artifacts, non-normalized invalid entries and
  strict invalid-follow-up download refusal. Regenerated versions preserve
  still-valid selected artifacts/lineage and follow-up gating: follow-up
  downloads for old and new versions return exact bytes before job change and
  `409 APPLICATION_KIT_FOLLOW_UP_CHANGED` afterwards. Preparation never
  authorizes submission or sending.
- The kit-local UI consumes the regenerated 200 manifest response, replaces the
  partial invalid readback with the new version, clears the integrity-check
  marker, enables exact downloads from the regenerated version, and retains
  unsubmitted reviewed-answer question/answer text and reviewed state.
- Baseline reproduction failed before the fix: the new SQLite reopened
  reviewed-answer regeneration test returned `409` instead of `200`. Existing
  manifest route/binding/PostgreSQL safety tests were advanced to verify
  regeneration success only with strict-valid bound resolution while keeping
  identity tamper, malformed digest and unresolved/missing artifact refusals;
  the mounted browser partial-refusal test now uses an unresolvable malformed
  cover digest, and new web plus mounted browser regeneration regressions were
  added.

Exact-head commands and results on
`092a5992658b0e779a6b3a50c673c029e91b814d`:

| Command | Result |
| --- | --- |
| Lock-matched Python preflight (`prepare-worker-python.ps1`, exact expected head) | PASS: isolated Python 3.12.10, `pip check` clean |
| Focused kit pytest (11 files, including new regeneration regression and advanced route/binding safety tests) | 63 passed in 67.30s |
| Targeted web Vitest (5 kit files + `application-answer-matching-root-retry.test.tsx`) | 6 files / 67 tests passed in 31.11s |
| `npm --prefix apps/web run build` | PASS in 420 ms; typecheck + Vite; `dist/assets/index-D6XKLzkD.js` 1,842.52 kB; existing chunk advisory only |
| Affected state-machine/preview regression | 37 passed, 620 subtests passed in 14.09s |
| Mounted headless Chromium under named slot lease (11 tests including reopened partial refusal and reopened reviewed-answer regeneration with retained edits/lineage/follow-up gating) | 11 passed in 100.67s; slot-1 claimed at 2026-12-28T14:20:01Z and released with exit 0; loopback-only synthetic SQLite; screenshot dir unset; no containers/Redis/live provider |
| Guarded disposable PostgreSQL 17 (`python -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 5 -- .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_application_kit_manifest_postgres_465.py`) | 4 passed, 6 subtests passed in 9.64s; fixture `mjobs-fixture-e1dd338ec9bf`, container `487191ecda005bfb52c5c64d807c01051af7b5b13ebec7b9b96d063b0e6632aa`, image `sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f` on `127.0.0.1:35871`; disposed; guard audit exit 0 and empty |
| Catalogue, progress validate, progress_dashboard check, `git diff --check`, `commit_provenance --commit 092a59926` | PASS / PASS / CURRENT / PASS / PASS (6 source files) |

Details and receipts: `docs/evidence/2026-12-28-mj-ref-054-regenerated-artifact-lineage.json`.
Owned only kit-local service/test paths (`services/applications/kit_manifest.py`,
kit-local web test and 465 unit/integration/browser tests plus this evidence);
no #148 generator, #1 readback, supporting-documents, shared endpoint,
source-graph or unrelated inherited path changed. Named holds #2299, #2269,
#2019 and #2205 remain untouched at their observed heads and the PR #2205
ordering boundary was preserved. Hosted CI / PR secret scan, fresh independent
non-author exact GO, audit-go/queue/auto-merge and issue #465 closure remain
Lead/owner gates; external submission stays OFF and full/Redis/RQ/live-provider
checks remain NOT_RUN. Prior 2026-12-28 partial readback, manifest-version
concurrency, reviewed-answer ownership and 2026-12-27 chronology sections
below remain as superseded historical candidate records.

## Prior partial selected-artifact readback continuation (2026-12-28, superseded as current record)

This section records the prior continuation and supersedes the earlier
candidate sections below. Canonical ready PR #2350 carried exact tested source revision
`7cd6be28a4a1b6d6ee1ab6f97e18b78a51e9ca15` (tree
`3635467df78b703792dc6bf86e401b7bb5e68760`) on `MulattoTech/sweep-1255-465`,
following prior head `5f2135ed85f4233552f4327f81a00f4574d43372`.

This kit-local continuation advances selected-artifact readback when one
selected/persisted artifact becomes invalid while a reopened kit has
unsubmitted owner edits:

- Persisted-manifest readback still verifies signed manifest identity,
  profile/job lineage and artifact key structure strictly, but no longer
  refuses every selected artifact when one artifact fails document/binding
  verification. It returns all recorded lineage fields and unchanged
  still-valid selected artifacts with a top-level `invalid_artifacts` list;
  the invalid artifact entry is never normalized or made downloadable by the
  UI. Preview readback marks only the malformed selected document/answer
  export digest as `generation_failed` instead of refusing all artifacts.
- Strict write paths (manifest append/prepare) still require every artifact
  and refuse `409 APPLICATION_KIT_MANIFEST_CHANGED` when the latest persisted
  manifest has an invalid artifact; invalid follow-up download remains a 409
  refusal while a still-valid follow-up remains downloadable beside another
  invalid artifact.
- The kit-local UI recognizes `invalid_artifacts`, suppresses downloads and
  labels only the invalid artifact as failed integrity check, retains
  still-valid selected artifact downloads and signed version lineage, and
  restores that readback after an `APPLICATION_KIT_MANIFEST_CHANGED` refusal
  while clearing stale review and retaining unsubmitted owner question/answer
  text.
- Baseline reproduction failed before the fix: the new SQLite reopened
  partial-readback test returned 409 instead of 200 with still-valid
  selected artifacts. Existing manifest route/binding/PostgreSQL safety tests
  were advanced to verify partial readback, non-normalized invalid artifact
  entries, retained lineage and strict write/follow-up refusals.

Exact-head commands and results on
`7cd6be28a4a1b6d6ee1ab6f97e18b78a51e9ca15`:

| Command | Result |
| --- | --- |
| Lock-matched Python preflight (`prepare-worker-python.ps1`, exact expected head) | PASS: isolated Python 3.12.10, `pip check` clean |
| Focused kit pytest (11 files, including advanced safety tests and new partial readback test) | 62 passed in 61.40s |
| Targeted web Vitest (5 kit files + `application-answer-matching-root-retry.test.tsx`) | 6 files / 66 tests passed in 27.80s |
| `npm --prefix apps/web run build` | PASS in 337 ms; typecheck + Vite; `dist/assets/index-D6XKLzkD.js` 1,842.52 kB; existing chunk advisory only |
| Affected state-machine/preview regression | 37 passed, 620 subtests passed in 12.74s |
| Mounted headless Chromium under named slot lease (10 tests including reopened partial invalid artifact readback with unsubmitted owner edits) | 10 passed in 84.10s; slot-1 claimed at 2026-12-28T14:00:13Z and released with exit 0; loopback-only synthetic SQLite; screenshot dir unset; no containers/Redis/live provider |
| Guarded disposable PostgreSQL 17 (`python -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 5 -- .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_application_kit_manifest_postgres_465.py`) | 4 passed, 6 subtests passed in 8.15s; fixture `mjobs-fixture-985ab4db1e96`, container `65836fad73ae01ae015ea84ab441b1aadf05e5e3bef172a1c30c1422df2d2e7a`, image `sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f` on `127.0.0.1:56818`; disposed; guard audit exit 0 and empty |
| Catalogue, progress validate, progress_dashboard check, `git diff --check`, `commit_provenance --commit 7cd6be28a` | PASS / PASS / CURRENT / PASS / PASS (7 source files) |

Details and receipts: `docs/evidence/2026-12-28-mj-ref-054-partial-readback.json`.
Owned only kit-local service/UI/465 test paths; no #148 generator, #1 readback,
supporting-documents, shared endpoint, source-graph or unrelated inherited path
changed. Named holds #2299, #2269, #2019 and #2205 remain untouched, and the
PR #2205 ordering boundary was preserved. Hosted CI / PR secret scan, fresh
independent non-author exact GO, audit-go/queue/auto-merge and issue #465
closure remain Lead/owner gates; external submission stays OFF and
full/Redis/RQ/live-provider checks remain NOT_RUN. Prior 2026-12-28
manifest-version concurrency, reviewed-answer ownership and 2026-12-27
chronology sections below remain as superseded historical candidate records.

## Prior manifest-version concurrency continuation (2026-12-28, superseded as current record)

This section records the prior continuation and supersedes the earlier
candidate sections below. Canonical ready PR #2350 carried exact tested source revision
`1ca4dfd7289ca5d9df19a746275d573195ce0107` (tree
`7fcb6a336e86f0923c5d93ba84737acda540830b`) on `MulattoTech/sweep-1255-465`,
following prior head `ff399ed9810706407a3f63b923c58b65fe88a903`. Live main
`fd49c00a234553d2323cedbd53c5517cadf2f7a0` merged cleanly in projection tree
`3f6ba5f7763d85ee0e92c5f86a7c44cd566b64f8`.

This kit-local continuation advances the reviewed-answer/reviewed-manifest
ownership gap when a saved versioned manifest is reopened:

- Reviewed-answer preparation against an existing saved manifest now names
  `expected_manifest_version` (optional strict positive integer API field,
  legacy requests remain accepted). The service checks it early (before
  missing-document generation or answer export) and again inside the locked
  manifest-persistence transaction before idempotent reuse or insertion; stale
  or invalid revisions refuse with `409 APPLICATION_KIT_MANIFEST_CHANGED` and
  append no manifest version.
- The kit-local reviewed-answer editor sends the manifest version it read back
  and treats `APPLICATION_KIT_MANIFEST_CHANGED` together with
  `APPLICATION_KIT_INPUTS_CHANGED` as a stale-input refusal: stale review is
  cleared while operator question/answer text is retained for deliberate
  re-review.
- New reopened-manifest regressions cover stale concurrent prepare refusal and
  exact retry, a concurrent prepare/export race between export and manifest
  persistence (refused, operator export text remains readable and unbound), a
  competing manifest append before persistence under lock (refused, no new
  version), strict invalid version values with no writes, component refusal
  and retained operator text, and a mounted browser concurrency case on a
  reopened versioned manifest.

Exact-head commands and results on
`1ca4dfd7289ca5d9df19a746275d573195ce0107`:

| Command | Result |
| --- | --- |
| Lock-matched Python preflight (`prepare-worker-python.ps1`, exact expected head) | PASS: isolated Python 3.12.10, `pip check` clean |
| Focused kit pytest (11 files, including new manifest-version regressions) | 61 passed in 103.96s (3 new Python regressions failed before the fix) |
| Targeted web Vitest (5 kit files + `application-answer-matching-root-retry.test.tsx`) | 6 files / 65 tests passed in 37.61s (new web regression failed before the fix) |
| `npm --prefix apps/web run build` | PASS in 1.58s; typecheck + Vite; `dist/assets/index-CnFFkk7O.js` 1,842.16 kB; existing chunk advisory only |
| Affected state-machine/preview regression | 37 passed, 620 subtests passed in 14.36s |
| Mounted headless Chromium under named slot lease (9 tests: manifest, downloads, download failures, prepare recovery, readback recovery, durable reopen, reviewed answers including reopened concurrent prepare refusal/retained operator text) | 9 passed in 75.97s; slot-1 claimed at 2026-12-28T13:22:16Z and released with exit 0; loopback-only synthetic SQLite; screenshot dir unset; no containers/Redis/live provider |
| Guarded disposable PostgreSQL 17 (`python -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 5 -- .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_application_kit_manifest_postgres_465.py`) | 4 passed, 6 subtests passed in 12.14s; fixture `mjobs-fixture-ea36622a4968`, container `93910a3adf3e86a98b912d441091bf5a6c3ec94fc72a2912159ceed577cfc77d`, image `sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f` on `127.0.0.1:50539`; disposed; guard audit exit 0 and empty |
| Catalogue, progress validate, progress_dashboard check, `git diff --check`, `commit_provenance --commit 1ca4dfd7` | PASS / PASS / CURRENT / PASS / PASS (6 source files) |

Details and receipts: `docs/evidence/2026-12-28-mj-ref-054-manifest-version-conflict.json`.
Held PRs #2299, #2269, #2019 and #2205 remain untouched at their observed
heads; the PR #2205 answer-approval ordering boundary was preserved and no
shared endpoint, supporting-document, source graph or unrelated inherited path
was changed. Hosted CI / PR secret scan, fresh independent non-author exact GO,
audit-go/queue/auto-merge and issue #465 closure remain Lead/owner gates;
external submission stays OFF and full/Redis/RQ/live-provider checks remain
NOT_RUN. The prior 2026-12-28 reviewed-answer ownership and 2026-12-27
chronology sections below remain as superseded historical candidate records.

## Prior canonical candidate update (2026-12-28, superseded as current record)

This section records the prior continuation and supersedes the 2026-12-27
remote-state notes below. Canonical ready PR #2350 carried exact tested source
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
