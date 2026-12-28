# MJ-REQ-140 (#141) fail-closed confidence gate policy

Date: 2026-12-28 UTC
Source commit: `138c7800f7c1cfec8a14ffb071e14ed672a5d9a9`
Base protected main: `c90cb6d0a014fa2e704ddd369671bdc349fe8265`
Branch/worktree: `MulattoTech/dsh-0425-141-finish`
`H:/DEV/Orca/workspaces/MJobs/dsh-0425-141-finish`

Local-only synthetic evidence. Issue #141 remains open; the commit uses
`Refs #141`, not a closing keyword. Real external submission remains OFF and no
real submission path, automatic final submit, workflow, push, PR, scan, or
settings/production change was made.

## Scope

New `services/applications/confidence_gate_policy.py` owns the fail-closed
MJ-REQ-140 evidence policy over existing decision points:

- `preflight_questions_resolved`: requires PASS with no failure reason, exactly
  empty missing rows, and exact-shaped answer-review gates with no reason and
  `review_required is False`.
- `preflight_sensitive_review_required`: conservatively reports sensitive
  review required (including contradictory sensitive reasons).
- `document_validation_acceptable`: requires the recognized document validator,
  exact persisted payload keys, current profile version, and exact id/fact/hash/
  claim-validation binding to current document rows.

Consumers updated without changing thresholds, reason-precedence safety gates,
or enabling submission:

- `services/applications/submission_admission.py`: `_validated_materials` uses
  the policy for validated documents and unresolved required questions.
- `services/applications/form_classification_receipts.py`: mock receipt and
  native review question-resolution checks use the policy.
- `services/applications/preflight.py`: contradictory PASS evidence
  (unresolved reason, malformed/dropped missing/mapping/answer-review rows) is
  persisted as `UNKNOWN`, never PASS.
- `services/applications/auto_submit_facts.py`: inconsistent PASS preflight
  facts are not certified as resolved and sensitive-review projection is
  conservative.

`tests/integration/test_company_submission_window_152.py` now seeds the
recognized document validator instead of the placeholder `fixture`.
`tests/unit/test_confidence_gate_policy_141.py` adds the synthetic offline
regressions.

## Red / green evidence

Regressions were added first and observed failing on base behavior:

- On unmodified main, missing/unrecognized DOCUMENTS_VALIDATED validators,
  extra unbound evidence keys, PASS preflight with an unresolved reason,
  unresolved answer-review reason/extra keys, and auto-submit fact
  certification were accepted at admission/fact evaluation.
- `persist_preflight` stored malformed PASS evidence as PASS before the fix.
- After implementation, `pytest -q tests/unit/test_confidence_gate_policy_141.py`
  passed 10 tests and 28 subtests on source commit `138c7800f`.

Environment was prepared with
`prepare-worker-python.ps1 -Worktree H:\DEV\Orca\workspaces\MJobs\dsh-0425-141-finish -ExpectedHead c90cb6d0a014fa2e704ddd369671bdc349fe8265`
(isolated Python 3.12.10; lock inputs matched, `pip check` clean).

## Exact final affected validation

Command (lock-matched `.venv`):

```text
python -m pytest -q tests/unit/test_confidence_gate_policy_141.py tests/unit/test_field_classification_confidence_141.py tests/unit/test_adapter_confidence_140.py tests/unit/test_auto_submit_rule_150.py tests/unit/test_application_preflight_dynamic_metadata.py tests/unit/test_application_form_classification_receipts.py tests/unit/test_safety_policy.py tests/unit/test_submission_without_owner_directive_000.py tests/integration/test_adapter_evidence_receipts_141.py tests/integration/test_auto_submit_rule_admission_150.py tests/integration/test_auto_submit_rule_api_150.py tests/integration/test_auto_submit_rule_restore_150.py tests/integration/test_mj_req_140_submission_admission.py tests/integration/test_form_classification_admission_141.py tests/integration/test_native_confidence_gates_140.py tests/integration/test_confidence_gate_independent_141.py tests/integration/test_company_submission_window_152.py tests/integration/test_configured_submission_limits.py tests/integration/test_live_submission_intent_admission.py tests/integration/test_submission_route_preflight.py tests/integration/test_document_validation.py tests/integration/test_restored_tracking_evidence_150.py tests/integration/test_distinct_application_channels_148.py tests/integration/test_application_rules_admission_149.py tests/integration/test_source_policy_gate_consumers_126.py tests/integration/test_original_p0_test_matrix.py tests/integration/test_prohibited_operation_boundaries.py tests/integration/test_structured_operation_failures.py tests/integration/test_application_preflight.py
```

Result: **336 passed, 86 skipped, 347 subtests passed** in 514.82 s.
Skipped checks are existing environment/PostgreSQL/Redis/platform-specific skips
and are NOT counted as passed. Full suites, separate browser suite, secret
scan, push/publication, hosted CI, independent review, and owner admission are
NOT_RUN.

Lightweight repository checks: `python -m tools.verification.catalogue` PASS,
`python -m tools.verification.progress validate` PASS,
`python -m tools.verification.progress_dashboard --check` CURRENT,
`git diff --check` PASS,
`python -m tools.verification.commit_provenance --commit 138c7800f` PASS
(7 source files).

## Per-criterion evidence (MJ-REQ-140)

| Criterion | Local evidence on exact source | Limit |
|---|---|---|
| adapter confidence >= configured threshold | Existing derived-score/threshold tests passed: `test_adapter_confidence_140.py`, `test_mj_req_140_submission_admission.py`, `test_native_confidence_gates_140.py`, `test_auto_submit_rule_*.py`. | Broader provider and PostgreSQL scopes remain open; extraction gate unchanged. |
| field classification confidence acceptable | Existing per-field gate tests passed: `test_field_classification_confidence_141.py`, `test_form_classification_admission_141.py`, `test_adapter_evidence_receipts_141.py`. | Producers/threshold behavior unchanged; real external path absent/OFF. |
| no unresolved required question | New policy + regressions prove inconsistent/unresolved preflight evidence refuses admission, classification receipt, native review, preflight persistence and auto-submit facts; no SUBMITTING/APPLICATION_SUBMITTED effect. | Synthetic SQLite/offline only; issue stays open. |
| documents validated | New exact validator/key/binding policy + regressions refuse missing, unrecognized, extra-key and unbound document evidence; existing binding-tamper regression passed. | Synthetic document rows only; full provider/document generation scope not rerun. |
| duplicate-submission check passes | Existing duplicate/restore slices passed: `test_distinct_application_channels_148.py`, `test_auto_submit_rule_restore_150.py`, `test_confidence_gate_independent_141.py`. | Restored-backup broader evidence remains separate (#151-related scope). |
| source policy permits | Existing `test_source_policy_gate_consumers_126.py` and auto-submit source-policy tests passed. | Real provider scope remains OFF/NOT_RUN. |
| user rule permits | Existing `test_application_rules_admission_149.py`, `test_auto_submit_rule_150.py` and admission tests passed. | Rules UI/real submission remain out of this slice. |

## Remaining gates

Independent review, secret scan, publication/push, hosted CI, and owner
admission are NOT_RUN and require separate exact authority. Issue #141 stays
open/PARTIAL.
