# MJ-REF-055 (#466): rate eligibility and observation-time guards

Result: **PARTIAL**. #466 stays open. Synthetic fixtures only; no submissions or provider calls.
"Changed behaviour" and "Checks" describe `e69995c76`, the commit that added this file. The
recording control was added later, at `342ad0d13` (see "Recording control"). The checklist and
gaps describe `342ad0d13`.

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

## Recording control (`342ad0d13`)

Mounted scope: "Resume used and outcomes" in the application details pane, shown only when the
application belongs to the active profile and its `target` is `REAL`. The application gets
`REAL` when it is prepared for a route other than `mock-ats`; the value does not mean that
anything was submitted.

- Reads nothing until the user opens it. Saving a resume revision needs a confirmation checkbox.
- Offers the application's prepared resume revisions, then six outcome kinds with a date and time.
- Reads back through `GET /profiles/{profile_id}/applications/{application_id}/resume-outcomes`.
- Saved reports cannot be edited or removed.

Not shown for `MOCK` applications, which include `mock-ats` fixture applications, or for
manually logged external applications (`EXTERNAL_REPORTED`).

**Mismatch with the issue contract (flagged, production unchanged):** #466 asks to link
applications to immutable resume versions and does not limit this to `REAL`. The service and API
accept any target that has a prepared resume document. The web control is narrower than both.
The Analytics empty state now names the panel and says it covers only the applications that
panel supports, so it no longer tells users to record reports for excluded applications. Widening
or keeping the limit is an open decision.

| Check at `342ad0d13` (Windows, Python 3.12, SQLite) | Result |
| --- | --- |
| `pytest tests/integration/test_resume_outcome_observations.py` | 16 passed |
| `vitest run resume-outcome` (two files) | 11 passed |
| `tsc --noEmit`, `eslint` on changed web sources, `scripts/lint.mjs` | PASS |
| catalogue, progress, dashboard, repository policy, diff check, provenance | PASS |
| Web build, control seen in a running app | NOT_RUN |
| PostgreSQL retry suite | NOT_RUN |
| Connected Chromium test | NOT_RUN; it posts to the API and does not use the control |
| Hosted checks, independent audit of the final head | NOT_RUN |
| Ruff, dedicated secret scanner, full unit suite | NOT_RUN |

## Acceptance checklist

- [ ] Link applications to immutable versions and timestamped outcomes. The service and API
  do this. The web control covers `REAL` applications only, and prerequisite MJ-REQ-121 is
  PARTIAL.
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
