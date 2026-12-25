# MJ-REQ-140 adapter confidence and MJ-REQ-150 scale alignment

Date: 2026-12-24 (UTC)
Source commit tested: `fa59c3c11eebf40cc57db41ebaa8d1b8f9490dfe`
Base main: `754ee233da0a2d488998aff7064b097348d48b6d`
Draft PR: #2061 (`MulattoTech/adapter-confidence`, draft, not ready, not armed)
Owner decision applied: adapter confidence is a fixed 0-100 score derived only
from fixture-tested adapter abilities; `0.96` in the MJ-REQ-150 example means
96 on that scale. Automatic final submission is not part of 1.0; external
submission remains OFF and nothing in this slice enables submission or clicks
Submit automatically.

## Requirement comparison on main

`plan.md` rows #141 (line 103) and #151 (line 109) were both `open - unclaimed`
(CODEX LUNA, Wave 3). No `plan.md` exists inside the repository; the campaign
copy was read-only.

### #141 / MJ-REQ-140 (stays PARTIAL)

- `adapter confidence >= configured threshold`: main had no evidence-backed
  producer. Production admission passed `min(fact/answer confidence)` and only
  injected-scalar tests exercised the threshold. This slice adds a deterministic
  producer and feeds the derived score into the existing native owned adapter
  admission gate. The synthetic `mock-ats` flow is not a provider adapter and
  keeps its existing scalar; the REAL/external path is absent/OFF.
- `field classification confidence acceptable`: two-stage current
  classification receipts and native reviewed packets gate admission; there is
  no separate numeric per-field confidence threshold. Remains open.
- `no unresolved required question`: existing preflight PASS/missing/answer
  review checks already enforce this.
- `documents validated`: existing `DOCUMENTS_VALIDATED` binding and current
  material checks already enforce this.
