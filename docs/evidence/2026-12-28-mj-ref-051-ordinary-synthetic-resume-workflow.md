# MJ-REF-051 (#462) ordinary synthetic resume workflow readback - 2026-12-28

Local-only continuation record. No push, PR ready mark, secret scan, browser,
PostgreSQL/Redis, Docker/Compose, hosted CI, queue action, explicit workflow run
or live provider/employer call was executed. `#462` / `MJ-REF-051` remain
OPEN/PARTIAL and only `Refs #462` is used, never `Closes`.

## Baseline, ownership and holds

- Worktree: `H:\DEV\Orca\workspaces\MJobs\dsh-0215-2352`; local branch
  `MulattoTech/dsh-0215-2352`; resumed owner of draft PR #2352 after stopped
  dispatch `ctx_17365fbee4c2`.
- Preflight on restart: protected/remote `main`
  `c90cb6d0a014fa2e704ddd369671bdc349fe8265` present; local HEAD began
  `aa80e070d668c9e6801af7e565a651bceaab2a1a` (merge of draft head
  `79ad4ca113c37481e957587970aabde411e94eb5` into protected main); existing
  remote draft head `79ad4ca113c37481e957587970aabde411e94eb5`
  (`refs/pull/2352/head`). Both are preserved as ancestors; local HEAD was not
  rewritten.
- Dirty file preserved from the stopped dispatch:
  `tests/integration/test_ats_ordinary_synthetic_resume_workflow_462.py`
  (untracked). Its synthetic fixture assumptions were completed rather than
  replaced; it is committed at tested source head
  `cf171b0fa3a9baff97afddffc20d31df8c7c4d6b` (parent
  `aa80e070d668c9e6801af7e565a651bceaab2a1a`; tree
  `3c326492281f6285825c204bd4447cb2bb21e217`; one test path).
- Preserved and untouched: remote draft branch at `79ad4ca1`, held #2299 head
  `05117977e308b805777bc0f51481da30f3c80196`, issue #391, held web candidate
  `e8d0338494d6be8a46c8c66a48f98375e41e94fb`, all named holds, shared kit and
  shared route wiring. No `apps/web`, planning, matrix, shared kit, held-file,
  API route signature or source implementation files were changed.

## First unmet locally testable criterion and intended paths

- Criterion acted on: #462 acceptance items "Explain individual format/parse
  signals for a selected document and ATS; unknown providers/rules remain
  unknown" and "Do not present compatibility as an employer hiring score or
  mutate factual content; show evidence and limitations", exercised through the
  ordinary mounted caller end to end rather than direct database seeding alone.
  The draft had no test that uploaded a synthetic base resume through the
  mounted upload route, admitted and prepared an application through the
  ordinary `POST /applications` worker path, and then read back compatibility
  profiles and evaluation against the verified persisted employer/tenant route.
- Intended source paths (checked, unchanged): `apps/api/ats_resume_compatibility.py`,
  `services/documents/ats_applicability.py`,
  `services/documents/ats_compatibility_registry.py`,
  `services/documents/ats_resume_compatibility.py`.
- Test path: `tests/integration/test_ats_ordinary_synthetic_resume_workflow_462.py`.
- Reproduction: the preserved untracked test failed 2/2 on setup against the
  current committed contract: `POST /applications` returned `422` because the
  synthetic job id was shorter than the required 64-character `ApplicationInput`
  job selector, and the prepared non-mock workday preview was asserted as
  `target == "FIXTURE"` though preparation records `target == "REAL"` with
  `submitted_at` null and external submission disabled. The fixture was aligned
  to deterministic 64-character `identity(...)` synthetic IDs and the actual
  non-mock prepared preview semantics; no source change was required and no
  regression was suppressed.
- Coverage added by the completed test:
  - mounted synthetic TXT upload, ordinary application admission, worker
    preparation with provider adapter forbidden, `PREPARED` readback, no
    submission timestamp;
  - profile readback for generic and provider profiles with version, evidence
    provenance, applicability, integrity, confidence-bearing rules and
    limitations;
  - verification-bound evaluation with verified route applicability, provider
    rules remaining `UNKNOWN_PROVIDER_RULE` with no provider or hiring score,
    explicit profile selection, base-resume selection by `resume_id`, raw
    provider selector remaining `UNKNOWN_PROVIDER_APPLICABILITY`, verified
    provider/profile mismatch failing closed without signals or score;
  - revocation of persisted tenant evidence, restoration, stale expiry,
    unsupported/unknown provider, read-only GET verbs, unchanged workspace /
    profile / application / route / tenant rows and unchanged upload bytes and
    SHA-256, with no raw tenant or canonical evidence content echoed.

## Per-criterion #462 evidence

