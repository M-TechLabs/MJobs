# MJ-REQ-127 Windows debug-capture ACL failure coverage (issue #128 stays open)

Requirement MJ-REQ-127 (Credential Storage), issue #128. This is one
supplemental author evidence record for reconciling draft PR #2317 with
current protected main and adding deterministic failure-path coverage for the
synthetic Windows debug-capture private-ACL slice. It changes no product
source, canonical planning matrix, derived index/dashboard, credential, host
setting, browser profile, issue or PR state. Issue #128 remains **OPEN** and
canonical acceptance remains **PARTIAL**. This is an author evidence
checkpoint, not an independent acceptance review or human approval.

- Recorded at: 2026-12-28T10:34:00Z
- Verified protected main (dispatch, local `origin/main`, live remote
  `refs/heads/main`): `c90cb6d0a014fa2e704ddd369671bdc349fe8265`
- Existing PR #2317 draft head at dispatch:
  `8366d628f135ae96fc0c7f5bee7ceb7e1b891f3b` on
  `MulattoTech/mjobs-1226-128-windows-acl-receipt` (old base
  `06a4fd7ce3828c26f6d5f538cf12af95036d3705`; two docs-only commits)
- Local reconciliation merge commit:
  `26d474b1742575a6113c3f0a1cd6250662781dea` (parents `8366d628f` and
  `c90cb6d0`; created locally by merging protected main into the existing
  draft ancestry without force push). Its tree differs from `c90cb6d0` only
  by the existing note
  `docs/evidence/2026-12-27-mj-req-127-windows-debug-capture-acl-receipt.md`,
  which was preserved byte-for-byte.
- Tested code/test commit:
  `bbf2484395d09f3b9360fd64aef8ad25cead4eed` (local branch
  `MulattoTech/dsh-0420-2317-finish`; parent `26d474b17`)
- Final evidence head: the commit that adds this file follows `bbf248439` by
  this `docs/evidence` addition only; the exact full head is reported in the
  task handoff.

## Owned paths, scope and observed conflicts

Edited in `bbf248439`:

- `tests/unit/test_mj_req_127_windows_private_files.py` (five new native
  Windows deterministic failure nodes)
- `tests/unit/test_browser_debug_capture.py` (two new platform-neutral
  deterministic failure nodes)
- `tools/ci/hosted_skip_contract.json` (five new exact Windows-only node IDs
  under the existing `Native Windows owner-only file ACL check` reason)
- `tests/unit/test_final_ci_integrity.py` (unit skip allowance `138 -> 143`
  and module node count `16 -> 21`)
- `docs/evidence/2026-12-28-mj-req-127-windows-debug-capture-acl-failure-coverage.md`
  (this record only)

Preserved or held:

- `services/documents/private_storage.py` was **not edited**. Open draft PR
  #2269 (`MulattoTech/fix-172-profiles`, head
  `a22be4973abbca424adfd6c38a4ade6c6cfe6077`) modifies that
  `+36/-20` shared path and browser-profile files, so it was treated as the
  held #2269 area/read-only shared path. New tests exercise existing helper
  behavior only; no conflicting edit was made.
- Existing credential review draft PR #2163
  (`MulattoTech/review-128-go-20261225`, head
  `2f677be85d77525c2d3806ac87e3b6f3fd0e405f`, base
  `047792f80c489e0cbbf1119b766074d16aa23b4f`, `mergeStateStatus: DIRTY`)
  was preserved untouched and is not used as a current review record.
- Among the 43 open PRs observed live at dispatch, no other open PR touched
  the files edited here. `services/applications/debug_capture.py` was not
  edited (the existing behavior already failed closed; no product regression
  was found).
- Host configuration, real operator `.env`/token/SMTP files, browser
  profiles, provider credentials, deployed services and old external
  evidence folders were not opened or changed. No trusted-Windows claim is
  made. All fixtures are synthetic temporary files under the owned workspace
  (disposable pytest `--basetemp test-tmp/...`, Git-ignored).

