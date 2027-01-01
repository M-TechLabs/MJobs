# MJ-REF-051 (#462) applicability conflict and readback parity - 2026-12-28

Local-only continuation record. No secret scan, push, ready/PR action, issue
action, live provider call, browser, PostgreSQL/Redis, Docker/Compose or
hosted CI was executed while producing this evidence. External submission
remains OFF. `#462` / `MJ-REF-051` remain OPEN/PARTIAL and only `Refs #462`
is used, never `Closes`.

## Baseline, ownership and verified main

- Worktree: `H:\DEV\Orca\workspaces\MJobs\dsh-2000-issue-462`; isolated branch
  renamed to `MulattoTech/sweep-2000-462`; owner metadata task
  `task_11333bd1e53d` (Orca worktree `dsh-2000-issue-462`).
- Clean worktree base SHA from verified protected main at dispatch start:
  `69c77d8ec97c736602d3627be81e2d79c5c04e57`.
- Live protected `M-TechLabs/MJobs` `main` verified from the GitHub branch
  endpoint during this slice:
  `467b6131b74d1247d3c0bea6b0b9deae3541d88e` (protected, one merge ahead of
  `69c77d8ec`). The 13 paths added by that one merge
  (`#2364` issue 78 company-discovery ATS migration) are disjoint from this
  slice; no rewrite, rebase or base reset was performed.
- Open PR check for #462 at start: none; PR #2251 and PR #2352 are already
  MERGED into main. Held PRs #2299/#2269/#2019/#2205/#2249 and held web
  candidate `e8d0338494d6be8a46c8c66a48f98375e41e94fb` were not modified.

## Regression tests first (red before implementation)

New tests were added before source changes:

- `tests/unit/test_ats_applicability_conformance_462.py` (3 tests):
  explicit requested provider conflicting with verified application
  applicability fails closed to `UNKNOWN` /
  `TRUSTED_PROVIDER_APPLICABILITY_MISMATCH` with no signals or score;
  matching requested provider keeps generic-only scope; requested provider
  without trusted applicability stays local generic.
- `tests/integration/test_ats_applicability_readback_parity_462.py`
  (3 tests): requested provider conflict through the mounted API against a
  verified route while selecting a generic fallback; matching provider with
  no registered provider profile keeps the generic local score; persisted
  profile `scope_key` mismatch fails closed in both list readback and
  evaluation with unchanged upload bytes and rows.

Pre-fix result on base `69c77d8ec`:
`pytest tests/unit/test_ats_applicability_conformance_462.py
tests/integration/test_ats_applicability_readback_parity_462.py`
-> `6 failed` (unsupported `requested_provider` keyword; generic fallback
returned `AVAILABLE`/score for a conflicting ATS request; stored scope-key
drift evaluated `AVAILABLE` while list readback reported `INVALID_PROFILE`).

## Implementation fixes

- `services/documents/ats_resume_compatibility.py`: optional
  `requested_provider` is compared against trusted applicability; a conflict
  fails closed without signals or score. `AtsProfileIntegrityError` maps a
  rejected application-owned stored record to
  `PROFILE_EVIDENCE_MISMATCH_OR_INVALID`.
- `services/documents/ats_compatibility_registry.py`: evaluation constructs
  its registry authority with `verify_integrity=True`, so stored rows that
  fail the same readback integrity contract used by
  `list_ats_compatibility_profiles` also fail closed in evaluation. The
  generic-fallback mismatch limitation now names the selected ATS provider;
  the existing provider-profile mismatch wording is preserved. Direct
  `resolve_profile` readback behavior without integrity verification remains
  unchanged for existing persisted-record readback contracts.

## Per-criterion status on exact code commit `7308147ff64e1afb854552e2e350cccb279a17b3`

