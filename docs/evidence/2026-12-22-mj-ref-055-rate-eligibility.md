# MJ-REF-055 (#466): rate eligibility and observation-time guards

Result: **PARTIAL**. #466 stays open. Synthetic fixtures only; no submissions or provider calls.
The revision is the commit that adds this file.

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

## Acceptance checklist

- [ ] Link applications to immutable versions and timestamped outcomes. The service and API
  do this. The web app has no control for reporting a version or an outcome, and
  prerequisite MJ-REQ-121 is PARTIAL.
- [ ] Counts/rates with time windows, sample sizes and unknowns. Present, with the guards
  above. Offer, rejection and withdrawal are still merged into one "outcome" category.
- [ ] Observational labelling without causal claims. Covered by service and component tests;
  not verified in a browser on this revision.

## Other known gaps

- Several distinct resume texts all appear as "Matching resume text", so rows are hard to
  compare.
- Profile data export and restore do not include resume outcome history.
