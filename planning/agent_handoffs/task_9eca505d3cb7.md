# Issue #460 independent verification and query/filter provenance advancement

Status: PARTIAL; Refs #460 (MJ-REF-049). Issue #460 remains OPEN. This is
task `task_9eca505d3cb7` / dispatch `ctx_2e67fea2fc16` on branch
`MulattoTech/sweep-1300-460`.

## Protected main and holds reconciled read-only

- `origin/main` and `git ls-remote origin refs/heads/main` matched
  `a1540692692110865be4ed6ee2099ddd7c89461b`; this clean worktree started on
  that exact main. No remote writes, pushes, PR/issue edits, or CI launches
  were performed.
- `planning/CLAIMS.json` has no standing claims. Active open-PR file inventory
  was read read-only via `gh`.
- Held PR #2314 (`MulattoTech/mjobs-460-composed-571ec282`, OPEN at
  `571ec282f7f643e83b1d6df613835f6359e98e2b`) owns these seven paths and none
  was modified: `apps/web/src/campaign-analytics.test.tsx`,
  `apps/web/src/campaign-analytics.tsx`, `docs/CAMPAIGN_ANALYTICS_LINEAGE.md`,
  `services/discovery/campaign_analytics.py`,
  `tests/browser/test_campaign_analytics_local_only_460.py`,
  `tests/integration/test_campaign_analytics_api.py`,
  `tests/integration/test_campaign_analytics_funnel.py`.
- Held #459 / PR #2337 (`MulattoTech/paced-0955-459-compose`, OPEN at
  `a9949353844ec83d40de6d239f38fb56e27c84f8`) paths and the named #459 path
  boundary (`services/discovery/campaign_configuration.py`,
  `services/discovery/campaign_analytics.py`, new
  `services/tracking/campaign*.py`, `tests/unit/test_campaign*.py`,
  `tests/integration/test_campaign*.py`, `docs/evidence/*campaign*`) were not
  modified. Held PR #1964 also lists the campaign analytics component/tests;
  those paths were not modified.
- Owned paths changed by this slice: `apps/api/campaign_analytics.py`, new
  `tests/integration/test_analytics_campaign_query_contract_460.py`, new
  `apps/web/src/campaign-analytics-window-provenance.test.tsx`, the carried
  exact test files from 9665251b composition, and this handoff record.

## Independent verification of exact 9665251b and its base composition

- Original commit `9665251b78034fadf3b8f3e3f1d9c32f0d250c3b` has parent
  `0e7e433b11a8e5fcaffad103c18026a7a00e6f11` and base merge
  `6a56064961b7a39a50ebcb7cf434ea6db9bb5707`; that base is an ancestor of
  current protected main `a1540692692110865be4ed6ee2099ddd7c89461b`.
- `0e7e433b1` added `campaign-analytics-version-readback.test.tsx` blob
  `f8c9f9b5641f58cb6226622a019a84fde19afb69` (identical to `9b57a6c22`) and
  `campaign-analytics-metrics-readback.test.tsx` blob
  `c6a5675fff5b5d2fd6ed3cf6867f2647409f82df` (identical to `b7c719ba5`).
  `9665251b` added `campaign-analytics-dashboard-provenance.test.tsx` blob
  `191e266e9cb30cc8351ae8fb604e9bb3ae241600`.
- The seven PR #2314/#459 held paths had an empty diff between current main
  and `9665251b`. The three test files were carried byte-identically in local
  commits `891d7f545412f15929ad8f753fee86f70de78668` and
  `0099d99f931c83a1ef6944a7b7c631b3622527b2`.
- On the exact carried sources, the four #460 campaign-analytics web test
  files (existing `campaign-analytics.test.tsx` plus the three composed files)
  passed 32 tests. With the new disjoint mounted test file the same focused
  run passed 5 files / 36 tests.

## Disjoint advancement

- `apps/api/campaign_analytics.py` (blob
  `b63cdcf61c8c51f64b3c5b3f5ef19fe61183244e`) now fails closed on unknown,
  misspelled, or duplicated campaign analytics query selectors with HTTP 422
  `{"code": "CAMPAIGN_ANALYTICS_REQUEST_INVALID"}` before service/profile
  lookup. Previously FastAPI ignored unexpected query parameters and silently
  selected the last duplicate value, so an unfiltered all-history response or
  a different window could be returned for a malformed filter request. Valid
  single and open-ended `start_at`/`end_at` calls and the existing 404/422
  window contract are preserved; this matches the existing ambiguous-selector
  fail-closed pattern in `apps/api/main.py`.
