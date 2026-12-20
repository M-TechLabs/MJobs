# MJ-REQ-017 Remote OK inventory consistency — 2026-12-20

Base: `a498343fc3e06873d8659590a6db9ac0025d4aa2`.
Design/coverage audit: https://github.com/M-TechLabs/MJobs/issues/18#issuecomment-7882205374

Remote OK search previously returned conflicting duplicate postings; detail lookup
selected the first record and a local limit could hide the conflict. The adapter
now checks canonical native identity across the returned bounded inventory before
limiting results, rejects conflicting raw evidence with SOURCE_DUPLICATE_JOB_ID,
and collapses exact repeats in original order. Identity normalization is shared
with normalize(); malformed identities receive truthful health. Inventory parsing
checks cancellation. Network policy, collector, scheduler and shared HTTP client
are unchanged. No new provider integration or source acceptance is claimed.

## Verification

Windows, Python local runtime, synthetic httpx transport and existing SQLite
integration fixtures; no Docker stack or live provider requests.

- Before fix: `python -m pytest -q tests/unit/test_remoteok_inventory_identity.py --tb=short`
  yielded 26 failed / 1 passed, reproducing conflict selection and duplicate output.
- After fix: `python -m pytest -q tests/unit/test_remoteok_inventory_identity.py tests/unit/test_remoteok_salary.py tests/integration/test_remoteok.py --tb=short`
  yielded 62 passed, 1 skipped, 451 subtests passed.
- `git diff --check`: PASS.
- Exact committed-head rerun and provenance results are recorded in the PR/handoff.
- Live source: NOT_RUN; opt-in MJOBS_ENABLE_LIVE_TESTS was not enabled.
- Full CI locally: NOT_RUN by task scope. Browser: NOT_RUN, no UI changes.
- Hosted CI and independent review: pending publication; no merge authorization.

## Remaining requirement and ownership

MJ-REQ-017 remains PARTIAL. Dice is manual preview only; WWR, Remote OK and
Remotive have scoped adapters and historical receipts; Remote Rocketship remains
fictional sandbox only. Wellfound, HiringCafe, Working Nomads and Built In still
need permitted collection contracts and implementation/evidence. Working Nomads'
November 5 permission investigation remains unresolved. Future-provider registry
architecture exists; specific future-provider integrations are not implied.

Only remoteok.py, its dedicated inventory test and this evidence note are owned.
No canonical planning records changed. Coordinator may record scoped progress
without promoting parent acceptance. Follow-ups: provider feasibility/permissions,
separately authorized Rocketship live scope, and exact-head review/CI. Rollback:
revert the scoped commit; no migrations or data changes. A conflicting provider
inventory is deliberately unavailable until corrected; no arbitrary winner is chosen.