| Issue #462 acceptance criterion | Evidence in this slice | Status |
| --- | --- | --- |
| Version ATS compatibility profiles with source evidence, applicability and confidence. | Existing immutable profiles, evidence digests, version ordering, integrity readback and registration tests remain; mounted ordinary workflow reads back generic/provider profile versions, rule confidence and evidence source/SHA-256. No verified provider-specific rule evidence ships; vendor profiles remain post-1.0 by owner decision. | **PARTIAL** (local synthetic/backend readback only). |
| Explain individual format/parse signals for a selected document and ATS; unknown providers/rules remain unknown. | Ordinary workflow asserts signal ids, scopes, explanations, provenance, confidence, applicability evidence and `UNKNOWN` provider rules/mismatches/unknown-provider outcomes with no provider score. | **PARTIAL** (provider rules/vendor evidence and MJ-REQ-112 evidence remain absent). |
| Do not present compatibility as an employer hiring score or mutate factual content; show evidence and limitations. | Ordinary workflow asserts the local-parser score label and explanation, explicit not-an-employer-score limitation, no forbidden score fields, unchanged upload bytes/hash and unchanged persisted rows across read-only GETs; browser/frontend runtime proof remains `NOT_RUN`. | Covered by targeted local synthetic tests; browser/UI/hosted proof remains `NOT_RUN`. |

Overall `#462` remains OPEN/PARTIAL; no canonical matrix or acceptance record
was promoted and no `Closes` reference is used.

## Executed checks

Lock-matched workspace environment prepared with
`H:/DEV/MJobs-campaign/handoffs/prepare-worker-python.ps1 -Worktree <worktree>
-ExpectedHead aa80e070d668c9e6801af7e565a651bceaab2a1a` (isolated Python
3.12.10, lock inputs resolved, `pip check` -> `No broken requirements found`).
Resource gates before/around runs: `FreeGiB=32.15` (at least 8) and
`CommittedPct=46` (at most 90).

- Exact tested source head
  `cf171b0fa3a9baff97afddffc20d31df8c7c4d6b`:
  `python -I -X utf8 -m pytest -q -p no:cacheprovider` on the 12 focused ATS
  files (`tests/unit/test_ats_resume_compatibility_462.py`,
  `tests/unit/test_ats_trusted_applicability_462.py`,
  `tests/integration/test_ats_resume_compatibility_462_api.py`,
  `tests/integration/test_ats_compatibility_app_mount.py`,
  `tests/integration/test_ats_provider_scope_app_mount_462.py`,
  `tests/integration/test_ats_invalid_evidence_api_462.py`,
  `tests/integration/test_ats_provider_evidence_source_readback_462.py`,
  `tests/integration/test_ats_ordinary_readback_validation_462.py`,
  `tests/integration/test_ats_trusted_employer_tenant_applicability_462.py`,
  `tests/integration/test_ats_frontend_applicability_contract_462.py`,
  `tests/integration/test_ats_applicability_evidence_revocation_462.py`,
  `tests/integration/test_ats_ordinary_synthetic_resume_workflow_462.py`)
  -> `65 passed, 33 subtests passed in 30.79s`; new file alone earlier
  -> `2 passed in 4.18s`.
- `python -B -m tools.verification.catalogue` -> `PASS`.
- `python -B -m tools.verification.progress validate` -> `PASS`.
- `python -B -m tools.verification.progress_dashboard --check` -> `CURRENT`.
- `python -B -m tools.verification.commit_provenance --commit
  cf171b0fa3a9baff97afddffc20d31df8c7c4d6b` -> `PASS: provenance complete
  for 1 source files`.
- `git diff --check` -> clean.

`NOT_RUN`: browser/Playwright and screenshots, web Vitest/typecheck/lint/build,
PostgreSQL/Redis, Redis/RQ workers, Docker/Compose, full unit suite, live
providers/employers, hosted `CI / required`, independent non-author exact-head
review, one-use pinned Docker Gitleaks v8.30.1 secret scan on a fresh temporary
clone, fresh runner conditions, publication/push/ready/queue/workflow actions.
This evidence note is docs-only over tested source head `cf171b0fa`.

## Remaining gates handed to Lead

Exact tested source head `cf171b0fa3a9baff97afddffc20d31df8c7c4d6b` (evidence
commit is docs-only on top; final branch head reported to Lead):

1. Fresh independent non-author review GO on the exact final head (comment-only;
   cannot be produced by this author).
2. One-use pinned Docker Gitleaks v8.30.1
   (`ghcr.io/gitleaks/gitleaks@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f`)
   scan on a fresh temporary clone at the exact final head by an authorized
   owner/runner; no scan was run here.
3. Fresh publication approval/capacity and runner conditions for pushing the
   branch and updating draft PR #2352; no push, ready mark, queueing or explicit
   workflow run was performed here.
4. Owner decision on vendor-specific compatibility evidence/rules (post-1.0
   hold), web/UI runtime wiring (held #2299 compatibility component, shared kit
   and shared route wiring), and browser/PostgreSQL/Redis/Docker/hosted heavy
   checks.
