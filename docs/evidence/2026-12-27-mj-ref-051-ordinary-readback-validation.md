# MJ-REF-051 (#462) ordinary compatibility readback validation - 2026-12-27

Local-only slice record. No scan, push, PR, ready action, issue action, live
provider work, browser, Docker, PostgreSQL/Redis or hosted CI was executed.
`#462` and `MJ-REF-051` remain OPEN/PARTIAL; canonical matrices, acceptance
records, planning files and shared web files were not edited.

## Baseline and local claim comparison

- Worktree: `H:\DEV\Orca\workspaces\MJobs\paced-1117-462-preflight`
- Isolated branch: `MulattoTech/paced-1117-462-preflight`
- Exact slice commit preserved: `e3ee030a9ff4cd2a1124c8608849ad968c1e1542`
- Slice base revision: `f83fc9499194d861f11e5ee47c300b6394c407dd`
- Live protected `origin/main` reconciled: `b82bfb3ff75e6f7a89fdc883eb79a711404f960c`
  (confirmed with `git ls-remote origin refs/heads/main`). The base is 14
  commits behind live protected main; those 14 commits touch none of the four
  slice files, so the slice diff against live protected main is byte-identical
  to the exact `e3ee030a` patch (4 files, `+582` / `-3`).
- Reconciliation merge commit: `07587499ed2e2906d03459ae9dd997ac48693ab7`
  (parents `e3ee030a9ff4cd2a1124c8608849ad968c1e1542` and
  `b82bfb3ff75e6f7a89fdc883eb79a711404f960c`); tree
  `b692dc993147cfd039b0d5aedb73990bf7ea6c96`. `e3ee030a` was not rewritten.
- Held local candidates were inspected and left untouched:
  `MulattoTech/paced-1102-462-web-readback` (web evidence validation fix) remains
  at `e8d0338494d6be8a46c8c66a48f98375e41e94fb`; the unmerged test-only candidates
  (`dsh-462-conformance-candidate`, `dsh-462-generic-unavailable-api`,
  `dsh-462-mixed-scope-provider`, `dsh-462-profile-readback-delta`,
  `mjobs-462-reference-evidence`, `mjobs-1226l-462-config-reopen-seam`, and local
  `mjobs-1226e/g-*` branches) were not modified or switched to.
- This reconciliation supersedes the earlier local comparison against
  `origin/main` `42c76c42ff0469a53e832cb8c94f4ea4f98941fd` (12 commits behind).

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

## Mounted configuration/readback proof

The disjoint mounted configuration/readback case is already present in the
slice and is not missing, so no duplicate test was added:

- `tests/integration/test_ats_ordinary_readback_validation_462.py`: registers
  synthetic generic and provider profile configurations in SQLite, then reads
  them back through the normal mounted `create_app` routes. A valid registered
  configuration reads back `integrity: "VERIFIED"` and evaluates unchanged;
  malformed rules/evidence, tampered evidence bytes and unsupported provider
  configurations are rejected or flagged through the same mounted readback.
- `tests/integration/test_ats_provider_scope_app_mount_462.py`
  (`test_persisted_scoped_rules_stay_unknown_after_sqlite_store_and_app_reopen`):
  closes and reopens the SQLite `Store` and mounted `create_app`, then proves
  persisted scoped-rule configuration and evaluation readback.
- `tests/integration/test_ats_provider_evidence_source_readback_462.py`:
  proves two stored profile versions keep their own evidence provenance after a
  fresh `Store`/`create_app` reopen.
- `tests/integration/test_ats_compatibility_app_mount.py` and
  `tests/integration/test_ats_invalid_evidence_api_462.py`: mounted route and
  readback rejection proofs.

## Lock-matched dependencies

The shared `H:\DEV\MJobs\.venv` environment was not lock-matched: it had
`pypdf` `6.21.4` while `requirements.txt` pins `7.2.0`, and lacked test pins
`pytest-xdist` `3.9.0` and `execnet` `2.1.2`. It was left unmodified. A fresh
temporary environment was created at
`C:\Users\Dylan\AppData\Local\Temp\mjobs-462-lock-venv` with Python `3.12.10`
and installed with `-r requirements.lock -r .github/test-requirements.txt -r
.github/docs-requirements.txt`. Independent metadata verification found
`pins=60 ok=60 missing=0 mismatch=0`; `pip check` reported `No broken
requirements found`. All checks below were executed with that lock-matched
environment.

## Per-criterion evidence on the committed slice

