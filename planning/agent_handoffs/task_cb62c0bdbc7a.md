# Issue #129 safe identifier spelling through ordinary callers

Status: PARTIAL; Refs #129 (MJ-REQ-128). Baseline exact revisions
`cec0531540d09432606b2ccb6ac9ac2c67b105e8` / `9f0222e72b258269500a2c8427953687d90a3a9c`
on branch `MulattoTech/sweep-1250-129`. Tested code candidate
`baca74f1fbb9d556ff4a520cc0a740a952308a4b`; this documentation handoff follows
as a separate commit.

## Owned paths and baseline

- `services/applications/adapters/workday_forms.py`
- `tests/unit/test_workday_forms.py`
- `tests/integration/test_application_form_review_flow.py`
- `planning/agent_handoffs/task_cb62c0bdbc7a.json` and this handoff

The working tree was clean before the task; no staged or other worker changes
were present. Local pytest used the pinned `H:\DEV\MJobs\.venv\Scripts\python.exe`
(Python 3.12.10) with the existing cached `pypdf==7.2.0` wheel overlaid only
process-locally through `PYTHONPATH` (SHA-256
`5EDB9B033DD55CECEAD9303370E6854C1A3B979669BDE1C46024CDE0228405B1`). All 48
`requirements.txt` pins matched exactly with the overlay; no environment,
settings, cache or repository dependency file was modified.

## Defect and fix

Workday's strict metadata analyzer accepts an optional field `name` and its
static HTML parser reads `name`, but `_sensitivity` passed only `id` and
`label` to the shared analyzer. A Workday field with benign id/label and a
sensitive or credential spelling in `name` (for example
`passwordConfirmation`, `workAuthorization`, `candidateSSN`) was therefore
classified `STANDARD`, with `requires_human_review: False` on a `PASS`
metadata analysis, and no `SENSITIVE_FIELD`/`CREDENTIAL_FIELD` field reason in
the ordinary Workday review projection. This was reproduced through both
`analyze_workday_form` and `analyze_workday_form_html`/`analyze_application_form`.

Fix: `_sensitivity` now accepts and forwards optional `name` metadata, and the
static HTML parser supplies the parsed control `name` to the analyzer. Output
keys, stored projection shapes, `validate_workday_form`/`validate_workday_form_html`
comparisons, the GET response shape and Workday's strict schema are otherwise
unchanged. No Workday static context sources (headings, legends, nearby text)
were added; held #1964 scope was not modified.

## Criterion proof on exact code candidate baca74f1

- Safe identifier spelling through ordinary callers:
  - Unit: all 13 reported sensitive/credential identifier spellings
    (`work_authorization`, `workAuthorization`, `socialSecurityNumber`,
    `social_security_number`, `dateOfBirth`, `candidate_gender`, `candidateSSN`,
    `salaryExpectations`, `password_confirmation`, `passwordConfirmation`,
    `refresh_token`, `refreshToken`, `user_api_key`) through Workday optional
    `name` now return `REVIEW_REQUIRED` with `SENSITIVE_FIELD` reason,
    correct `SENSITIVE`/`CREDENTIAL` sensitivity and `requires_human_review:
    True`; benign `homepage`, `packageVersion`, `contact_email` remain `PASS` /
    `STANDARD` / no review. Static HTML coverage proves the same through the
    ordinary parser with values absent from output.
  - Ordinary API/worker GET readback: Workday route with identifier-only
    `name` fields (`workAuthorization`, `passwordConfirmation`, benign
    `homepage`) reads back `SENSITIVE_FIELD` / `CREDENTIAL_FIELD` / `None`,
    valid dynamic review, zero attempts and no private values in exact, latest,
    rehearsal or dynamic-fields responses. Greenhouse route with identifier-only
    `workAuthorization`/`passwordConfirmation` and benign `contact_email` reads
    back the same review flags value-free.
- Preserved contracts: focused existing Workday/form-review tests assert the
  exact/latest/rehearsal/dynamic-fields shapes still match; `payload["analysis"]`
  keeps its existing key set; no GET response shape or rehearsal code changed.
- Held scopes preserved: #131, #1964, #2019, #2205, #2299 and #391 were not
  modified or claimed. External submission remained OFF; no real provider or
  employer transaction was attempted.

## Executed checks

- `pytest -q -p no:cacheprovider tests/unit/test_workday_forms.py tests/integration/test_application_form_review_flow.py -k "workday_forms or identifier_spelling or workday_unlabeled or workday_public_route"`
  -> 23 passed, 20 deselected, 25 subtests passed (10.17s).
- Affected unit batch (20 files covering Workday forms/dynamic contracts,
  form analysis/review/worker/providers, rehearsal, receipt validation,
  semantic taxonomy, matching, dynamic state): 344 passed, 1 skipped,
  309 subtests passed (43.24s).
- Affected integration batch (9 files covering form review flow, Workday/lead
  dynamic review, rehearsal, form analysis, classification admission, Lever
  review): 79 passed, 9 skipped, 34 subtests passed (100.35s).
- `py_compile`, `python -m tools.verification.catalogue`,
  `python -m tools.verification.progress validate`,
  `python -m tools.verification.progress_dashboard --check` (CURRENT),
  `git diff --check`, and `python -m tools.verification.commit_provenance --commit baca74f1`
  all PASS.
- Memory gates before/after batches: physical available 21,236-23,894 MiB;
  committed 52-55% (thresholds >=8192 MiB and <=90% satisfied).

## Remaining and skipped proof

- Browser-rendered synthetic DOM metadata (the other remaining #129 criterion)
  was not rerun: `apps/web/dist/index.html` was absent and headless Chromium
  checks were NOT_RUN; that proof remains open for #129.
- Real ATS/provider routes and employer transactions remain NOT_RUN; no live
  provider was contacted and external submission remained OFF.
- Disposable PostgreSQL/Redis integration is NOT_RUN (this is a pure in-memory
  analyzer change without persistence or query changes; SQLite/API integration
  passed).
- Hosted CI, secret scan, independent exact-head review and remote publication
  are NOT_RUN. The task assignment provides no scan grant and publication
  timing/review/scan gates must be requested from the coordinator before any
  push or PR mutation.

## Publication request

Request coordinator publication timing, independent exact-head review and
secret-scan grant for candidate
`baca74f1fbb9d556ff4a520cc0a740a952308a4b`. PR must use `Refs #129` (not
`Closes`) with this per-criterion proof and explicit remaining/skipped proof,
keep #129 OPEN/PARTIAL, and preserve GET response shapes and all held scopes.
