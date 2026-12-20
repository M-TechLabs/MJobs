> **Current workflow policy:** The required merge status is the hosted CI / required check (ruleset switched 2026-12-18; the organization-owned repository has an active ALLGREEN merge queue; MJobs / local change validation is retired as a gate; see `docs/PR_PUBLICATION_POLICY.md`). Paid hosted AI review is unavailable; DeepSeek Flash High is the accepted independent reviewer. Older hosted-review/CI gates and expired deadlines below are historical where they conflict with this policy. Missing or failed hosted checks are never PASS. Do not buy credits, raise spending limits, or enable paid automation.

# Codex interrupted-session recovery prompt

Read `AGENTS.md`, implementation state, PR queue, current Git status, open GitHub PRs/issues, and recent
commits for active requirement IDs. Determine what is committed, uncommitted, pushed, tested, and untested.
Never discard unrelated/uncommitted work for cleanliness. Re-run the narrowest validation proving the last
checkpoint. If recorded state conflicts with executable evidence, evidence wins and state must be corrected.
Resume the active PR from the smallest safe point, then update state/evidence before changing PRs.
