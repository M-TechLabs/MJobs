# Campaign analytics lineage and disambiguation contract

`GET /profiles/{profile_id}/campaign-analytics` is a read-only observational
report for one profile and optional inclusive UTC window. It never infers
campaign attribution from event timing, job overlap, or source overlap.

## Campaign and source lineage

| Funnel stage | Durable lineage record | Deterministic rule |
| --- | --- | --- |
| Discovered jobs | `SEARCH_RUN_COMPLETED` / `_FAILED` / `_CANCELLED` audit events | Event must carry a valid `campaign_id` and a `campaign_snapshot` with the same id. Legacy runs without that pair are reported with `campaign_id: null` and `attribution_coverage: "UNATTRIBUTED"`. |
| Qualified matches | Immutable `selected_search_match_snapshots` + `selected_search_match_results` | Snapshot `search_profile_id` is the campaign id and its `evaluated_at` must be in the window. A job is counted once per campaign at its earliest qualifying capture in the window when its captured score is at least 75 (the existing strong-match boundary). Replayed or later captures of the same job do not add another match. Completed campaign discovery finalizes one captured batch inside the worker's attempt-fenced terminal transaction using the database evaluation clock; missing, stale or concurrently edited scoring inputs publish no batch so qualified matches stay `UNKNOWN` rather than inferred. |
| Applications | `DOCUMENTS_PREPARED` audit receipt on the application with `preparation_config.campaign_id` | The newest explicit campaign receipt, ordered by receipt UTC timestamp then `document_version`, wins. Exact duplicate receipts for the same campaign remain one link. If two newest receipts agree on `campaign_id` but disagree on `campaign_configuration_version`, the campaign stays attributed and `campaign_configuration_version` is `null`. Stale malformed campaign ids or missing/null/malformed document versions older than the newest receipt timestamp are ignored; a malformed newest campaign id or missing, null, or malformed `document_version` at the newest timestamp is `INVALID`. Any campaign receipt with an unparseable or timezone-naive timestamp makes receipt ordering indeterminate and fails closed as `INVALID`. If the newest timestamp/version has conflicting campaign ids the link is `AMBIGUOUS`; no campaign receipt is `MISSING`. All three are unattributed (`campaign_id: null`) and never guessed. |
| Responses | Explicit user-reported `APPLICATION_PIPELINE_STATUS` (`RECRUITER_CONTACT`, including reviewed email-status `USER_REPORTED_EMAIL` records; payloads missing explicit `attribution` are excluded) or observed resume-outcome events (`RESPONSE`, `SCREEN`) | Counted per attributed application; duplicate events for the same application and stage count once using the earliest in-window event. |
| Interviews | Explicit user-reported pipeline status (`INTERVIEW`, `TECHNICAL_INTERVIEW`, `FINAL_INTERVIEW`, including `USER_REPORTED_EMAIL`) or observed resume-outcome event (`INTERVIEW`) | Counted per attributed application and deduplicated across both event stores and repeated statuses. |
| Outcomes | Explicit user-reported pipeline status (including `USER_REPORTED_EMAIL`) or observed resume-outcome event (`OFFER`, `REJECTED`, `WITHDRAWN`) | Offers, rejections and withdrawals are counted per attributed application with the same cross-store deduplication. `outcomes.unknown` is the number of attributed applications created in the window with no outcome event in the window. |