## First unmet criterion and reproduction

Issue #128 authoritative criteria are (1) never place passwords, cookies,
tokens, API secrets or session credentials into normal logs, and (2) use
server-side secrets and appropriate file permissions.

For this PR's slice, the first unmet acceptance item was deterministic
failure-path coverage for criterion (2)'s synthetic Windows debug-capture
file-permission boundary: the prior draft recorded only two passing
success/in-place-migration nodes. Criterion (1), real operator/profile,
provider and deployed-log evidence are not newly exercised here and remain
PARTIAL/NOT_RUN as recorded by earlier notes.

Reproduction before the change: the two prior debug-capture nodes
(`test_debug_capture_directories_and_artifacts_have_private_acls` and
`test_debug_capture_migrates_existing_broad_tree_without_removing_data`)
covered only private creation and broad-tree migration success. There were no
direct assertions for a hardlinked existing capture-tree file, directory or
descriptor ACL restriction failure, hardlinked screenshot artifact refusal,
non-directory restriction target, create-only adoption of an existing broad
leaf, or invalid descriptor rejection. The two platform-neutral additions
close descriptor-restriction cleanup and hardlinked migration on Linux/Windows.

New deterministic failure nodes in `bbf248439`:

- `tests/unit/test_mj_req_127_windows_private_files.py::
  test_debug_capture_migration_restriction_failure_preserves_existing_broad_tree`
- `tests/unit/test_mj_req_127_windows_private_files.py::
  test_debug_capture_hardlinked_screenshot_is_refused_with_private_metadata`
- `tests/unit/test_mj_req_127_windows_private_files.py::
  test_restrict_directory_path_refuses_regular_file_without_mutation`
- `tests/unit/test_mj_req_127_windows_private_files.py::
  test_create_private_directory_create_only_refuses_existing_broad_leaf_without_repair`
- `tests/unit/test_mj_req_127_windows_private_files.py::
  test_restrict_file_descriptor_rejects_invalid_descriptor_values`
- `tests/unit/test_browser_debug_capture.py::
  BrowserDebugCaptureTests.test_restriction_failure_cleans_unpublished_package`
- `tests/unit/test_browser_debug_capture.py::
  BrowserDebugCaptureTests.test_hardlinked_existing_tree_file_fails_migration_without_removing_data`

## Executed checks at exact tested commit bbf248439

- Environment: Windows CPython 3.12.10, workspace isolated `.venv` prepared
  and checked with
  `H:\DEV\MJobs-campaign\handoffs\prepare-worker-python.ps1 -Worktree H:\DEV\Orca\workspaces\MJobs\dsh-0420-2317-finish -ExpectedHead 26d474b1742575a6113c3f0a1cd6250662781dea`
  (pytest 9.0.3; `pip check` reported no broken requirements; commit
  `bbf248439` keeps the same requirements lock inputs).
- Memory gate immediately before the expanded run: 22252 MB free physical
  memory (8 GiB floor satisfied), approximately 60.7% committed (<=90%),
  total physical 64628 MB; one light local Python lane only (no Docker, no
  PostgreSQL, no Chromium/browser launch, no heavy fixture lane, no nested
  workers).
- Focused/affected command and exact result:

```text
.venv\Scripts\python.exe -B -m pytest -q -rs -p no:cacheprovider --basetemp test-tmp\pytest-bbf248439-expanded tests/unit/test_mj_req_127_windows_private_files.py tests/unit/test_browser_debug_capture.py tests/unit/test_debug_capture_requirement_sustain_180.py tests/unit/test_fleet_t12_debug_capture_budget.py tests/unit/test_private_document_storage_acl.py tests/unit/test_mj_req_127_rotation_restore.py tests/unit/test_final_ci_integrity.py tests/unit/test_mj_req_127_backup_and_logging_guards.py tests/unit/test_notification_credential_acl_restriction.py
```

