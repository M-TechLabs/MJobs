# Source attribution analytics

Own read-only analytics projections over persisted job-source observations,
canonical source-value selection, and profile-scoped application routes.

For MJ-REQ-202, the service reports the earliest saved candidate observation
for each canonical job, the source attached to the selected posting in the
canonical `source_resolution`, and the configured source matching the selected
application route for the requested profile. Missing or ambiguous records stay
unknown. It does not fetch providers, expose posting URLs/raw data, infer a
submission, or modify analytics state.

Discovery-speed comparisons use each named source's earliest saved observation
per job. Only jobs with observations from at least two named sources contribute
to the comparison. Tied timestamps remain ties, and median lag is measured from
the earliest observation. This metric describes local observation history; it
does not claim the employer publication time.

The API response is bounded to 5,000 canonical jobs, 50,000 sampled posting
candidates, 100 deterministic discovery-speed source rows per response and 20
tied source labels per job. Existing consumer keys stay unchanged; candidate
sample counts, discovery-speed source totals and tied-source totals each report
their own sample and truncation metadata. Application attribution requires a
real profile and reads only that profile's saved application route.

Validation:

```powershell
python -m pytest -q tests/integration/test_source_attribution_analytics.py
npm --prefix apps/web test -- src/navigation.analytics.test.tsx src/source-attribution-analytics.test.tsx
npm --prefix apps/web run build
```
