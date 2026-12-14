# Recently viewed jobs — exact-candidate verification (2026-12-14)

Issue: [MulattoTech/MJobs#919](https://github.com/MulattoTech/MJobs/issues/919) (MJ-TH-015).

Protected base and current `main` at verification:
`cca468edeecbc44ffded077dd667efcc82fffc2d`.

Merged delivery under test: PR #930, merge
`6be9decb5520c9a4827bcee5aad5b89d97c80f38`, verified as an ancestor of the
protected base. Prior records are the #1309 parity-catalog reconciliation and
the #1315 local run pinned to protected `64a3275b4ad7483de65b85928134f315217d4113`.
Both are historical for their own revisions and do not replace this run.

This record is documentation-only. It changes no runtime source and does not
replay the catalog reconciliation or add a second recently-viewed feature. It
re-runs the dedicated recently-viewed checks on the exact protected base
because older runs on other revisions cannot certify this candidate.

## Live issue contract

On 2026-12-14, issue #919 was OPEN with all seven acceptance boxes unchecked.
This record does not change GitHub checkboxes, check status, merge state or
deployment state. It records local evidence against the live text only.

## Fresh checks on the exact candidate

All commands ran in this worktree on the protected base above. Synthetic
temporary SQLite databases only; no private TalentHop data, provider traffic,
credential, external request, Chromium, PostgreSQL or production resource was
used. The web dependency cache was copied locally after the
`apps/web/package-lock.json` SHA-256 `C4B647FB70E0FAA1534B37AD13C285ECF6A32687A910A396A0D03F57EDCB7980`
matched the donor copy; no global package was changed.

| Check | Command | Result | Receipt (filename and digest only) |
| --- | --- | --- | --- |
| Merge ancestry | `git merge-base --is-ancestor 6be9decb5520c9a4827bcee5aad5b89d97c80f38 HEAD` | exit 0 | worktree Git state |
| SQLite API/migration acceptance | `python -m pytest -q -p no:cacheprovider --junitxml=<receipt> tests/integration/test_recently_viewed.py tests/integration/test_recently_viewed_migration.py` | 8 passed, 10 subtests passed, 0 failed/errored/skipped, 10.84 s | `<private-root>/recently-viewed-sqlite-junit.xml`, SHA-256 `6F3A4C41CE8008C35EB5B1B4F07DB9CF10845F57117E6479DD4E67B8657BFD79` |
| Frontend unit acceptance | `npm --prefix apps/web test -- --coverage.enabled=false src/recently-viewed-panel.test.tsx src/recently-viewed-client.test.ts` | 2 files, 10 tests passed | `<private-root>/recently-viewed-vitest.txt`, SHA-256 `1EFB8DF41A5BC2A2D632398CC54D5EFD6EB98796DEDB4DE4EEDA30A77B691C81` |
| TypeScript | `npm --prefix apps/web run typecheck` | exit 0 | `<private-root>/typecheck.txt`, SHA-256 `D6B13BB502010D299572BECB6CC0DB8F6022C2D35EE152BDB1738EB52C7E9277` |

| Whitespace | `git diff --check` | exit 0 | worktree Git state |

`<private-root>` is a private receipt root outside the repository; only the
receipt filenames and digests are recorded here, not the private root path.

The SQLite selection covers the whole `RecentlyViewedTests` class and both
migration tests: `test_explicit_open_only_separate_from_tracking_and_applications`,
`test_closed_canonical_jobs_are_unavailable_without_mutating_visits`,
`test_profile_isolation_clear_and_database_reopen`,
`test_clear_expired_only_history_preserves_other_profile`,
`test_bounded_order_dedup_and_retention`,
`test_missing_job_profile_invalid_limit_and_stale_row`,
`test_empty_upgrade_and_downgrade`, and
`test_populated_downgrade_refuses_to_discard_views`.

## Criterion-to-evidence

1. **Explicit open records a bounded, profile-scoped visit without save/apply/submit.**
   `services/tracking/recently_viewed.py::record_job_view` writes only
   `profile_job_views`; `apps/api/recently_viewed.py` exposes POST
   `/profiles/{profile_id}/jobs/{job_id}/view`; `apps/web/src/main.tsx::showJob`
   calls it only from an explicit detail open. Covered locally by
   `test_explicit_open_only_separate_from_tracking_and_applications`, which
   asserts ACTIVE disposition, preserved other-profile SAVED state, unchanged
   search history, unchanged application count and unchanged
   `JOB_DISPOSITION`/`JOB_NOTE` audit count. **PASS on this candidate.**
2. **Reload in deterministic most-recent order, deduplicated, removed/stale handled honestly.**
   Monotonic per-profile `visit_order`, replace-on-reopen upsert, descending
   order, outer join to jobs/companies, and explicit `MISSING` /
   `NO_LONGER_OPEN` labels. Covered locally by
   `test_bounded_order_dedup_and_retention` (120 synthetic visits, 100 retained,
   order 104..005, reopen dedupe) and
   `test_missing_job_profile_invalid_limit_and_stale_row` (removed job row has no
   title/company and reason `MISSING`), plus the database-reopen check in
   `test_profile_isolation_clear_and_database_reopen`. **PASS on this candidate.**
3. **Profile isolation, retention and clear; no external telemetry.**
   Every read/write predicate and the DELETE clear are scoped by `profile_id`;
   the visible window is 90 days and the physical cap is 100. Covered locally
   by `test_profile_isolation_clear_and_database_reopen` (two profiles, reopen,
   clear one, other unchanged) and
   `test_clear_expired_only_history_preserves_other_profile` (expired-only clear
   deletes only that profile's rows). The web client calls only the same-origin
   API; the code path has no telemetry sink. **PASS on this candidate.**
4. **Saved-only behavior is disabled with an accessible explanation.**
   `apps/web/src/recently-viewed-panel.tsx` renders "A visit is not a save or an
   application. Saved-only filtering is unavailable in this visit list." and
   the panel test asserts that text. No saved-only control is offered in the
   visit list, so there is no enabled-but-inconsistent filter. **PASS on this
   candidate.**
5. **Search history, job-view history, bookmarks and application outcomes remain separate in labels and counts.**
   The panel labels visits separately from saves/applications, and
   `test_explicit_open_only_separate_from_tracking_and_applications` asserts
   the search-history run list, another profile's SAVED bookmark, the
   disposition/note audit count and the application count are unchanged across
   visits. **PASS on this candidate.**
6. **Tests cover two-profile isolation, repeated visits, bounded retention, missing jobs, reload, clear/reset and zero application-state mutation.**
   The eight-test SQLite selection above covers every named behavior; the two
   frontend files cover panel/client states and response validation. The
   connected browser journey
   (`tests/browser/test_recently_viewed.py`) covers the mounted journey but was
   **NOT_RUN** in this pass because Chromium/build authority was not issued for
   this run. **PASS at the unit/integration level; browser journey NOT_RUN here.**
7. **Record protected exact-candidate checks, serialized merge and deployment/acceptance evidence independently.**
   This record supplies the exact-candidate local checks (base
   `cca468ed`, commands, results, receipt hashes). The #930 merge was already
   serialized through protected `main`. **PARTIAL:** coordinated production
   migration, authenticated deployed journey and fresh hosted checks remain
   unverified and are the exact remaining gate; see below.

## Open gates

- **Coordinated production migration.** The additive migration
  `migrations/versions/20261104rv01_profile_job_views.py` changes migration
  sources, and `infra/deploy/README.md` states changed migration sources block
  unattended rollout; a guarded operator-approved migration after verified
  backup/rehearsal is still required.
- **Authenticated deployed journey.** No deployment authority or target was
  issued to this run. The authenticated production journey remains NOT_RUN.
- **Fresh hosted checks.** GitHub Actions are disabled; no fresh hosted run was
  observed for this candidate and none is claimed.
- **Independent non-author review and serialized integration.** MJobs
  Coordination item 11 remains the sole protected integration owner and must
  arrange the independent non-author review and merge. This run does not merge,
  publish, assert check status, deploy or close the issue.
- **Chromium, PostgreSQL and production build.** NOT_RUN in this pass; they
  require the separately issued guarded slot/authority.

## Rollback

Revert this documentation-only commit. Runtime source is byte-identical to
protected base `cca468edeecbc44ffded077dd667efcc82fffc2d`, so there is no schema,
API, UI or data rollback associated with this record.
