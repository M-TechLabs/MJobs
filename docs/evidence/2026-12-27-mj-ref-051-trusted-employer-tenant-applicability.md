# MJ-REF-051 (#462) trusted employer/tenant applicability local caller - 2026-12-27

Local-only slice record. No scan, push, PR, ready action, issue action, live
provider work, browser, Docker, PostgreSQL/Redis or hosted CI was executed.
`#462` and `MJ-REF-051` remain OPEN/PARTIAL; canonical matrices, acceptance
records, planning files, shared web files and the existing readback-refusal
slice evidence remains unchanged. `Closes` is not used; only `Refs #462`.

## Baseline, ownership and protected-main reconciliation

- Worktree: `H:\DEV\Orca\workspaces\MJobs\paced-1117-462-preflight`
- Isolated branch: `MulattoTech/paced-1117-462-preflight`
- Prior tested slice preserved: `07587499ed2e2906d03459ae9dd997ac48693ab7`
  and docs handoff `052ada7899a434221c5623389e11501ad901e1eb`; its mounted
  profile readback refusal and tests were not rewritten.
- Live protected `origin/main` readback: `a1c66ff5db7bbe88622dc9fea73140ca28c009c1`
  (`git ls-remote origin refs/heads/main`). The exact object was already present;
  no fetch was repeated and the known broken Orca checkpoint ref was left
  untouched (git operations still emit its warning and `geometric-repack`
  maintenance failure).
- Reconciliation merge commit: `98d9064d2a0906eda269b7580e53598f1070d94c`
  (parents `052ada7899a434221c5623389e11501ad901e1eb` and
  `a1c66ff5db7bbe88622dc9fea73140ca28c009c1`; tree
  `95323da4f17515251e2ac144a957498d8f5c1094`). Its only incoming commit
  touches `tests/integration/test_ai_task_settings_api.py`, disjoint from this
  #462 slice.
- Owned code/test commit tested here:
  `194be6ecd9d43fc7fe4d3800dbd752cad23dc832` (parent `98d9064d2a0906eda269b7580e53598f1070d94c`;
  tree `670e0bce0e1a9b02829d3ddbdef01b2492a2d921`; six files).
- Held web candidate `e8d0338494d6be8a46c8c66a48f98375e41e94fb` remains
  untouched; no web, planning, matrix or held-branch changes are included.

## Genuine local caller gap fixed

Trusted employer/tenant inputs do exist locally, but the compatibility caller did
not consume them:

- Persisted `applications` rows bind one owner profile, job, company and selected
  route; `routes` rows bind job/company/provider/tenant; `company_ats_tenants`
  rows hold exact provider/tenant/evidence/confidence; `company_domains` holds
  verified employer domains. The existing
  `services.dedupe.routes.qualify_route_authority(connection, routes)` resolver
  already computes `VERIFIED_ATS` only for exact canonical job/company matches,
  an exact unique persisted company/provider/tenant row with confidence
  `0.75..1.0` and non-empty evidence, plus the existing Greenhouse/Lever URL
  tenant qualification.
- Before this slice, `evaluate_document_compatibility` accepted only an
  untrusted `ats_provider` query value or an explicit profile, and the pure
  evaluator hardcoded `provider_verified = False`. A caller had no server-side
  way to present trusted employer/tenant applicability; raw `detected_ats` and
  `parser_observation` hints remain untrusted and ignored.
- This slice adds an optional profile-owned `application_id` selector on the
  existing read-only evaluation caller. The new
  `services/documents/ats_applicability.py` resolves the selected application's
  exact persisted route through `qualify_route_authority` and returns a
  sanitized `VERIFIED` record only for `VERIFIED_ATS` plus a supported
  compatibility provider from the existing provider catalog. Tenant text is
  never echoed; a SHA-256 tenant binding and route id form the applicability
  evidence. The resolver is passed as an application-owned authority object,
  never as request data or a raw caller dictionary.
