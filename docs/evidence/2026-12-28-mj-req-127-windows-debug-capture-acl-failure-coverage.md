# MJ-REQ-127 Windows debug-capture ACL failure coverage and stale-base repair (issue #128 stays open)

Requirement MJ-REQ-127 (Credential Storage), issue #128. This is one
supplemental author evidence record for reconciling draft PR #2317 with live
protected main, repairing the reviewer's stale-base NO-GO on the hardlinked
screenshot node, and recording deterministic failure-path coverage for the
synthetic Windows debug-capture private-ACL slice. It changes no product
source, canonical planning matrix, derived index/dashboard, credential, host
setting, browser profile, issue or PR state. Issue #128 remains **OPEN** and
canonical acceptance remains **PARTIAL**. This is an author evidence
checkpoint, not an independent acceptance review or human approval.

- Recorded at: 2026-12-28T18:59:29Z
- Verified live protected main (dispatch, local `origin/main`, GitHub branches
  API with `protected: true`): `69c77d8ec97c736602d3627be81e2d79c5c04e57`
- Existing PR #2317 remote head at dispatch:
  `d258ce672b49403e20f2cfadeba78d093cb13037` on
  `MulattoTech/mjobs-1226-128-windows-acl-receipt`
- Owned local worktree head at dispatch:
  `8366d628f135ae96fc0c7f5bee7ceb7e1b891f3b`, an ancestor of the remote PR
  head; the owned local branch was fast-forwarded to `d258ce672` without
  creating or deleting local-only state.
- Local reconciliation merge commit:
  `5193fd2fc3c3ec27ab2c4183480a42b0e8258fa1` (parents `d258ce672` and
  `69c77d8e`; ordinary merge, no force push, existing receipt note preserved
  byte-for-byte).
- Tested code/test commit:
  `684e4244075f91d42292c6a1ca65d7efc58bee7d` (retargets the vacuous
  hardlinked-screenshot node to the current screenshot writer and updates the
  matching hosted skip-contract node ID).
- Final evidence head: the commit that adds this note follows `684e42440` by
  this `docs/evidence` update only; the exact full head is recorded in the PR
  #2317 body and task handoff. After that final head was committed, the
  delegated Python environment was re-checked with `-ExpectedHead` equal to
  the final head and the same focused tests and repository validators were
  rerun; results are recorded in the PR body/handoff.

## Reviewer NO-GO repair and current screenshot writer

The independent non-author review at `d258ce672` returned NO-GO because
protected main already contains #2365 (commits including `c3342d414`,
`c3c902610` and `8f08f9bc2`), which changed
`services/applications/debug_capture.py` and
`services/applications/browser_capture.py` so
`capture_browser_failure` requests in-memory screenshot bytes via
`capture_redacted_screenshot(page, None, ...)` (`page.screenshot` is called
without `path`) and writes them through `_write_screenshot` /
`_atomic_artifact`. The previous draft node
`test_debug_capture_hardlinked_screenshot_is_refused_with_private_metadata`
defined a fake `Page.screenshot(self, *, path, **_kwargs)` that linked an
external file at `path`. On merged protected main the missing `path` keyword
raised `TypeError`, caught as a generic screenshot `FAILED` before any
hardlink existed, so the node passed vacuously (`screenshot_calls []`,
`status: FAILED`, `external_nlink 1`). That stale claim is removed.

Repair at `684e42440`:

- Replaced the stale node with
  `tests/unit/test_mj_req_127_windows_private_files.py::test_debug_capture_hardlinked_screenshot_destination_is_not_followed_with_private_metadata`.
  Its fake `Page.screenshot(**kwargs)` asserts `path` is absent and returns
  synthetic PNG bytes through the current in-memory API. After the real
  private attempt directory is created, the test plants a hardlink from the
  synthetic external broad-ACL file at `screenshot.png`, then runs the real
  capture flow. On current code `_write_screenshot` uses `_atomic_artifact`:
  it creates a fresh restricted temporary file with `O_EXCL`, writes the
  bytes, and `os.replace`s the destination. The hardlink is unlinked and
  replaced without being followed; the published screenshot is a distinct
  private owner-only file, the external broad file keeps its bytes and ACL
  and returns to link count 1, and private metadata reports
  `screenshot: {file: screenshot.png, status: CAPTURED}`.
- The explicit hardlink refusal helper remains
  `_restrict_capture_file`, which rejects `st_nlink != 1`; under the current
  writer it is called during existing capture-tree migration through
  `_restrict_existing_capture_tree`, not for browser-written screenshot
  files. That migration refusal remains covered platform-neutrally by
  `tests/unit/test_browser_debug_capture.py::BrowserDebugCaptureTests.test_hardlinked_existing_tree_file_fails_migration_without_removing_data`
  (added in `bbf248439`), which fails the capture closed without removing
  existing data.
- Updated the matching node ID in `tools/ci/hosted_skip_contract.json` under
  the existing exact reason `Native Windows owner-only file ACL check`. The
  module still has 21 collected nodes = 21 registered nodes (0 missing, 0
  stale); `test_final_ci_integrity.py` counts remain unit 143, browser 5,
  integration 80.

