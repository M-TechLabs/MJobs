# MJ-REQ-148 post-merge evidence (PR #1966)

Requirement MJ-REQ-148 (Distinct Application Channels), issue #149. Disposition:
**PARTIAL**. Issue #149 was open when read at 2026-12-25T09:43:42Z. Documentation and matrix
note only; no product code changed.

## Merge (GitHub API, read 2026-12-25T09:43:42Z)

- PR #1966 head: `6ec2d6bc9f1346ded11c67e9703b37953007558d`
- Merge commit: `c37c4925b895086b57c24e81a6a7c9b43b9ff9e6`
- Merged at: 2026-12-25T09:03:27Z
- GitHub reviews, review comments and issue comments returned for #1966: 0, 0, 0.

## Workflow runs with head SHA equal to the merge commit

| Run ID | Workflow | Event | Result | Attempt | Created | Updated |
|---|---|---|---|---|---|---|
| 51757387225 | Fleet control - Windows | merge_group | success | 1 | 2026-12-25T08:44:20Z | 2026-12-25T08:45:53Z |
| 51757387250 | Scoring acceptance - synthetic | merge_group | success | 1 | 2026-12-25T08:44:20Z | 2026-12-25T08:47:13Z |
| 51757387257 | Codespaces environment | merge_group | success | 1 | 2026-12-25T08:44:20Z | 2026-12-25T08:48:49Z |
| 51757387292 | AI task settings acceptance - synthetic | merge_group | success | 1 | 2026-12-25T08:44:20Z | 2026-12-25T08:46:16Z |
| 51757387336 | CI - fast | merge_group | success | 1 | 2026-12-25T08:44:20Z | 2026-12-25T09:03:08Z |
| 51759812524 | Documentation site | push | success | 1 | 2026-12-25T09:03:29Z | 2026-12-25T09:04:04Z |
| 51759812527 | MJobs deployment candidate | push | success | 1 | 2026-12-25T09:03:29Z | 2026-12-25T09:04:34Z |
| 51759812560 | CI - fast | push | success | 1 | 2026-12-25T09:03:29Z | 2026-12-25T09:09:03Z |
| 51759812644 | Secret scan - reviewed history | push | success | 1 | 2026-12-25T09:03:29Z | 2026-12-25T09:03:45Z |

## Jobs: merge-group "CI - fast" run 51757387336

| Job ID | Job | Result | Started | Completed |
|---|---|---|---|---|
| 160004274951 | Scope / heavy jobs needed | success | 2026-12-25T08:44:24Z | 2026-12-25T08:44:31Z |
| 160004275463 | Dependency review worker / Dependencies / introduced vulnerabilities | success | 2026-12-25T08:44:24Z | 2026-12-25T08:44:32Z |
| 160004275771 | Secret scan worker / Security / secret scan | success | 2026-12-25T08:44:24Z | 2026-12-25T08:44:41Z |
| 160004346814 | Python / unit and integrity | success | 2026-12-25T08:44:34Z | 2026-12-25T08:48:30Z |
| 160004346822 | Web / Vitest and production build | success | 2026-12-25T08:44:34Z | 2026-12-25T08:46:15Z |
| 160004346824 | Repository / policy and docs | success | 2026-12-25T08:44:34Z | 2026-12-25T08:44:45Z |
| 160004347264 | Integration worker / Scope / heavy jobs needed | success | 2026-12-25T08:44:35Z | 2026-12-25T08:44:46Z |
| 160004347275 | Connected acceptance worker / Scope / heavy jobs needed | success | 2026-12-25T08:44:44Z | 2026-12-25T08:44:55Z |
| 160004449370 | Integration worker / Integration / shard 3 | success | 2026-12-25T08:44:49Z | 2026-12-25T08:56:18Z |
| 160004449392 | Integration worker / Integration / shard 4 | success | 2026-12-25T08:45:35Z | 2026-12-25T08:59:20Z |
| 160004449405 | Integration worker / Integration / shard 0 | success | 2026-12-25T08:44:48Z | 2026-12-25T09:01:21Z |
| 160004449421 | Integration worker / Integration / shard 1 | success | 2026-12-25T08:44:48Z | 2026-12-25T09:02:41Z |
| 160004449426 | Integration worker / Integration / shard 6 | success | 2026-12-25T08:44:57Z | 2026-12-25T08:55:31Z |
| 160004449430 | Integration worker / Integration / shard 7 | success | 2026-12-25T08:44:49Z | 2026-12-25T08:58:47Z |
| 160004449463 | Integration worker / Integration / shard 2 | success | 2026-12-25T08:45:44Z | 2026-12-25T08:58:43Z |
| 160004449529 | Integration worker / Integration / shard 5 | success | 2026-12-25T08:45:47Z | 2026-12-25T08:59:14Z |
| 160004503151 | Connected acceptance worker / Disposable Compose / mock end-to-end (run) | success | 2026-12-25T08:45:48Z | 2026-12-25T08:54:53Z |
| 160008599168 | Connected acceptance worker / Disposable Compose / mock end-to-end | success | 2026-12-25T08:54:56Z | 2026-12-25T08:54:59Z |
| 160011794268 | Integration worker / Integration / PostgreSQL and Redis | success | 2026-12-25T09:02:44Z | 2026-12-25T09:02:58Z |
| 160011911060 | CI / required | success | 2026-12-25T09:03:01Z | 2026-12-25T09:03:07Z |