- With verified applicability, the evaluator now reports the verified provider
  and marks provider-scoped rules `applicability: UNKNOWN_PROVIDER_RULE`,
  `reason: NO_VERIFIED_PROVIDER_RULE`, while their status remains `UNKNOWN` and
  no provider score or provider-specific observation is emitted. A generic
  profile never gains a provider claim. A provider/profile mismatch returns
  `UNKNOWN` / `TRUSTED_PROVIDER_APPLICABILITY_MISMATCH` with no signals or
  score. Weak, missing, ambiguous, unsupported-provider, missing-route,
  foreign-profile, invalid and malformed-authority cases fail closed without
  mutation; no raw tenant, document content, hiring score or audit/workspace/
  upload/profile changes are exposed.
- The mounted response adds `provider_applicability` only when
  `application_id` is supplied, showing status, basis, application/route ids,
  provider and tenant hash; existing requests without `application_id` keep
  their prior shape and fail-closed unverified behavior.

## Per-criterion status

| Issue #462 acceptance criterion | Evidence in this slice | Status |
| --- | --- | --- |
| Version ATS compatibility profiles with source evidence, applicability and confidence. | Existing durable immutable profiles/evidence and readback-integrity refusal remain (`052ada78`, `07587499`). New server-side trusted applicability resolution binds an application's verified persisted employer/tenant ATS route to an evaluated profile, while readback remains globally `PROVIDER_SCOPED_UNVERIFIED` or `GENERIC_LOCAL_ONLY`. Malformed/foreign/ambiguous/unsupported inputs stay unknown; no raw tenant echo. | **PARTIAL**: no verified provider-specific rule evidence ships, vendor profiles remain post-1.0, and applicability is only available for an explicit profile-owned application with verified persisted route/tenant evidence. |
| Explain individual format/parse signals for a selected document and ATS; unknown providers/rules remain unknown. | Existing signal explanations and provenance pass; new unit/integration tests distinguish `UNKNOWN_PROVIDER_RULE` from `UNKNOWN_PROVIDER_APPLICABILITY`, preserve `UNKNOWN` status for provider rules and mismatch, and withhold provider scores. Trusted applicability evidence is attached to provider-scoped signals only. | **PARTIAL** (local improvement): provider-specific rule evaluators/vendor evidence are absent; MJ-REQ-112 remains partial; web caller does not yet send `application_id`. |
| Do not present compatibility as an employer hiring score or mutate factual content; show evidence and limitations. | Mounted synthetic SQLite tests assert the local parser-only score label, no hiring/provider score, explicit limitations for verified/unverified/mismatch applicability, unchanged workspace/application/route/tenant rows, unchanged upload bytes and SHA-256, and read-only routes. Browser/frontend verification remains `NOT_RUN`. | Covered by targeted local synthetic tests; independent/browser/hosted verification remains `NOT_RUN`. |

## Explicitly scoped uncovered/missing contract

- No verified provider-specific compatibility rules, evaluator behavior or
  vendor evidence exist; provider-scoped rules remain `UNKNOWN` and no
  vendor-specific score or claim is produced. By owner decision vendor-specific
  profiles remain after 1.0.
- Trusted applicability currently requires an explicit profile-owned
  `application_id` whose selected persisted route qualifies as `VERIFIED_ATS`.
  Uploaded base resumes and jobs without an application or without verified
  persisted route/tenant evidence remain `UNKNOWN` for provider applicability;
  there is no automatic ATS detection or employer binding, and no new
  `route_id`-only or job-only selector.
- The web/API caller in this slice is backend-only. The held web candidate
  `e8d03384` was preserved untouched and the Documents panel still does not
  send or display `application_id`/`provider_applicability`; browser/UI
  enforcement and screenshots are `NOT_RUN`.
