# MJ-REF-049 (#460) narrow-window campaign rate denominators

Local read-only evidence and held correction on 2026-12-26.

## Scope and revision

- Worktree: `H:/DEV/Orca/workspaces/MJobs/burst-460-rate-cohort`, branch
  `MulattoTech/burst-460-rate-cohort`, starting at fresh main
  `fdd0adfc2702fe94b6cc2901ef62aa2085c01c8c` (contains merged PR #2274 at
  `7ba322bd2aefa0c50754eb658dfccc521cac9437`; `main` and `origin/main` matched).
- Live issue #460 (`MJ-REF-049`) is OPEN; PR #2274 is MERGED with empty
  `closingIssuesReferences`. Nearby 460 worktrees (`gap-460-analytics`,
  `closure-460-post-2274`) are clean and settled; the older `luna-460` worktree
  is clean and predates the merged #460 slices. No open PR overlaps this scope.
- Scope is campaign analytics only. Acceptance matrices and other issues were
  not modified.

## Documented contract check

`docs/CAMPAIGN_ANALYTICS_LINEAGE.md` defines stage counts with per-stage window
filtering and never defines a shared cohort across application creation and
stage event occurrence:

- `applications` counts attributed applications **created** in the window.
- `responses`, `interviews` and outcome events count explicit events that
  **occurred** in the window on any attributed application, including
  applications created outside it.
- `qualified_matches` / `match_results` are both in-window match captures for
  the group, and `outcomes.unknown` is a subset of in-window applications.
- The API exposes counts, sample sizes and bounded drill-through records; it
  does not define response/interview rates. Those rates (and the funnel chart's
  `/ N apps` denominators) were derived in `apps/web/src/campaign-analytics.tsx`.

Consequently, only the qualified rate and unknown-outcome rate use same-cohort
numerator and denominator. Before this correction, response/interview rates and
the `/ N apps` denominators on response/interview/outcome rows mixed cohorts
when an application and its stage event fell in different windows.

## Reproduced defect before correction

Using the SQLite integration fixture (`_application` created 2026-10-08 with
in-window responses/interview on 2026-10-10, plus an application created
2026-10-10), `GET /profiles/fixture/campaign-analytics` for
`start_at=2026-10-10T00:00:00Z&end_at=2026-10-10T23:59:59Z` returned:

```json
{
  "applications": 1,
  "responses": 2,
  "interviews": 1,
  "outcomes": {"offers": 0, "rejections": 0, "withdrawals": 0, "unknown": 1},
  "sample_sizes": {"applications": 1, "raw_application_events": 3,
                   "deduplicated_application_events": 3, "outcome_unknown": 1},
  "drilldown_application_ids": ["app-new"],
  "drilldown_response_application_ids": ["app-old", "app-old2"],
  "drilldown_interview_application_ids": ["app-old"]
}
```

The panel therefore rendered `response 200.0% (2/1)` and `/ 1 apps` beside two
responses whose applications were not the single in-window application. The
status `outcomes.unknown=1` and counts themselves follow the documented
contract and were left unchanged.

## Held local correction

- `apps/web/src/campaign-analytics.tsx`: response/interview/outcome rates and
  application denominators are shown only when the bounded drill-through
  records prove every counted event belongs to an application created in the
  window. When counted events belong to applications created outside the
  window, the rate is labelled `not comparable (N <event>s from ... created
  outside this window)` and the application denominator is omitted. When the
  required drill-through lists are truncated, the rate is labelled
  `unverified (drill-through truncated)` and the denominator is omitted.
  Qualified and unknown-outcome rates are unchanged.
- `apps/web/src/campaign-analytics.test.tsx`: added mixed-cohort, truncated and
  zero-in-window-application regressions.
- `tests/integration/test_campaign_analytics_funnel.py`: added
  `test_narrow_window_keeps_application_and_event_cohorts_independent` locking
  the documented independent window counts and drill-through membership.
- `docs/CAMPAIGN_ANALYTICS_LINEAGE.md`: documented the per-stage window
  filtering and when the panel may present rates/application denominators.

The correction is held locally without push, PR, or external writes for
separate coordination and independent review.

## Executed targeted checks

All checks ran individually on 2026-12-26 in the worktree above.

| Command | Result |
| --- | --- |
| `python -m pytest -q -p no:cacheprovider tests/integration/test_campaign_analytics_funnel.py -k "narrow_window_keeps_application_and_event_cohorts_independent or time_window_filters_each_stage_and_preserves_configuration"` | 2 passed, 12 deselected |
| `npm --prefix apps/web ci --no-audit --no-fund` | 232 packages installed in this worktree |
| `npm --prefix apps/web test -- src/campaign-analytics.test.tsx` | 14 passed |
| `npm --prefix apps/web run build` | passed (`tsc --noEmit` and `vite build`; Vite large-chunk advisory only) |
| `python -m pytest -q -p no:cacheprovider tests/browser/test_campaign_analytics_worker_460.py::test_worker_campaign_versions_reconcile_in_chart_drillthrough` | 1 passed (headless Chromium, loopback fixture) |
| `git diff --check` | passed |

## Limitations / NOT_RUN

- Full test suites, the full API/connected browser files, PostgreSQL/Redis,
  Docker gitleaks, hosted CI, push/PR creation, and independent non-author
  review are NOT_RUN or not performed for this held local correction.
- #460 / MJ-REF-049 remains OPEN/PARTIAL; no acceptance status changed.