- `duplicate-submission check passes`: canonical route-identity duplicate gate
  is on main (#1957); restored-backup tracking evidence remains lost (see
  #151 below).
- `source policy permits`: existing source-policy gate on main (#126).
- `user rule permits`: MJ-REQ-149 rule gate on main but disabled by default;
  rules UI/audit receipts remain open.

### #151 / MJ-REQ-150 (stays open, evaluation-only)

- Pure fail-closed evaluator is on main (#1982) with no production consumer;
  external auto-submit is not part of 1.0 and is not wired.
- Open draft PR #2045 adds a read-only explanation API but reports
  `application_adapter_confidence` and `source_autosubmit_enabled` as unknown.
- Main's evaluator expected `application_adapter_confidence` on a 0-1 ratio
  with threshold 0.96. This slice aligns the existing evaluator to the owner
  decision: score range 0-100 and threshold 96. Ratio-shaped values such as
  0.96 are valid scores far below threshold and fail.
- No admission or submission path consumes the evaluator. Automatic final
  submit is not built and remains out of 1.0.

## Score derivation

`services/applications/adapter_confidence.py` implements a fixed rubric on the
existing 0-100 scale (weights sum to 100):

| Capability | Weight |
|---|---:|
| `route_normalization` | 10 |
| `form_metadata_extraction` | 20 |
| `human_review_for_uncertainty` | 20 |
| `mock_fixture_upload` | 30 |
| `document_upload` | 10 |
| `live_form_interaction` | 5 |
| `submission` | 5 |

- A capability record (`FixtureCapabilityRecord`) binds the provider, the exact
  loaded capability declaration, a SHA-256 revision over the loaded adapter
  class modules plus adapter-package helpers, and non-empty fixture test file
  references for every declared capability outcome.
- Only declared `True` capabilities with fixture evidence earn points. Current
  Greenhouse, Lever and Ashby adapters declare and fixture-test the four
  review-first capabilities, earning 80. Their `document_upload`,
  `live_form_interaction` and `submission` abilities are declared and tested
  `False`, earning 0, so the 96 auto-submit threshold refuses them.
- Unknown provider/record/ability, malformed declaration/evidence and stale
  revision/declaration/provider records score 0 (UNKNOWN/STALE). A fresh but
  partial capability record is capped at 79 (PARTIAL). Every one of these fails
  closed below the default admission threshold 80 and below 96.
- `derive_adapter_confidence` and `explain_adapter_confidence` return the score,
  status, verified/unsupported/untested/unearned capabilities, earned points,
  reasons and rubric data.

### Existing gate wiring

`services/applications/owned_ats_execution.py` now passes the derived score to
the existing `_authorize` / `authorize_submission` confidence gate at native
owned adapter final admission (instead of the caller-supplied material scalar).
At default `Policy.minimum_confidence = 80`, the verified review-first score 80
passes equality for the controlled user-reviewed fixture flow; at configured 96
or under the MJ-REQ-150 rule threshold 96 it refuses. Unknown, partial and stale
records score 0 or 79 and refuse even the default gate. Existing classification,
document, fact, source, policy and consent gates remain.

## Validation (source head `fa59c3c11eebf40cc57db41ebaa8d1b8f9490dfe`)

- `python -m pytest -q tests/unit/test_adapter_confidence_140.py tests/unit/test_auto_submit_rule_150.py` -> 24 passed, 110 subtests passed.
- `python -m pytest -q tests/unit/test_greenhouse_adapter_346.py tests/unit/test_greenhouse_application_adapter.py tests/unit/test_lever_adapter_347.py tests/unit/test_lever_application_adapter.py tests/unit/test_ashby_application_adapter.py tests/unit/test_fleet_t05_registry.py` -> 88 passed, 177 subtests passed.
- `python -m pytest -q tests/integration/test_owned_ats_execution.py::test_native_confidence_threshold_refuses_below_and_admits_equality` -> 2 passed.
- `python -m pytest -q tests/integration/test_owned_ats_execution.py::test_public_mock_run_uses_real_native_adapter_and_server_receipt` -> 2 passed.
- `python -m pytest -q tests/integration/test_mj_req_140_submission_admission.py` -> 3 passed, 3 subtests passed.
- `python -m py_compile` on changed Python files and `git diff --check` -> PASS.

NOT_RUN locally: full Python suite, browser suite, PostgreSQL/Redis integration,
hosted CI (runs on the PR), independent review. No claim of canonical PASS is
made; MJ-REQ-140 remains PARTIAL and MJ-REQ-150 remains open.

## #151 restored-backup duplicate gap (listed, not built)

The 2026-12-23 closure audit and #2045 known limits note that backup restore
does not carry audit tracking events. Restored applications lose
`EXTERNAL_APPLICATION_REPORTED` and applied-or-later pipeline status evidence;
restore rewrites nonterminal states to `REVIEW_REQUIRED` and clears
`submitted_at` while preserving `target` (only `EXTERNAL_REPORTED` stays
detectable). A restored PREPARED application that was previously reported
applied can pass the duplicate check again.

Required before anything consumes the MJ-REQ-150 rule:

1. Export and restore durable profile-scoped duplicate evidence (relevant
   `APPLICATION_PIPELINE_STATUS` / `EXTERNAL_APPLICATION_REPORTED` events, or
   persisted applied/external-report fields on the application) through
   `services/data_export.py`, `services/profile_restore.py` and
   `packages/persistence/profile_restore.py` (both restore paths), with
   validated linkage and bounded/sanitized values.
2. Validate identity, linkage, status vocabulary and bounds in restore
   planning; reject forged or out-of-scope evidence; version the backup schema.
3. Fail closed for older backups or ambiguous restored history that cannot prove
   no prior submission.
4. Consume restored evidence in both `submission_admission._duplicate_submission_exists`
   and the auto-submit facts duplicate check.
5. Add restore round-trip and fail-closed tests (prior external report,
   applied-or-later status, restored target, forged/out-of-scope evidence, old
   backup compatibility) plus privacy checks.

## Limits and remaining gaps

- #141 stays PARTIAL: only Greenhouse, Lever and Ashby have fixture-tested
  capability records; other providers fail closed with score 0 and native
  fixture execution only supports the three. Synthetic `mock-ats` is not a
  provider adapter. REAL/external submission is absent/OFF. Numeric per-field
  classification confidence, restored-backup duplicate evidence, rules UI/audit
  receipts, PostgreSQL/browser/hosted evidence and independent review remain
  open.
- #151 stays open: evaluator has no production consumer; source autosubmit
  setting is absent; #2045 is now merged on main and adds the read-only rule
  facts API plus restored tracking-evidence fixes/tests, but its facts builder
  still reports `application_adapter_confidence` as `None`, so consuming the
  derived score remains a gap.
- Open PR #2057 automation-mode files and PR #2045 source/API files were not
  touched; open draft PRs touching `mock_adapter.py` were avoided.

## Post-merge record refresh (2026-12-24)

Merged `origin/main` `8908707e2` (including #2012 and its strict Lever markup
tokenizer changes) into the PR branch. The main changes affecting recorded
adapter code were the `ashby.py` docstring and `lever_markup.py`, which Ashby
imports. Greenhouse and Lever records still matched their unchanged live
revisions (both VERIFIED, score 80).

Re-ran the cited Ashby fixture capability checks against the merged adapter
code before refreshing only its revision hash:

- `python -m pytest -q tests/unit/test_ashby_application_adapter.py` -> 17 passed, 100 subtests passed.
- `python -m pytest -q tests/integration/test_ashby_owned_dry_run_225.py` -> 13 passed.
- The Ashby capability declaration still matches the reviewed all-bool contract
  exactly, and the full matrix has `mock_fixture_upload` only; public document
  upload, live interaction and submission remain `False`.
- Updated Ashby `adapter_revision` to `43780e4c24fb2ecb2bcb90801187dac7cad2aeecf61314f2c47d50adb9a6f38f`; the score, capabilities and fixture-test references did not change.

Queued-ahead/open PR check: #2005 is merged and touches Teamtailor only; #2092
touches discovery source collectors for Workable/Recruitee, not application
adapter files; #2102 touches only `services/applications/adapters/recruitee.py`.
None touch Ashby, Greenhouse, Lever or the helper modules included in their
revision hashes; the same is true of the PRs currently in the merge queue.

## Revalidation after the #1964 merge with current main (2026-12-24)

Merged current `origin/main` at `df84bc3fe99907eccfbbfd64883f7414da85127e`
into #1964 as `8bcbd338a166ecdae770b255dcd5399e73f06810`. This main revision
contains the later shared form changes in `form_review.py`,
`form_html_context.py`, `adapters/generic_html.py`, and
`adapters/lever_markup.py`. Before refreshing the record, the unchanged
`test_review_first_adapters_have_a_fixed_verified_80_score` reproduced Ashby's
`STALE` result while Greenhouse and Lever remained verified.

After reviewing the evidence for the existing capability record, re-ran its
cited Ashby unit and owned-fixture integration tests together with focused
coverage for shared analysis and all four changed form paths:

```text
python -m pytest -q tests/unit/test_adapter_confidence_140.py tests/unit/test_ashby_application_adapter.py tests/integration/test_ashby_owned_dry_run_225.py tests/unit/test_application_form_analysis.py tests/unit/test_application_form_review.py tests/unit/test_application_form_review_providers.py tests/unit/test_generic_html_application_adapter.py tests/unit/test_lever_markup.py
```

Result: 122 passed, 353 subtests passed. This rechecked Ashby's exact declared
capabilities, route normalization, value-free form metadata, human-review
behavior, owned loopback fixture upload boundary, and the declared-false public
document upload, live interaction, and submission capabilities. Shared form
tests covered context extraction/scoping, sensitive-field escalation, generic
HTML projection, strict Lever parsing, malformed markup, and text boundaries.

Only Ashby's `adapter_revision` pin was refreshed, after those tests passed, to
`a365cf0f5fde5a9dae744a23c6ff0b414f0df9fbfa471bdbd67e6d4aad570cba`. The
rubric, capability declarations, test references, and the Greenhouse/Lever
records were not changed. The recorded public Ashby GET observation was not
repeated; this revalidation is fixture and shared-code evidence, not a fresh
live-provider observation.

## Sensitive-word split regression and Ashby revalidation (2026-12-24)

After merging current `origin/main` `e0fa35ae6e98a28a14bd04f0ca17dbdb8a0495f0`
as merge head `838a4d33f05b614702f5325e8ec722abb69b0153`, added a regression
matrix for the static Greenhouse, Lever, Recruitee, Ashby,
iCIMS, and generic HTML providers. The matrix checks intact and space-separated
`password`/`SSN` as well as comment- and `<br>`-split variants in nearby text,
section headings, and fieldset legends. It verifies each still returns
`REVIEW_REQUIRED` with the matching `CREDENTIAL_FIELD` or `SENSITIVE_FIELD`
reason and does not echo the context.

The shared classifier now checks the original normalized context and each
single-space-joined candidate against the unchanged taxonomy patterns. This
keeps the normal word-separated matches and detects terms split at one rendered
boundary. The test matrix passed 1 test with 144 subtests.

To bind the Ashby record to this shared behavior, its contract revision now
includes the form analysis, semantic fields, static context, form review,
provider dispatch, and generic HTML modules in addition to the adapter modules.
The record also cites the new cross-provider test for metadata extraction and
human-review evidence. After running the record's cited Ashby unit and owned
fixture integration tests plus the targeted shared form modules, the combined
command (including `test_adapter_confidence_140.py`) passed on that merged tree:
123 tests and 497 subtests. The resulting Ashby revision is
`5ebe1b790a9bc1789d98924c4b4cc4161716f4db4cad18892f31b0a90b751ac5`; the
rubric and confidence test were unchanged. No live Ashby GET was repeated.

## Boundary-tolerant classifier redesign and Ashby revalidation (2026-12-24)

After merging current `origin/main` `5bbeb452f38bb784cd0803987d16bee94a0b9771`,
replaced the single-space-removal matcher with compiled boundary-tolerant
classifier patterns. Each taxonomy context pattern is still matched unchanged
and a companion pattern allows any number of rendered-boundary spaces between
its consuming elements while keeping start/end word boundaries anchored to
normalized text. Sensitive taxonomy aliases use the same boundary-tolerant
matching for span mapping and context alias detection, with compact multi-word
alias matches gated so existing camel/identifier behavior is preserved. This
removes the quadratic per-space search and detects terms split at any depth by
tags, comments, or line breaks (for example `pas<br>sw<br>ord`,
`s<!-- x -->s<!-- x -->n`, `tra<br>vel`, and `res<br>ume`). Static context
heading binding retains main's first-heading signal in addition to
document-order headings so classification is never weaker than main.

Added a differential test comparing current provider classification against a
frozen copy of main's pre-redesign classifier across all six static providers
for every sensitive context term and sensitive taxonomy alias, including heading
order cases, plus multi-boundary matrices and a linear-cost regression for 100
distinct 499-character options. The option benchmark runs well below the
one-second bound (approximately 0.1 seconds locally).

The Ashby capability declaration, rubric and fixture-test references were
unchanged. Re-ran the cited Ashby unit and owned-fixture integration tests with
the shared form modules and confidence test on the final tree, then refreshed
only the Ashby contract revision over its fingerprinted shared dependencies:

```text
python -m pytest -q tests/unit/test_adapter_confidence_140.py tests/unit/test_ashby_application_adapter.py tests/integration/test_ashby_owned_dry_run_225.py tests/unit/test_application_form_analysis.py tests/unit/test_application_form_review.py tests/unit/test_application_form_review_providers.py tests/unit/test_generic_html_application_adapter.py tests/unit/test_lever_markup.py tests/unit/test_semantic_form_taxonomy.py
```

Result: 140 passed, 2836 subtests passed. Related targeted adapter/form modules
(`test_icims_application_adapter.py`, `test_icims_form_review.py`,
`test_generic_html_adapter_355_contract.py`, `test_lever_adapter_347.py`,
`test_lever_application_adapter.py`, `test_recruitee_application_adapter.py`,
`test_saved_page_field_review_123.py`, `test_application_form_input_security.py`)
resulted in 73 passed, 191 subtests passed. `py_compile` and `git diff --check`
passed.

Ashby's refreshed revision is
`93d0aa87591761b48e402d3cb1145f01639095f643876f64b1cbba68be6c94e0`;
Greenhouse (`129cfe7bd74a4b0d2f8716433e315a46f35b792c8e837eb8f682fdc658360c1c`)
and Lever (`7b71c95d16745731c295eb166a3e15c2bde0d94c2b71e85db4b956178b032b23`)
records are unchanged. No live Ashby GET or external submission was performed;
MJ-REQ-128 stays PARTIAL and #129 stays open.