| Issue #462 acceptance criterion | Evidence in this slice | Status |
| --- | --- | --- |
| Version ATS compatibility profiles with source evidence, applicability and confidence. | Durable immutable profiles/evidence remain in `ats_compatibility_registry.py` and migration `20261218ac01`; normal-caller list readback now verifies metadata and canonical evidence digests and exposes `integrity` (`VERIFIED` / `EVIDENCE_MISMATCH` / `INVALID_PROFILE`) while preserving stored rules/confidence only for structurally valid records. Built-in generic profile and registered synthetic profiles read back `VERIFIED`; malformed/tampered records fail closed. Mounted configuration/readback proofs above pass. | **PARTIAL** (local improvement): no verified provider profile/evidence ships, and no trusted applicability resolver exists. |
| Explain individual format/parse signals for a selected document and ATS; unknown providers/rules remain unknown. | Existing evaluator/API signal explanations and provenance are exercised by the targeted suite; new test asserts malformed, evidence-mismatched and unsupported-provider records evaluate to `UNKNOWN`/`PROFILE_EVIDENCE_MISMATCH_OR_INVALID` with no signals, no score and no malformed metadata echo. Provider-scoped local-parser checks remain `UNKNOWN` and unscored. | **PARTIAL**: local parser signals covered; trusted employer/tenant applicability resolver (MJ-REQ-112) and verified provider rules remain absent. |
| Do not present compatibility as an employer hiring score or mutate factual content; show evidence and limitations. | Mounted normal-caller tests assert unchanged upload bytes and SHA-256, unchanged profile/evidence/workspace state, `LOCAL_FORMAT_PARSE_COMPATIBILITY` score label only (`Compatibility with MJobs' own parser`), `provider: null`, explicit limitations and read-only GET routes. | Covered by targeted synthetic SQLite/mounted tests; browser, PostgreSQL/Redis, Docker and hosted CI remain `NOT_RUN`. |

## Executed checks and limitations

Run from the reconciled worktree root (`07587499ed2e2906d03459ae9dd997ac48693ab7`,
tree `b692dc993147cfd039b0d5aedb73990bf7ea6c96`) with the lock-matched temporary
venv Python 3.12.10, sequentially and with `-B -p no:cacheprovider`:

- `python -m pytest -q -p no:cacheprovider tests/integration/test_ats_ordinary_readback_validation_462.py`
  -> `5 passed in 5.65s`.
- `python -m pytest -q -p no:cacheprovider tests/unit/test_ats_resume_compatibility_462.py tests/integration/test_ats_resume_compatibility_462_api.py tests/integration/test_ats_compatibility_app_mount.py tests/integration/test_ats_provider_scope_app_mount_462.py tests/integration/test_ats_invalid_evidence_api_462.py tests/integration/test_ats_provider_evidence_source_readback_462.py tests/integration/test_ats_ordinary_readback_validation_462.py`
  -> `43 passed, 16 subtests passed in 15.02s`.
- `python -m tools.verification.catalogue` -> `PASS`.
- `python -m tools.verification.progress validate` -> `PASS`.
- `python -m tools.verification.progress_dashboard --check` -> `CURRENT`.
- `git diff --check` -> clean.
- `python -m tools.verification.commit_provenance --commit 07587499ed2e2906d03459ae9dd997ac48693ab7`
  -> `PASS: no source-code changes in this commit` (merge commit).

Resource gate before tests (`Win32_PerfFormattedData_PerfOS_Memory`): `26.28 GiB`
free physical memory (requirement at least `8 GiB`) and
`PercentCommittedBytesInUse=64` (requirement at most `90%`).

`git fetch origin main` emitted a warning about an unrelated broken Orca
checkpoint ref (`refs/orca/checkpoints/7fa06f564d559472c2a0e06f/turn-b196689bce2fec165914`)
and its automatic `geometric-repack` failed; the ref was left untouched and
`origin/main` was verified against `git ls-remote origin refs/heads/main`
(`b82bfb3ff75e6f7a89fdc883eb79a711404f960c`).

`NOT_RUN`: browser/Playwright, PostgreSQL/Redis, Redis/RQ workers, Docker
Compose, full unit suite, secret scan/gitleaks (dispatch grants no scan),
hosted CI, independent non-author review and remote publication. Acceptance
remains `NOT_RUN`/`PARTIAL` in canonical matrices; `#462` stays open with
`Refs` only and no `Closes` reference is used.
