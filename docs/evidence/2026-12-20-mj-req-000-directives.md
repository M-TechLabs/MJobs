# MJ-REQ-000 directive audit — 2026-12-20

## Decision

**PARTIAL; issue #1 stays open.** This audit is scoped to the current `main`
baseline `a498343fc3e06873d8659590a6db9ac0025d4aa2` and the issue history
available on 2026-12-20. It records gaps; it does not change either canonical
acceptance matrix or claim whole-requirement acceptance.

## Evidence reviewed

- Issue #1's requirement body, all three comments, its reopening, the claim,
  and the 2026-12-13 update about PR #1299.
- [Governance and safety area specification](../spec/areas/governance_safety.md#0-highest-priority-directives).
- [Protected-main scoped acceptance record](2026-12-05-protected-main-scoped-acceptance-96434b41.md).
- [PR #1299 evidence](2026-12-13-mj-req-141-mock-intervention-resume.json) and
  merged PR #1299 at `de735befcb71eb0e70028aa004c04964879ae86a`.
- The current canonical matrix entry, which remains `PARTIAL` and points to
  the initial mock-spine evidence.
- `tests/unit/test_mj_req_000_application_grounding.py`, run on the exact
  baseline listed above (results below).

## What is demonstrated

- A focused unit test accepts an exact claim grounded by a verified,
  user-approved synthetic profile fact, rejects an unsupported AWS Lambda
  certification claim, and rejects an unapproved supporting fact.
- Earlier exact-source records document scoped mock-path coverage for truthful
  answers, application policy gates, fixture form recognition and filling,
  document upload, multi-page flow, validation, confirmation, and recovery.
- PR #1299 extends the controlled MOCK path with a retained owned browser
  profile, manual fixture challenge completion, and a separate fresh dry-run
  resume. Its evidence explicitly limits this result to synthetic SQLite and
  owned loopback Chromium.

These are bounded results. They do not establish that every supported
application adapter implements the full contract, or that any real provider
workflow succeeds.

## Remaining criteria and evidence needed

1. **Supported-system capability coverage:** the prior acceptance record says
   the seven-dimension contract matrix across all supported application
   adapters, including ATS detection, is incomplete. Build and execute a
   per-adapter matrix for detection, field recognition/classification,
   approved answer handling, resume and cover-letter uploads, multi-page
   navigation/validation, submission where explicitly enabled, confirmation,
   persistent sessions, and recovery. Keep unsupported dimensions explicit;
   a generic fixture does not prove each adapter.
2. **Provider behavior:** real ATS/provider compatibility, authentication and
   browser-session recovery remain unverified. No live provider or employer
   flow was run for this audit. Any such validation must preserve access
   controls and user consent; real external submissions remain OFF absent
   explicit authorization and the product's user-facing gates.
3. **Truth and safety breadth:** the grounding unit test proves its named
   assertions only. It does not establish that all resume, cover-letter and
   application-answer paths preserve every fact category in the directive,
   nor that every source-specific policy, quality/confidence gate, duplicate
   check, limit, sensitive-question gate, or barrier path works across
   supported adapters. The existing scoped evidence covers selected cases;
   a complete cross-adapter contract and executed negative cases are still
   needed before whole-requirement PASS.
4. **Challenge recovery breadth:** #1299 closes the stated controlled mock
   challenge slice. Challenge execution and manual resume against real ATS
   providers remain NOT_RUN; mock completion cannot certify provider behavior.

No finding in this audit warrants changing `PARTIAL` to `PASS`. This evidence
note does not edit the canonical acceptance records. The next implementation
work should be claimed as a bounded adapter/criterion slice with disjoint
product ownership, then recorded against the exact tested revision.

## Local verification

- Baseline: `a498343fc3e06873d8659590a6db9ac0025d4aa2`.
- Command: `python -B -m pytest -q -p no:cacheprovider tests/unit/test_mj_req_000_application_grounding.py`
- Result: **2 passed** in 0.36 seconds; no skips.
- Hosted CI, real ATS/provider runs, and real external submissions: **NOT_RUN**.
- No product code or canonical acceptance status changed in this audit.