## Jobs: push "CI - fast" run 51759812560

| Job ID | Job | Result | Started | Completed |
|---|---|---|---|---|
| 160012128824 | Scope / heavy jobs needed | success | 2026-12-25T09:03:33Z | 2026-12-25T09:03:40Z |
| 160012131331 | Dependency review worker | skipped | 2026-12-25T09:03:30Z | 2026-12-25T09:03:30Z |
| 160012131367 | Secret scan worker | skipped | 2026-12-25T09:03:30Z | 2026-12-25T09:03:30Z |
| 160012197525 | Repository / policy and docs | success | 2026-12-25T09:03:47Z | 2026-12-25T09:03:58Z |
| 160012197544 | Web / Vitest and production build | success | 2026-12-25T09:03:42Z | 2026-12-25T09:06:13Z |
| 160012197645 | Python / unit and integrity | success | 2026-12-25T09:03:44Z | 2026-12-25T09:08:46Z |
| 160012199614 | Integration worker | skipped | 2026-12-25T09:03:40Z | 2026-12-25T09:03:40Z |
| 160012200409 | Connected acceptance worker | skipped | 2026-12-25T09:03:40Z | 2026-12-25T09:03:40Z |
| 160014337787 | CI / required | success | 2026-12-25T09:08:49Z | 2026-12-25T09:09:02Z |

The jobs marked `skipped` above did not run for the push event.

## Job log observations (merge-group run)

- Job 160004346814 ran `python -m pytest -q tests/unit -n 6`: 13111 passed,
  136 skipped, 2 xfailed, 12340 subtests passed.
- Job 160004503151 ran `python -m cli.mock_e2e`, `python -m cli.ui_e2e` and
  `python -m cli.ui_e2e --onboarding` among its steps; the job concluded success.
- The log lines I searched did not name the MJ-REQ-148 test files, so I have not
  confirmed from logs which integration shard ran them.

## Review performed for this record

- Who: a Claude Code worker agent, model `claude-sonnet-5-6`. This is not a
  GitHub review and not the independent review required by the merge gate.
- Commit: `d6c7e162c63c83bda1a7bf61782c1b28feb6b995` (`origin/main`).
- `origin/main` then advanced to
  `7bb85e75f22b588663216669df0097ffe03ac55c`. The 20 files changed by #1966
  show no difference between the merge commit and that commit
  (`git diff --stat`).
- Opened, in part unless stated: the migration
  `migrations/versions/20261223ac01_distinct_application_channels.py` (whole),
  `services/dedupe/routes.py`, `services/documents/generate.py`,
  `apps/api/main.py`, `apps/web/src/job-application-actions.tsx`,
  `apps/web/src/main.tsx`,
  `tests/integration/test_distinct_application_channels_148.py`, the merge-commit
  diffs of `services/applications/external_capture.py`,
  `apps/api/daily_review_inbox_routes.py` and `generate.py`, and
  `docs/evidence/2026-12-24-mj-req-148-channel-review-fixes.md`.
- Other files changed by #1966 were not reviewed.
- Test run, 2026-12-25T09:42:38Z to 09:43:00Z, Windows: `python -m pytest -q` on
  `tests/unit/test_application_channels_148.py`,
  `tests/unit/test_application_channels_migration_148.py`,
  `tests/integration/test_distinct_application_channels_148.py`,
  `tests/integration/test_daily_review_inbox_routes_461.py`,
  `tests/unit/test_daily_review_inbox.py` and
  `tests/integration/test_external_application_capture.py`: 48 passed.
- The same command at `7bb85e75f22b588663216669df0097ffe03ac55c`,
  2026-12-25T09:43:59Z to 2026-12-25T09:44:24Z: 48 passed.
- `python -m alembic heads` at that commit: single head `20261223ac01`.

## Known gaps

- Bulk fan-out: with `ALL_DISTINCT`, `prepare` takes
  `route_plan["selected"][0]` and prepares one application. Separate
  applications need a separate per-route request.
- Web policy control: a `git grep` of `apps/web` for
  `application_channel_policy` and `SEPARATE_APPLICATIONS` found nothing.
- PostgreSQL migration over existing data, and its downgrade: NOT_RUN. The
  channel integration test I opened uses SQLite. From code reading only, the
  constraint name the upgrade drops matches PostgreSQL's default for the
  original unnamed constraint.
- Channel-specific browser E2E and live providers: NOT_RUN.
- External application submission was not performed.