- Only exact provider names in the existing compatibility catalog are accepted.
  A verified route using another provider label (for example `oracle` versus
  `oracle_taleo`) fails closed as `UNSUPPORTED_PROVIDER_ROUTE` rather than
  guessing a mapping. No real ATS provider was called or modeled.
- Persisted `company_ats_tenants`, routes, domains and applications are trusted
  only through the existing `qualify_route_authority` contract; no new stronger
  evidence source or per-tenant profile versioning is introduced.

## Executed checks on exact code commit `194be6ecd9d43fc7fe4d3800dbd752cad23dc832`

Lock-matched temporary environment
`C:\Users\Dylan\AppData\Local\Temp\mjobs-462-lock-venv` with Python `3.12.10`;
independent pin check over `requirements.txt`, `.github/test-requirements.txt`
and `.github/docs-requirements.txt`: `pins=61 ok=61 missing=0 mismatch=0`;
`python -m pip check` -> `No broken requirements found`. Resource gate before the
combined test run (`Win32_OperatingSystem` / `Win32_PerfFormattedData_PerfOS_Memory`):
`FreeGiB=8.33` (at least 8) and `CommittedPct=87` (at most 90).

Run sequentially from the worktree on the exact committed head, with `-B -p
no:cacheprovider`:

- `python -B -m pytest -q -p no:cacheprovider tests/unit/test_ats_resume_compatibility_462.py tests/unit/test_ats_trusted_applicability_462.py tests/integration/test_ats_resume_compatibility_462_api.py tests/integration/test_ats_compatibility_app_mount.py tests/integration/test_ats_provider_scope_app_mount_462.py tests/integration/test_ats_invalid_evidence_api_462.py tests/integration/test_ats_provider_evidence_source_readback_462.py tests/integration/test_ats_ordinary_readback_validation_462.py tests/integration/test_ats_trusted_employer_tenant_applicability_462.py`
  -> `57 passed, 30 subtests passed in 31.90s` (new slice alone 14 passed,
  14 subtests; existing seven files 43 passed, 16 subtests).
- `python -B -m tools.verification.catalogue` -> `PASS`.
- `python -B -m tools.verification.progress validate` -> `PASS`.
- `python -B -m tools.verification.progress_dashboard --check` -> `CURRENT`.
- `python -B -m tools.verification.commit_provenance --commit 194be6ecd9d43fc7fe4d3800dbd752cad23dc832`
  -> `PASS: provenance complete for 6 source files`.
- `git diff --check` -> clean.

`NOT_RUN`: browser/Playwright, web/frontend build or Vitest, PostgreSQL/Redis,
Docker Compose, full unit suite, secret scan/gitleaks (dispatch grants no scan),
hosted CI, independent non-author review and remote publication/push/PR. This
evidence note is a docs-only commit over the tested code commit; no acceptance
matrix status is promoted and `#462` stays open with `Refs` only.

## Checklist

- [x] Preserve prior readback-refusal slice and held web candidate `e8d03384`.
- [x] Reconcile current protected main `a1c66ff5` before editing files.
- [x] Identify existing trusted employer/tenant inputs and existing authority contract.
- [x] Fix the local evaluation caller gap through a profile-owned `application_id` selector.
- [x] Fail closed for weak/missing/ambiguous/unsupported/mismatched/foreign/malformed inputs.
- [x] Keep provider-scoped rules unknown, emit no provider/hiring score, and mutate no document/profile/application/route/tenant rows.
- [x] Run focused synthetic SQLite/mounted unit and integration tests on exact committed head.
- [x] Run catalogue/progress/dashboard/provenance/diff checks and record resource gate.
- [ ] Verified provider-specific rule evidence and evaluator (not present; post-1.0 owner decision).
- [ ] Web/UI selection and display of trusted applicability (held web candidate preserved; NOT_RUN).
- [ ] PostgreSQL/Redis, Docker, browser, hosted CI, independent review and publication (NOT_RUN; no push/PR).