- New `tests/integration/test_analytics_campaign_query_contract_460.py` (blob
  `44cbb4081c73da234df61cc323a0fc69f9afe5ce`) exercises the ordinary mounted
  FastAPI app through `TestClient` with an isolated temporary SQLite fixture.
  It covers unknown selectors (including `start_date`, wrong case, `profile_id`,
  `days`), duplicate start/end selectors with same or different values,
  fail-closed ordering against a missing profile, and valid single open-ended
  window results (9 subtests).
- New `apps/web/src/campaign-analytics-window-provenance.test.tsx` (blob
  `07be64a73aa56c312a816533d575e483fa165f38`) mounts the ordinary
  `CampaignAnalytics` caller and covers distinct gaps not covered by the
  carried 9665251b tests: offset/fractional UTC prop canonicalization and
  non-canonical response-window fail-closed rejection; end-only UTC day bounds
  and valid leap-day inclusive bounds; durable flow readback derivation of
  application identifiers from record sections while ignoring payload-only
  `application_ids`, colon operation-id URL encoding, and pending loading
  state; and explicit unattributed lineage statuses (MISSING/AMBIGUOUS/INVALID)
  without campaign guessing. No component or held path was edited.

## Exact tested revision and executed checks

- Exact code/test revision: `50e2564a6f83a709ad1da82e48df5e022b2e77d9`
  (tree `8034db6ddfb62ad1310bfa2d366df6a9303676f8`), parent commits
  `0099d99f931c83a1ef6944a7b7c631b3622527b2` and
  `891d7f545412f15929ad8f753fee86f70de78668` on protected main
  `a1540692692110865be4ed6ee2099ddd7c89461b`. This handoff adds only a docs
  commit after that tested source.
- `python -m pytest -q -p no:cacheprovider tests/integration/test_analytics_campaign_query_contract_460.py tests/integration/test_campaign_analytics_api.py --tb=short`
  -> 7 passed, 9 subtests in 8.12s (synthetic temporary SQLite fixtures).
- `npm --prefix apps/web test -- src/campaign-analytics.test.tsx src/campaign-analytics-version-readback.test.tsx src/campaign-analytics-metrics-readback.test.tsx src/campaign-analytics-dashboard-provenance.test.tsx src/campaign-analytics-window-provenance.test.tsx`
  -> 5 files / 36 tests passed in 1.63s (32 carried composition tests + 4 new
  tests; lockfile SHA-256 `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`
  matched the cached sibling `node_modules`; temporary junction removed after
  the run and target verified intact).
- `npm --prefix apps/web run typecheck` (`tsc --noEmit`) -> exit 0.
- `git diff --check origin/main...HEAD` -> clean;
  `python -m tools.verification.commit_provenance --commit 50e2564a6f83a709ad1da82e48df5e022b2e77d9`
  -> PASS (3 source files, complete trailers).
- Resource headroom before every heavy command stayed above the floor after
  waiting; observed run range 24.10–31.87 GiB physical free and
  61.57–71.42% committed. No subagent, Docker fixture, or full suite ran.

## Remaining evidence and NOT_RUN

- Full Python/Web suites, browser/Chromium runs, PostgreSQL/Redis, native
  runtime, Docker gitleaks / secret scan (NO SCAN GRANT), hosted `CI /
  required`, independent non-author review, remote branch push/draft PR, and
  canonical acceptance updates are NOT_RUN or outside this task boundary.
  Acceptance remains PARTIAL and #460 stays open because #459/MJ-REF-048 and
  broader campaign-lineage/browser/native criteria remain outstanding.
- Hold boundaries preserved: PR #2314 and #459/#2337 paths and PR #1964 paths
  unmodified; no remote writes, external submissions, providers, spending,
  credentials, secrets, settings, desktop windows/dialogs, or user-data
  deletions; no files from `C:\Tools\Diagnostics` or old evidence folders were
  read or run.