Result: `136 passed, 4 skipped, 49 subtests passed in 99.96s`. All five new
native-Windows nodes and both new platform-neutral nodes executed and passed;
zero new skips. The 4 skips are pre-existing platform-specific cases, not
passes: `tests/unit/test_browser_debug_capture.py` POSIX mode assertions (2)
and `tests/unit/test_mj_req_127_backup_and_logging_guards.py` POSIX mode and
POSIX symlink refusal checks (2).

- Hosted skip contract verification: `pytest --collect-only -q` on
  `tests/unit/test_mj_req_127_windows_private_files.py` reports exactly 21
  node IDs; all 21 are in `tools/ci/hosted_skip_contract.json` under reason
  `Native Windows owner-only file ACL check`; a local simulated hosted
  skipped-JUnit verification accepted all 21 with `verify_hosted_skip`.
  `test_final_ci_integrity.py` passed, including unit skip allowance 143
  (+5) and module node count 21 (+5).
- Ruff: `test_mj_req_127_windows_private_files.py` clean. For
  `test_browser_debug_capture.py` and `test_final_ci_integrity.py`, HEAD
  baseline and current tree report identical error counts (6 and 3
  respectively), so no new Ruff findings by file/rule/message were
  introduced; existing findings were left untouched.
- Repository checks at the tested tree: `python -m tools.verification.catalogue`
  PASS; `python -m tools.verification.progress validate` PASS;
  `python -m tools.verification.progress_dashboard --check` CURRENT;
  `python -m tools.verification.reference_provenance` PASS;
  `python -m tools.ci.check_repository` PASS (0 errors);
  `git diff --check` PASS; `commit_provenance --commit bbf248439` PASS
  (3 source files).

## Per-criterion evidence and remaining gaps

- Criterion 1 (secret-free normal logs): **not modified or newly tested** by
  this slice; prior logs evidence is unchanged and not revalidated here.
- Criterion 2 (server-side secrets and appropriate file permissions): the two
  previously recorded synthetic Windows debug-capture ACL nodes remain
  recorded in the preserved 2026-12-27 note; this commit adds deterministic
  synthetic failure-path coverage for the same capture-tree/artifact/directory
  permission boundary, executed on Windows temporary files. It does not prove
  real operator `.env`/token/SMTP files, real browser profiles, other storage
  boundaries, or concurrent hostile filesystem replacement.
- Canonical `MJ-REQ-127` remains **PARTIAL**; issue #128 remains **OPEN** and
  the PR uses `Refs #128, stays open` only (no `Closes`/`Fixes`/`Resolves`).

## Gates not passed (separate, require Lead clearance)

- Independent non-author review on the exact final head: **NOT_RUN**. Prior
  GO/NO-GO records apply to older heads; the earlier NO-GO
  `ctx_d2dc7e5119ea` was addressed at `8366d628f`, not at this head.
- One-use secret scan: **NOT_RUN**; no scan was performed. Any later
  authorized Gitleaks work must use a fresh temporary clone and only the
  pinned Docker image
  `ghcr.io/gitleaks/gitleaks@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f`
  (v8.30.1) or the separately authorized CI secret-scan job.
- Publication/remote metadata: **NOT_RUN**. Nothing was pushed, edited on
  GitHub, marked ready, or queued. The local head descends from the existing
  draft head `8366d628f` via merge `26d474b17`, so a fast-forward push to
  `MulattoTech/mjobs-1226-128-windows-acl-receipt` is possible without force
  once cleared. PR #2317 body and remote metadata were not edited.
- Hosted `CI / required` on the exact final head: **NOT_RUN/pending
  publication**. Hosted Linux will skip the 21 registered Windows-only nodes
  and is expected to run the two new platform-neutral tests; the local Linux
  container and Windows-native evidence remain separate.
- Coordinator-owned reconciliation (canonical planning matrix, derived index
  and dashboard, issue #128 status, stale PR #2163) and real provider,
  deployment, deployed-log and real operator-profile checks remain
  **NOT_RUN** and are not claimed.
