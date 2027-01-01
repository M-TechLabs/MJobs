# MJ-REQ-294 / #295 deliverable row 63 browser-proof receipt (2026-12-26)

## Scope and exact candidate

- Deliverable: row 63 "Browser tests" in
  `planning/acceptance/MJ-REQ-294-deliverables.json` (git blob
  `5017fd7f7791cbb659a8e75f8d15863321f2e836`).
- Mapped requirements: `MJ-REQ-133`, `MJ-REQ-213`, `MJ-REQ-224`,
  `MJ-REQ-255`, `MJ-REQ-256`.
- Mapped test: `tests/browser/test_full_application_e2e_213.py` (git blob
  `3291715d8e5312970dba56074e56cf4d3c2b2334`, SHA-256
  `443647fdd2d5d17221af31b9860c990d91d6ade77700efd7b273fa264e585523`).
- Exact candidate: `03f41d96576e4fa8f7f601cbc9fbfbcb0a40f842`, live
  `origin/main` at `2026-12-26T11:57Z`; worktree clean and 0 ahead/0 behind.
- This receipt is supplemental evidence only. It does not edit the manifest,
  promote row 63, or change canonical acceptance records; `#295` remains
  OPEN/PARTIAL.

## Existing exact protected proof (cited; no local rerun required)

- GitHub Actions run `51942623519` (`merge_group`, exact head
  `03f41d96576e4fa8f7f601cbc9fbfbcb0a40f842`, conclusion `success`;
  `CI / required` job success).
- Connected acceptance job
  `Connected acceptance worker / Disposable Compose / mock end-to-end (run)`
  id `160596524556`, success `2026-12-26T11:42:04Z` to `2026-12-26T11:50:56Z`.
- Job log checkout fetched exact SHA `03f41d965...` and
  `git log -1 --format=%H` returned `03f41d96576e4fa8f7f601cbc9fbfbcb0a40f842`.
  At `11:46:37Z` the job ran `npm run build --prefix apps/web`,
  `test -s apps/web/dist/index.html`, and
  `python -m pytest -q tests/browser/test_full_application_e2e_213.py ... --junitxml=outputs/ci-settings-browser.xml`;
  at `11:48:04Z` it reported `15 passed in 80.97s (0:01:20)`.
- Artifact `settings-browser-results` id `17909539697`, digest
  `sha256:c3d3c1a99d09a27eaced19355c08c110117495bd00330c9059b058c0c2510bdf`,
  created `2026-12-26T11:50:51Z`, expires `2026-12-29T11:50:51Z`, not expired.
  Downloaded `ci-settings-browser.xml` SHA-256
  `93e24e844bf385820ccc697d170e0043d624c33e66a52eed303c69d2ba407458`:
  `<testsuite tests="15" errors="0" failures="0" skipped="0" time="80.973"
  timestamp="2026-12-26T11:46:41.261474+00:00">`, with passing testcase
  `tests.browser.test_full_application_e2e_213.FullApplicationE2EBrowserTests`
  / `test_job_b_to_reviewed_single_mock_confirmation_survives_reopen`
  (`time="19.643"`, no failure/error/skipped child).
- The mapped node runs headless Chromium against isolated fictional local
  loopback API/mock fixtures while blocking non-local requests; the run's
  `ci-mock-e2e.json` artifact also records `external_submission_enabled: false`.
  This is an exact protected item-level browser proof of the MJ-REQ-213 full
  application journey on the current candidate (normalized, scored, resume and
  cover letter generated, application queued, mock ATS detected, browser form
  opened/filled, upload and questions handled, validation, one confirmed mock
  submission, durable reopen/readback).
- Because this exact protected proof already exists for row 63's mapped test
  node, no local Node 24/npm offline install, web build, or pinned
  Python/Playwright rerun was performed.

## Writer, receipt and dated-record checks

- Orca `worker-list --terminal-state active` at read showed only this dispatch
  (`ctx_25dc5a412700` / `task_c4082807e092`) and one unrelated
  `ui67-reviewed-focus-copy-composition` worker; no active `#295` row 63
  writer.
- GitHub issue `#295` is OPEN; latest comment is `2026-12-23T02:25:28Z`
  (deliverable-map claim), updated `2026-12-23T02:25:28Z`; no row 63 receipt
  and no open PR referencing `#295`.
- Newest merged dated records on main read:
  `docs/evidence/2026-12-24-mj-req-294-deliverables-acceptance.json` (tested
  base `584fc25e4e8bc8f5852c0ac83a766e1b5deb6ada`; lists deliverable 63 as
  unproven), `docs/evidence/2026-12-25-capability-matrix-reconciliation.md`
  (promotes `MJ-REQ-133` and `MJ-REQ-224` on `db234fbbe...`), and
  `docs/evidence/2026-12-25-mj-req-224-scope-amendment.md`. None updates row 63.
- Held/dated branches read: `MulattoTech/burst-295-deliverable-records` and
  `MulattoTech/review-295-held-evidence` update rows
  4, 7, 8, 16, 22, 23, 27, 28, 32, 33, 34, 35, 37, 43, 44, 47, 48, 50, 56, 67;
  `MulattoTech/accept-295-rows-bounded-1226` updates rows
  2, 14, 16, 19, 22, 40, 54, 62 plus its supplement;
  `MulattoTech/assess-295-workspace-row1-1226` covers row 1 only. None changes
  row 63.

## Actual limits and missing-proof boundary

- The cited exact proof covers one node and `MJ-REQ-213`'s mapped journey on
  exact candidate `03f41d965...`. It does not rerun or re-prove on this
  candidate the other mapped browser criteria: `MJ-REQ-133` dynamic forms
  (canonical PASS based on `db234fbbe...` / PR #1952 evidence), `MJ-REQ-224`
  seven-adapter controlled-flow contract/browser suite (canonical PASS under
  the 2026-12-25 scope amendment on `db234fbbe...`), or `MJ-REQ-255` /
  `MJ-REQ-256` responsive/accessibility browser oracle
  `tests/browser/test_responsive_design_sustain_256.py::ResponsiveJobsBrowserTests::test_jobs_fit_desktop_tablet_and_mobile_with_keyboard_selection`
  plus first-run/accessibility proofs (accepted source `ca1e62c6...`,
  2026-11-01).
- Hosted `browser-regression.yml` runs on main remained failed at read (latest
  runs `51811238704` head `675e8e782...`, `51804995142`, `51776728468` all
  failure); no exact-candidate full browser-regression pass was found.
- Therefore row 63's cross-requirement item-level browser criteria on one exact
  candidate are only partially advanced: exact item-level proof exists for
  row 63's mapped `test_full_application_e2e_213.py` node on
  `03f41d965...`, while one-candidate browser proof for `MJ-REQ-133`,
  `MJ-REQ-224`, `MJ-REQ-255`, and `MJ-REQ-256` (or a passing hosted
  browser-regression run on the exact candidate) remains missing.
- No manifest, matrix, index, code, tests, issues, CI, Docker, GUI, live
  provider, external application, or publication changes were made; local
  tests were NOT_RUN.