## PR #2383 compatibility re-check

PR #2383 (`MulattoTech/dsh-1205-128-finish`, head
`357e40a101706861cff772bd22b0817db30c05ac`) changes
`_prune_debug_captures_impl` in `services/applications/debug_capture.py`
(commit `662fb73ee`) so retention creates or tightens a missing/broad capture
root via `_ensure_capture_root` and fails closed before deleting anything.
It has no file overlap with the six PR #2317 paths, but touches the same
source module. On local test commit `684e42440` the #2383 `debug_capture.py`
change was temporarily applied (not committed, then restored byte-for-byte to
blob `6111e31c3`), and the affected capture/ACL tests plus #2383's three
retention-permission tests were run: `57 passed, 2 skipped, 33 subtests
passed in 4.93s` (the two skips are pre-existing POSIX-only lines). The
stale-base repair remains compatible with #2383; affected tests should be
rerun once either change lands. PR #2383 was not edited or merged.

## Preserved historical receipt note and provenance correction

- `docs/evidence/2026-12-27-mj-req-127-windows-debug-capture-acl-receipt.md`
  remains byte-for-byte unchanged and is honestly scoped as a historical
  author checkpoint for two nodes at `06a4fd7ce`. Reviewer-verified receipt
  facts stand (test blob `9a70c7b27d39e0aabc1e38c2b64eb2d5c8829312` at
  `c74be0273`, `34243d236` and `06a4fd7ce`; exact 13-path drift). Live
  protected main `69c77d8e` now includes #2365, which changed
  `debug_capture.py`, `browser_capture.py` and that test blob, so the
  2026-12-27 receipt's "current-main scope compatibility" paragraph is
  historical only and is **not current-main proof**.
- The prior version of this note inaccurately recorded the environment as
  prepared with `-ExpectedHead 26d474b17` while reporting tests at
  `bbf248439`; `prepare-worker-python.ps1` enforces HEAD equality, so that
  exact command could not have run at `bbf248439`. This replacement records
  only commands actually executed at the stated commits.

## Owned paths, scope and observed conflicts

Edited in `684e42440`:

- `tests/unit/test_mj_req_127_windows_private_files.py` (one stale node
  replaced with the current screenshot writer hardlink-destination node; the
  other four new native-Windows failure nodes unchanged)
- `tools/ci/hosted_skip_contract.json` (renamed node ID keeps 21/21 exact
  registrations under the existing `Native Windows owner-only file ACL
  check` reason)
- `tests/unit/test_final_ci_integrity.py` (unit skip allowance `138 -> 143`
  and module node count `16 -> 21`, unchanged from `bbf248439`)
- `tests/unit/test_browser_debug_capture.py` (two new platform-neutral
  deterministic failure nodes, unchanged from `bbf248439`)
- `docs/evidence/2026-12-28-mj-req-127-windows-debug-capture-acl-failure-coverage.md`
  (this record only)

Preserved or held:

- `services/documents/private_storage.py` was **not edited**. Held draft PR
  #2269 modifies that path and browser-profile files; new tests exercise
  existing helper behavior only.
- Held PR #2299, #2019, #2205 and parked #2249 file lists were rechecked via
  the GitHub files API; none overlap the six PR #2317 paths. Existing
  credential draft PR #2163 was preserved untouched.
- `services/applications/debug_capture.py` was **not edited** by PR #2317.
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
file-permission boundary, and the review-identified stale node had to be
retargeted so it truly covers the current writer. Criterion (1), real
operator/profile, provider and deployed-log evidence are not newly exercised
here and remain PARTIAL/NOT_RUN as recorded by earlier notes.

New deterministic failure nodes covered by this PR:

- `tests/unit/test_mj_req_127_windows_private_files.py::
  test_debug_capture_migration_restriction_failure_preserves_existing_broad_tree`
- `tests/unit/test_mj_req_127_windows_private_files.py::
  test_debug_capture_hardlinked_screenshot_destination_is_not_followed_with_private_metadata`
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

## Executed checks at exact tested commit 684e42440

- Environment: Windows CPython 3.12.10, workspace isolated `.venv` actually
  prepared and checked after `684e42440` was committed with
  `pwsh -NoProfile -File H:/DEV/MJobs-campaign/handoffs/prepare-worker-python.ps1 -Worktree H:/DEV/Orca/workspaces/MJobs/mjobs-128-windows-acl-receipt-06a4fd7c -ExpectedHead 684e4244075f91d42292c6a1ca65d7efc58bee7d`
  (pytest 9.0.3; `pip check` reported no broken requirements).
- Memory gate immediately before the expanded run: 14.84 GB free physical
  memory (8 GiB floor satisfied), 77.9% committed (<=90%), total physical
  about 63.11 GB; one light local Python lane only (no Docker, no
  PostgreSQL, no Chromium/browser launch, no heavy fixture lane, no nested
  workers).
- Focused/affected command and exact result:

