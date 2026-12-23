# MJ-REF-055 (#466): rate eligibility and observation-time guards

Result: **PARTIAL**. #466 stays open. Synthetic fixtures only; no submissions or provider calls.
"Changed behaviour" and the early "Checks" describe `e69995c76`, the commit that added this
file. The recording control was added at `342ad0d13`; its section below describes the REAL-only
scope decided later. The checklist and gaps describe the current branch.

## Changed behaviour

- A percentage is returned only for a sample of at least 5 applications with at least one
  report in that category. Otherwise the rate is `null`, and counts and unknowns remain.
- The view calls a percentage a minimum ("at least"), because an unreported milestone is
  unknown rather than negative.
- New version reports and observations dated more than 5 minutes ahead are rejected (422).
- Fixes a regression from `dde93594f`: rows stored without microseconds returned 409 on an
  identical replay and fell outside an inclusive `since` bound. Stored values are now
  canonicalised when read; no migration or data rewrite.
- The PostgreSQL retry test now expects the canonical stored timestamp.

## Checks (Windows, Python 3.12, SQLite)

| Check | Result |
| --- | --- |
| `pytest tests/integration/test_resume_outcome_observations.py` | 15 passed |
| Same tests against the previous service file | 5 failed, 10 passed |
| `vitest run src/resume-outcome-analytics.test.tsx` | 7 passed |
| `npm run lint`, `tsc --noEmit`, `npm run build` | PASS |
| `tools.verification.catalogue`, `progress validate`, `progress_dashboard --check` | PASS |
| `tools.ci.check_repository`, `git diff --check` | PASS |
| PostgreSQL retry suite | NOT_RUN |
| Connected Chromium test (assertions updated) | NOT_RUN |
| Ruff, dedicated secret scanner | NOT_RUN (not installed) |
| Full unit suite, hosted checks | NOT_RUN |

The 2026-12-14 browser receipt covers earlier source and does not prove this view.

## Recording control (REAL-only, owner decision item 82)

Owner decision: resume outcomes are recorded for **real** applications only. Practice (`MOCK`,
including `mock-ats` fixtures) and externally reported (`EXTERNAL_REPORTED`) applications are
refused in every layer:

- Service (`services/tracking/resume_outcomes.py`): version reports, observed outcomes and
  per-application readback raise `ResumeOutcomeNotReal` for any other target. Analytics count only
  reports whose application is still `REAL`, so reports stored before a target change do not count.
- API (`apps/api/resume_outcomes.py`): the refusal returns 422 with code
  `RESUME_OUTCOME_NOT_REAL`.
- UI (`apps/web/src/main.tsx`, `resume-outcome-recorder.tsx`): the "Resume used and outcomes"
  panel is mounted for every application in the active profile. For a non-`REAL` application it
  shows a refusal and makes no requests, so the refusal is reachable from the details pane.

For `REAL` applications the panel offers the application's prepared resume revisions, then six
outcome kinds with a date and time. It reads nothing until opened, saving a resume revision needs
a confirmation checkbox, and saved reports cannot be edited or removed. The `REAL` target is set
when an application is prepared for a route other than `mock-ats`; it does not mean that anything
was submitted.

Scope is now settled as REAL-only. The issue text (#466) does not itself limit scope to REAL; the
owner decision narrows it, and the acceptance checklist below notes that.

| Check (Windows, Python 3.12, SQLite; branch head containing this document) | Result |
| --- | --- |
| `pytest tests/integration/test_resume_outcome_observations.py` | 19 passed, 2 subtests passed |
| `vitest run resume-outcome` (two files) | 13 passed |
| `tsc --noEmit` (`npm --prefix apps/web run typecheck`) | exit 0 |
| `python -m tools.verification.progress validate` | PASS |
| `python -m tools.verification.commit_provenance --commit HEAD` | PASS |
| Ruff | NOT_RUN (not installed) |
| Web build, control seen in a running app | NOT_RUN |
| PostgreSQL retry suite `tests/integration/test_resume_outcome_retries_postgres.py` | NOT_RUN: needs `MJOBS_TEST_POSTGRES_URL` and a fixture slot grant. Its setup now inserts REAL application rows; the helper was checked only against SQLite. |
| Connected Chromium test `tests/browser/test_resume_outcome_analytics_connected.py` | NOT_RUN: needs a built `apps/web/dist` and Playwright; it skips without the build. It now marks its synthetic application REAL and posts to the API. |
| Hosted checks, independent audit of the final head | NOT_RUN |
| Full unit suite | NOT_RUN |

## Acceptance checklist

- [ ] Link applications to immutable versions and timestamped outcomes. The service and API
  do this for `REAL` applications only, per the owner decision; practice and external reports
  are refused. Prerequisite MJ-REQ-121 is PARTIAL.
- [ ] Counts/rates with time windows, sample sizes and unknowns. Present, with the guards
  above. Offer, rejection and withdrawal are still merged into one "outcome" category.
- [ ] Observational labelling without causal claims. Covered by service and component tests;
  not verified in a browser on this revision.

## Other known gaps

- Several distinct resume texts all appear as "Matching resume text", so rows are hard to
  compare.
- Profile data export and restore do not include resume outcome history.
- A wrong report cannot be corrected.
- The date window filters version reports by when they were recorded, not by when the user
  applied.
- No browser test exercises the recording control.

## Later local gates (not run; prepared only)

Run from the repository root in this worktree, on the exact head under review. Heavy steps need
a free slot lock under the campaign rules (host CPU below 70%, at least 12 GB free).

```powershell
git status --short; git rev-parse HEAD

# Light: SQLite and web
python -m pytest -q tests/integration/test_resume_outcome_observations.py
npm --prefix apps/web run test -- resume-outcome
npm --prefix apps/web run typecheck

# PostgreSQL: one guarded disposable container (needs the pinned local postgres:17 image)
python -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 60 -- python -m pytest -q -rs tests/integration/test_resume_outcome_retries_postgres.py

# Chromium: the test is skipped, not passed, without a built apps/web/dist
npm --prefix apps/web run build
python -m pytest -q -rs tests/browser/test_resume_outcome_analytics_connected.py

# Pre-publication gate (heavy)
python tools/dev/prepush.py --integration
```

Hosted `CI / required` can only run after an admitted push.