| Issue #462 acceptance criterion | Evidence in this slice | Status |
| --- | --- | --- |
| Version ATS compatibility profiles with source evidence, applicability and confidence. | Existing immutable versioned profiles, canonical evidence SHA-256 checks and readback integrity tests remain. Stored `scope_key` drift now fails closed consistently in readback and evaluation; tampered/evidence-mismatched rows cannot score. No verified vendor-specific profile evidence ships; vendor profiles remain post-1.0 by owner decision. | **PARTIAL** (owner decision / provider evidence gate). |
| Explain individual format/parse signals for a selected document and ATS; unknown providers/rules remain unknown. | Existing per-signal explanations, provenance, applicability evidence and unknown-provider/provider-rule fail-closed tests remain. Explicit requested-provider conflicts with verified employer/tenant applicability now fail closed even when the selected profile is a generic fallback; matching provider guidance still keeps provider claims unknown. | **PARTIAL** (trusted applicability backend covered; held web/UI wiring remains unmodified). |
| Do not present compatibility as an employer hiring score or mutate factual content; show evidence and limitations. | Unit/mounted tests assert local-parser-only score label, explicit limitations, unchanged upload bytes/SHA-256, unchanged rows and read-only routes; mounted frontend-caller contract and 19 focused Vitest UI tests plus typecheck/build pass. Browser/Playwright proof remains NOT_RUN. | Covered by targeted local tests; browser/hosted proof remains **NOT_RUN**. |

## Executed checks

Lock-matched Python 3.12.10 environment
`C:\Users\Dylan\AppData\Local\Temp\mjobs-462-lock-venv` (`pip check`: No broken
requirements found). Resource gate before web dependency install:
`FreeGiB=14.33` (at least 8) and `CommittedPct=76` (at most 90). Node modules
were installed only from the existing local npm cache; no lockfile was
changed.

- Exact tested code commit
  `7308147ff64e1afb854552e2e350cccb279a17b3`:
  `python -B -m pytest -q -p no:cacheprovider` on 14 focused #462 ATS files
  -> `71 passed, 33 subtests passed in 53.99s` (includes the 6 new regression
  tests and all prior 65 tests).
- `npm --prefix apps/web exec vitest run src/ats-resume-compatibility.test.tsx
  src/documents-screen.test.tsx` -> `19 passed` (11 + 8) on unchanged web
  sources.
- `npm --prefix apps/web run typecheck` -> PASS;
  `npm --prefix apps/web run build` -> PASS (existing large-chunk advisory).
- `python -B -m tools.verification.catalogue` -> PASS.
- `python -B -m tools.verification.progress validate` -> PASS.
- `python -B -m tools.verification.progress_dashboard --check` -> CURRENT.
- `python -B -m tools.verification.commit_provenance --commit 7308147ff` ->
  PASS: provenance complete for 4 source files.
- `python -B -m tools.ci.check_repository` -> PASS (0 errors).
- `git diff --check` -> clean.

`NOT_RUN`: browser/Playwright and screenshots, PostgreSQL/Redis, Redis/RQ
workers, Docker/Compose, full local suite, live providers/employers, hosted
`CI / required`, independent non-author exact-head review, pinned Docker
Gitleaks v8.30.1 one-use scan, publication/ready/queue/label/settings actions.
No local Gitleaks binary was run and no runner config/image/pool was touched.

## Per-criterion gaps and gates handed to Lead

Exact tested source head:
`7308147ff64e1afb854552e2e350cccb279a17b3` (this evidence note is docs-only
on top; final branch head reported in the PR/Lead handoff).

1. Owner decision on vendor-specific resume compatibility profiles/evidence
   remains post-1.0; no vendor evidence or provider-specific rule ships.
2. Held web/UI work (Documents panel sending `application_id`/displaying
   `provider_applicability` and the UI readback validation candidate) remains
   with canonical owner held PR #2299 / Lead; no web source was modified.
3. Fresh independent non-author review GO on the exact final head.
4. One-use pinned Docker Gitleaks v8.30.1 scan on a fresh temporary clone at
   the exact final head (or hosted secret-scan job) and hosted `CI / required`
   on the exact head.
5. Browser/Playwright, PostgreSQL/Redis, Docker fixture and heavy acceptance
   checks remain NOT_RUN; publication/push/ready/queue/merge are owned by the
   Lead.