```text
.venv\Scripts\python.exe -B -m pytest -q -rs -p no:cacheprovider --basetemp test-tmp\pytest-fc770a30a-expanded tests/unit/test_mj_req_127_windows_private_files.py tests/unit/test_browser_debug_capture.py tests/unit/test_debug_capture_filesystem_bounds_004.py tests/unit/test_debug_capture_requirement_sustain_180.py tests/unit/test_fleet_t12_debug_capture_budget.py tests/unit/test_private_document_storage_acl.py tests/unit/test_mj_req_127_rotation_restore.py tests/unit/test_final_ci_integrity.py tests/unit/test_mj_req_127_backup_and_logging_guards.py tests/unit/test_notification_credential_acl_restriction.py
```

Result: `147 passed, 4 skipped, 49 subtests passed in 117.22s`. This run
was executed on the working tree at commit `684e42440` (the basetemp folder
name retains the pre-amend commit label `fc770a30a`; the tree content is
identical). All seven new nodes executed and passed; zero new skips. The 4
skips are pre-existing platform-specific cases, not passes:
`tests/unit/test_browser_debug_capture.py` POSIX mode assertions (2, lines
25/55) and `tests/unit/test_mj_req_127_backup_and_logging_guards.py` POSIX
mode/symlink checks (2, lines 486/512).

- For reference, the PR's three originally changed test files at the merged
  commit before retargeting produced 69 passed, 2 skipped, 33 subtests passed
  in the reviewer's run; the expanded 10-file run above is the updated
  broader targeted evidence.
- Hosted skip contract verification: `pytest --collect-only -q` on
  `tests/unit/test_mj_req_127_windows_private_files.py` reports exactly 21
  node IDs; all 21 match `tools/ci/hosted_skip_contract.json` under reason
  `Native Windows owner-only file ACL check` (missing 0, stale 0);
  `test_final_ci_integrity.py` passed, including unit skip allowance 143
  and module node count 21.
- Ruff: `tests/unit/test_mj_req_127_windows_private_files.py` passes clean
  (`All checks passed!`). The unchanged files' prior baseline findings were
  not altered.
- Repository checks at the tested tree: `python -m tools.verification.catalogue`
  PASS; `python -m tools.verification.progress validate` PASS;
  `python -m tools.verification.progress_dashboard --check` CURRENT;
  `python -m tools.verification.reference_provenance` PASS;
  `python -m tools.ci.check_repository` PASS (0 errors); `git diff --check`
  PASS; `commit_provenance --commit 684e42440` PASS (1 source file).
- Post-commit final-head rerun: after the docs-only evidence commit, the
  environment was re-prepared with `-ExpectedHead` equal to the exact final
  head and the focused tests and repository validators were rerun; exact
  results are recorded in the PR #2317 body and task handoff.

## Per-criterion evidence and remaining gaps

- Criterion 1 (secret-free normal logs): **not modified or newly tested** by
  this slice; prior logs evidence is unchanged and not revalidated here.
- Criterion 2 (server-side secrets and appropriate file permissions): the two
  previously recorded synthetic Windows debug-capture ACL nodes remain
  recorded in the preserved 2026-12-27 note; this PR adds deterministic
  synthetic failure-path coverage for the current capture-tree/artifact/
  directory permission boundary, executed on Windows temporary files, plus
  platform-neutral descriptor/hardlink failure nodes. It does not prove real
  operator `.env`/token/SMTP files, real browser profiles, other storage
  boundaries, or concurrent hostile filesystem replacement.
- Canonical `MJ-REQ-127` remains **PARTIAL**; issue #128 remains **OPEN** and
  the PR uses `Refs #128, stays open` only (no `Closes`/`Fixes`/`Resolves`).

## Gates not passed (separate, require Lead clearance)

- Independent non-author review on the exact final head: **NOT_RUN** — Lead
  gate. The prior comment-only NO-GO at `d258ce672` is addressed by this
  repair; the earlier author-account review is not an independent non-author
  GO and is not claimed as one. A fresh genuinely independent non-author
  review of the updated exact head remains required.
- One-use secret scan on the updated commits: **NOT_RUN/pending** for the new
  commits; the earlier one-use Docker Gitleaks scan covered only the older
  4-commit range. No local scan was run here. Any later authorized Gitleaks
  work must use a fresh temporary clone and only the pinned Docker image
  `ghcr.io/gitleaks/gitleaks@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f`
  (v8.30.1) or the separately authorized hosted CI secret-scan job.
- Publication/PR metadata: executed after this commit as an ordinary
  non-force fast-forward to the same branch
  `MulattoTech/mjobs-1226-128-windows-acl-receipt` (never force push to main)
  with the PR #2317 body updated to the exact new head and truthful
  evidence/gates; PR body changes, labels/settings/queue/merge and CI reruns
  are not performed by this note.
- Hosted `CI / required` on the exact updated head: **NOT_RUN/pending**
  hosted run after publication; no manual CI rerun. Hosted Linux will skip
  the 21 registered Windows-only nodes and run the platform-neutral tests.
- Coordinator-owned reconciliation (canonical planning matrix, derived index
  and dashboard, issue #128 status, stale PR #2163) and real provider,
  deployment, deployed-log and real operator-profile checks remain
  **NOT_RUN** and are not claimed.