Job source lineage is resolved from immutable posting candidate observations
(`source_quality_observations.configured_source_id`, left-joined so candidates
missing a quality observation are never silently dropped, falling back to the
candidate's normalized `attributes.source_id`). A group source is used only
when every candidate observation for that job resolves to the same unique
source; any unresolved or conflicting observation is reported as
`source: "UNKNOWN"`. Jobs with no candidate observations fall back to the
job's recorded `attributes.source_id` when it is valid, otherwise `UNKNOWN`.

## Report semantics

- Groups are keyed by `(campaign_id, source)` and sorted deterministically.
  Records without deterministic campaign lineage appear in a group with
  `campaign_id: null` and `attribution_coverage: "UNATTRIBUTED"`. Therefore the
  sum of `applications` across groups for a window reconciles with persisted
  profile applications created in that window.
- `qualified_matches` is `null` (UNKNOWN) when no captured match batch exists
  for that campaign in the window. When at least one batch exists in the
  window, the count is known, including a measured zero.
- `sample_sizes` reports explicit denominators and sample sizes:
  `search_runs`, `runs_with_new_job_counts`, `runs_missing_new_job_counts`,
  `match_batches`, `match_results` (distinct captured result jobs for the
  group), `applications`, `raw_application_events`,
  `deduplicated_application_events`, and `outcome_unknown`.
- `drilldown` returns the deduplicated records counted in each stage
  (`qualified_matches`, `applications`, `responses`, `interviews`,
  `outcomes.offers` / `rejections` / `withdrawals` / `unknown`) and a
  `truncated` flag when any list exceeds the 500-record display bound. Counts
  remain exact when a display list is truncated.
- `time_series` reports UTC daily deduplicated counts for discovery
  (`search_runs`, `runs_with_new_job_counts`, `known_new_jobs`,
  `discovered_jobs`) and each funnel stage (`qualified_matches`, `applications`,
  `responses`, `interviews`, `offers`, `rejections`, `withdrawals`). Daily
  stage counts use the same deduplicated records as the funnel and API totals,
  including event-only days with no discovery run; the response guard rejects
  malformed daily fields or daily sums that disagree with group totals.
- Window filtering is per stage and never treated as a shared cohort.
  `applications` counts attributed applications created in the window, while
  `responses`, `interviews` and outcome events count explicit events that
  occurred in the window on any attributed application, including applications
  created outside it. `qualified_matches` / `match_results` and
  `outcomes.unknown` are same-cohort counts within their group. The panel
  derives response/interview rates and application denominators only when the
  counted event records all belong to applications created in the window;
  otherwise it shows the event counts without an application denominator and
  labels the rate not comparable (or unverified when the bounded drill-through
  records are incomplete).
- Target presentation is read-only and does not change attribution counts.
  `MOCK` records are marked `Local-only mock` and counted in `local_only`;
  `EXTERNAL_REPORTED` records are marked `Externally reported` and are neither
  local-only mock records nor automated MJobs submissions; `REAL` records have
  no target marker; missing or unrecognised legacy targets remain
  `Target not recorded`. When `local_only` is absent from a legacy payload, the
  panel derives mock counts only from complete drill-through lists whose
  records all carry a recognised target (`MOCK`, `REAL`, or
  `EXTERNAL_REPORTED`); otherwise the breakdown stays unavailable.
- Out-of-window application rows never create a campaign/source group by
  themselves; groups require an in-window discovery run, match capture or
  attributed application/stage event. An empty window therefore returns no
  zero-count groups.
- Historical captured campaign configurations are retained. If the requested
  window contains search runs, their captured snapshots are returned; a
  campaign whose only records in the window are lineage or application events
  falls back to its latest recorded historical configuration snapshots.
- All counts are observational, never causal effectiveness. External
  submission stays off and this endpoint performs no writes, provider calls,
  or application actions.

## Tests

- `tests/integration/test_campaign_analytics_api.py` covers the existing
  profile-scoped discovery report and schema.
- `tests/integration/test_campaign_analytics_funnel.py` covers a synthetic
  known funnel, duplicate captures/statuses/outcome events, ambiguous and
  malformed lineage, source disambiguation, missing outcomes, UTC windows,
  profile isolation, historical configuration retention, exact drill-through
  reconciliation, reviewed email-status events, out-of-window empty groups,
  stale malformed receipts, partially unresolved source observations, the
  500-record drill-through truncation bound, and a generated campaign
  preparation receipt.
- `apps/web/src/campaign-analytics.tsx`, `apps/web/src/campaign-analytics.test.tsx`,
  `tests/browser/test_campaign_analytics_connected_460.py`, and
  `tests/browser/test_campaign_analytics_local_only_460.py` cover mounted
  rendering, the observational funnel and daily discovery charts, interactive
  stage drill-through reconciliation, and truthful unknown/unattributed and
  target-status readback.
