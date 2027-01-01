# MJ-REQ-018 (#19): ATS review and browser-fallback boundary correction

Date: 2026-12-28 UTC. Requirement: issue #19 / MJ-REQ-018.
Preserved candidate: `e1c31c8c149a41b4eaa44c52af0a120fb555b238`
(`7e3bdd08cd159d99e2c7b165f752f8235a334ca7` source/test plus docs-only handoff).
Current protected main projection base:
`c556cfebc14ad62e61aab27ef839063f17a1f5f4`.
Projected candidate commits: `2613e2f1c` (source) and `fad14b253` (docs/handoff).
Follow-up source/test revision:
`0ee228a90ebf3cfe56ebd336ad651de8fcaf31a3` (this evidence document is the
docs-only follow-up).

`git rebase --onto c556cfebc14ad62e61aab27ef839063f17a1f5f4
c90cb6d0a014fa2e704ddd369671bdc349fe8265 MulattoTech/dsh-0505-19-finish`
replayed the four candidate commits without conflict on the current protected
main. The intervening main delta touched only
`tests/unit/test_dev_fixture_guard.py` and `tools/dev_fixture_guard.py`, which
are disjoint from all #19 paths. `git diff --name-only
c556cfebc14ad62e61aab27ef839063f17a1f5f4..HEAD` contains only the seven #19
source/test/evidence/handoff files.

## Local correctness gap found in non-author review

The preserved candidate routed the no-structured-endpoint outcome on
`detected.status != "MATCH" or not detected.provider`, which also includes
`detected.status == "AMBIGUOUS"`. With an exact-origin browser fallback
configured, an ambiguous ATS page (synthetic Greenhouse plus Workday signals)
raised `COMPANY_BROWSER_FALLBACK_REQUIRED` and masked the existing
`COMPANY_ATS_REVIEW_REQUIRED` safety review path. That contradicts the
candidate's own boundary that conflicting ATS identities still require
explicit review and the evidence claim that browser fallback applies only
when no ATS is detected.

The pure fail-closed fallback input also accepted `available: true` without a
verified origin (selecting browser fallback), allowed `available: false` with
a contradictory `BROWSER_ORIGIN_CONFIGURED` reason, and classified a non-string
`MJOBS_BROWSER_COLLECTION_ORIGINS` value as unconfigured rather than invalid.

## Correction delivered in `0ee228a90ebf3cfe56ebd336ad651de8fcaf31a3`

- `services/company_discovery/flywheel.py`: configured browser fallback is
  evaluated only for `detected.status == "NO_MATCH"` with no detected
  provider. `AMBIGUOUS` ATS detection keeps the existing
  `COMPANY_ATS_REVIEW_REQUIRED` review outcome.
- `services/discovery/sources/strategy_decision.py`: an available browser
  fallback requires a valid trusted origin; an unavailable fallback never
  reports the configured reason; a non-string browser-origin configuration
  returns `BROWSER_CONFIGURATION_INVALID`.
- Regression tests added in
  `tests/unit/test_mj_req_018_strategy_decision.py` and
  `tests/integration/test_mj_req_018_structured_first_browser_decision.py`
  using only synthetic loopback/fake sources and fail-closed browser guards.

## Exact-head commands on the projected tree

Interpreter prepared by the protected handoff script:

```text
H:/DEV/MJobs-campaign/handoffs/prepare-worker-python.ps1
  -Worktree H:/DEV/Orca/workspaces/MJobs/dsh-0505-19-finish
  -ExpectedHead 371303f33e8f92c0a3d16866c7e31c07f4680f9a
```

Result: PASS (lock-matched isolated Python 3.12.10; `No broken requirements found.`).

```text
-m pytest -q -p no:cacheprovider
  tests/unit/test_mj_req_018_strategy_decision.py
  tests/integration/test_mj_req_018_structured_first_browser_decision.py
  --tb=short
```

Result: **55 passed** in 2.59s, zero failed/skipped.

Affected lock-matched suite (same 20 files listed in
`docs/evidence/2026-12-28-mj-req-018-structured-first-browser-decision.md`):
**382 passed, 184 subtests passed** in 87.69s, zero failed/skipped.

Adjacent suite (same six files listed in the prior evidence document):
**46 passed, 4 skipped** (PostgreSQL-gated cases require
`MJOBS_TEST_POSTGRES_URL`; not counted as passed), 2 subtests passed in 27.04s.

`tests/integration/test_ats_migration_retention.py -k ambiguous -q`:
**1 passed**, 4 deselected in 2.29s.

Repository gates on the projected tree:

- `python -m tools.verification.commit_provenance --commit HEAD`: PASS
  (docs-only commit); `--commit 0ee228a90`: PASS (provenance complete for
  4 source files).
- `python -m tools.verification.catalogue`: PASS.
- `python -m tools.verification.progress validate`: PASS.
- `python -m tools.verification.progress_dashboard --check`: CURRENT.
- `python -m tools.ci.check_repository`: PASS (0 errors).
- `python -m tools.ownership_index --check`: current.
- `git diff --check`: PASS.

Resource gate observed before tests: FreePhysGiB 18.11 (>= 8),
CommitPct 67.2 (<= 90). After tests: FreePhysGiB 19.39, CommitPct 65.5.

## Held boundaries and remaining gates

- No edits to #57, #71, #78 or #132 paths; no changes to held shared
  discovery files or planning acceptance records.
- No real provider/site call, browser/Playwright launch, OCR runtime,
  PostgreSQL/Redis/WSL/Docker container, full suite, nested worker, submission,
  settings or production operation was used.
- Hosted `CI / required`, independent non-author review of this follow-up
  revision, PR CI/secret scan, publication, merge queue, deployment and owner
  acceptance reconciliation are recorded with the PR or remain NOT_RUN.
- Because this follow-up edits candidate bytes, another independent non-author
  review is required on the exact published head before any GO or merge.
- MJ-REQ-018 / issue #19 remains OPEN/PARTIAL; `Refs #19` only, no `Closes`.
  Issue #132 OCR remains independent and environment-blocked.
