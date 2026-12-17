> **Current workflow policy:** GitHub Actions run as non-blocking PR checks (enabled 17 Dec 2026 by user approval). The required status is owner-operated MJobs / local change validation (see `docs/PR_PUBLICATION_POLICY.md`). Paid hosted AI review is unavailable; DeepSeek Flash High is the accepted independent reviewer. Older hosted-review/CI gates and expired deadlines below are historical where they conflict with this policy. Missing or failed hosted checks are never PASS. Do not buy credits, raise spending limits, or enable paid automation.

# PR Queue

Planned PR units: **161**.

The queue is intentionally large for traceability, but is **not** permission to open every PR simultaneously.
Publication capacity is the live limit in `planning/PR_QUEUE.json` (`max_active_prs`, currently **64** concurrently open development PRs including drafts; see `docs/PR_PUBLICATION_POLICY.md`). The former default of 4 is retired. Integration stays serialized under one owner. Section requirements are grouped into small same-area units; provider-specific children
receive independent PR units. Empty PRs are prohibited.
