> **Current workflow policy:** The required merge status is the hosted CI / required check (ruleset switched 2026-12-18; the organization-owned repository has an active ALLGREEN merge queue; MJobs / local change validation is retired as a gate; see `docs/PR_PUBLICATION_POLICY.md`). Paid hosted AI review is unavailable; DeepSeek Flash High is the accepted independent reviewer. Older hosted-review/CI gates and expired deadlines below are historical where they conflict with this policy. Missing or failed hosted checks are never PASS. Do not buy credits, raise spending limits, or enable paid automation.

# PR Queue

Planned PR units: **161**.

The queue is intentionally large for traceability, but is **not** permission to open every PR simultaneously.
Publication capacity is the live limit in `planning/PR_QUEUE.json` (`max_active_prs`, currently **64** concurrently open development PRs including drafts; see `docs/PR_PUBLICATION_POLICY.md`). The former default of 4 is retired. Integration stays serialized under one owner. Section requirements are grouped into small same-area units; provider-specific children
receive independent PR units. Empty PRs are prohibited.
