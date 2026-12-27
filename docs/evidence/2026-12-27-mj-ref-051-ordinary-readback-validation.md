# MJ-REF-051 (#462) ordinary compatibility readback validation - 2026-12-27

Local-only slice record. No scan, push, PR, ready action, issue action, live
provider work, browser, Docker, PostgreSQL/Redis or hosted CI was executed.
`#462` and `MJ-REF-051` remain OPEN/PARTIAL; canonical matrices, acceptance
records, planning files and shared web files were not edited.

## Baseline and local claim comparison

- Worktree: `H:\DEV\Orca\workspaces\MJobs\paced-1117-462-preflight`
- Isolated branch: `MulattoTech/paced-1117-462-preflight`
- Worktree base revision: `f83fc9499194d861f11e5ee47c300b6394c407dd`
- Protected `origin/main` compared: `42c76c42ff0469a53e832cb8c94f4ea4f98941fd`
- The base is 12 commits behind protected main; those 12 commits touch none of
  the ATS compatibility source, migration, web or `#462` test files. All `#462`
  files compared byte-identical between the base and protected main.
- Held local candidates were inspected and left untouched:
  `MulattoTech/paced-1102-462-web-readback` (web evidence validation fix) and
  the unmerged test-only candidates (`dsh-462-conformance-candidate`,
  `dsh-462-generic-unavailable-api`, `dsh-462-mixed-scope-provider`,
  `dsh-462-profile-readback-delta`, `mjobs-462-reference-evidence`,
  `mjobs-1226l-462-config-reopen-seam`, and local `mjobs-1226e/g-*` branches).

## Concrete normal-caller backend readback gap fixed

Through the normal mounted `create_app` route, profile-list readback returned
stored compatibility profiles from SQLite without validating their profile
metadata or canonical evidence. A profile with malformed stored rules,
malformed or missing evidence metadata, or an unsupported provider was still
presented with `validity: "EFFECTIVE"`, `GENERIC_LOCAL_ONLY`/`PROVIDER_SCOPED_UNVERIFIED`
applicability and echoed malformed rule/evidence fields, even though
evaluation of the same record already failed closed to `UNKNOWN`. Evidence
content tampering was likewise reported only on evaluation, not on readback.

Implementation changes:

- `services/documents/ats_resume_compatibility.py`: `_profile_valid` accepts an
  optional `verify_evidence_digests=False` mode for structural metadata checks;
  the evaluator keeps digest verification enabled by default.
- `services/documents/ats_compatibility_registry.py`: readback materializes and
  verifies stored profile/evidence metadata. Structurally invalid records fail
  closed as `INVALID_PROFILE` with `UNVERIFIED_INVALID_PROFILE` applicability,
  empty `rules`/`evidence`, sanitized metadata and an explicit limitation.
  Structurally valid records whose canonical evidence bytes no longer match the
  recorded SHA-256 keep the existing stored metadata contract and `validity`
  semantics, but report `integrity: "EVIDENCE_MISMATCH"` and an explicit
  evaluation-fail-closed limitation. Verified records report
  `integrity: "VERIFIED"`.
- `tests/integration/test_ats_ordinary_readback_validation_462.py`: new
  disjoint mounted `create_app`/SQLite normal-caller test file covering valid
  verified readback and evaluation, malformed rules, malformed/missing evidence,
  tampered evidence content and unsupported provider rows, with unchanged
  workspace/profile/evidence/upload state and hashes.

No trusted employer/tenant applicability resolver or provider-specific rule
evidence was added; those remain prerequisites under the owner decision moving
vendor-specific profiles after 1.0.

## Per-criterion evidence on the committed slice

| Issue #462 acceptance criterion | Evidence in this slice | Status |
| --- | --- | --- |
| Version ATS compatibility profiles with source evidence, applicability and confidence. | Durable immutable profiles/evidence remain in `ats_compatibility_registry.py` and migration `20261218ac01`; normal-caller list readback now verifies metadata and canonical evidence digests and exposes `integrity` (`VERIFIED` / `EVIDENCE_MISMATCH` / `INVALID_PROFILE`) while preserving stored rules/confidence only for structurally valid records. Built-in generic profile and registered synthetic profiles read back `VERIFIED`; malformed/tampered records fail closed. | Locally improved for stored-profile integrity; no verified provider profile ships. |
| Explain individual format/parse signals for a selected document and ATS; unknown providers/rules remain unknown. | Existing evaluator/API signal explanations and provenance are exercised by the targeted suite; new test asserts malformed, evidence-mismatched and unsupported-provider records evaluate to `UNKNOWN`/`PROFILE_EVIDENCE_MISMATCH_OR_INVALID` with no signals, no score and no malformed metadata echo. Provider-scoped local-parser checks remain `UNKNOWN` and unscored. | Local parser signals covered; trusted employer/tenant applicability resolver and verified provider rules remain absent. |
| Do not present compatibility as an employer hiring score or mutate factual content; show evidence and limitations. | Mounted normal-caller tests assert unchanged upload bytes and SHA-256, unchanged profile/evidence/workspace state, `LOCAL_FORMAT_PARSE_COMPATIBILITY` score label only (`Compatibility with MJobs' own parser`), `provider: null`, explicit limitations and read-only GET routes. | Covered by targeted synthetic SQLite/mounted tests; browser, PostgreSQL/Redis, Docker and hosted CI remain `NOT_RUN`. |

## Executed checks and limitations

Run with pinned `H:\DEV\MJobs\.venv\Scripts\python.exe` (Python 3.12.10) from
the worktree root, sequentially and with `-B -p no:cacheprovider`:

- `python -m pytest -q -p no:cacheprovider tests/unit/test_ats_resume_compatibility_462.py tests/integration/test_ats_resume_compatibility_462_api.py tests/integration/test_ats_compatibility_app_mount.py tests/integration/test_ats_provider_scope_app_mount_462.py tests/integration/test_ats_invalid_evidence_api_462.py tests/integration/test_ats_provider_evidence_source_readback_462.py tests/integration/test_ats_ordinary_readback_validation_462.py`
  -> `43 passed, 16 subtests passed`.
- `python -m tools.verification.catalogue` -> `PASS`.
- `python -m tools.verification.progress validate` -> `PASS`.
- `python -m tools.verification.progress_dashboard --check` -> `CURRENT`.
- `git diff --check` -> clean.

Resource gate before tests: `18.48 GiB` free physical memory (requirement at
least `8 GiB`) and about `70.9%` committed (requirement at most `90%`).

`NOT_RUN`: browser/Playwright, PostgreSQL/Redis, Redis/RQ workers, Docker
Compose, full unit suite, secret scan/gitleaks (dispatch grants no scan),
hosted CI, independent non-author review and remote publication. Acceptance
remains `NOT_RUN` in canonical matrices; `#462` stays open and no `Closes`
reference is used.
