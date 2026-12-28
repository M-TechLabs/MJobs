# MJ-REQ-127 exact-head credential-storage completion (issue #128 stays open)

Requirement MJ-REQ-127 (Credential Storage), issue
[#128](https://github.com/M-TechLabs/MJobs/issues/128). Draft PR
[#2383](https://github.com/M-TechLabs/MJobs/pull/2383) on branch
`MulattoTech/dsh-1205-128-finish` remains **PARTIAL** and uses `Refs #128`
only. Independent non-author exact-head audit, hosted `CI / required`, and the
integration-owner acceptance decision are outside this author task.

- Recorded at: 2026-12-28T18:35:00Z
- Exclusive owner: DeepSeek Harness worker `task_0da8e54cbbe9`,
  dispatch `ctx_47487f773cf1`, Orca session
  `orca_session_id:0d5292f6-9d72-4814-ad4e-5562dcfb499e`.
- Workspace: `H:/DEV/Orca/workspaces/MJobs/dsh-1205-128-finish`
- Base protected main verified from the canonical GitHub branch endpoint and
  local checkout: `fd49c00a234553d2323cedbd53c5517cadf2f7a0` (issue #128 open;
  six comments, latest 2026-12-21T18:44:15Z).
- Tested source commit: `662fb73ee66a16b51c2b710d7a4a9c34d6d60889` (tree
  contains `services/applications/debug_capture.py` blob
  `fd96418c7f732aa4b4e8039fb255f2913e70d514` and new test blob
  `b60001efa18a6ff1e0d970caebe1df5021fb9f32`). Later commits on the PR are
  evidence and planning only.

## Account of issue #128 criteria and merged work on current main

The authoritative requirement is: "Never place passwords, cookies, tokens, API
secrets, session credentials into normal logs. Use server-side secrets and
appropriate file permissions."

Merged evidence reconciled on main `fd49c00a2` includes PRs #1422, #1895,
#1915, #1951, #2088, #2117, #2172, #2222, #2233, #2240, #2273 and #2298.
Open PR #2317 (supplemental Windows debug-capture ACL receipt/failure tests)
is not merged on main and was not relied on or modified. The recorded
issue-comment gaps are accounted for on this exact head:

| Recorded gap | Current-main disposition on `662fb73ee` |
| --- | --- |
| POSIX permission and symlink checks | Existing POSIX mode/symlink/hardlink/FIFO tests are executed in the isolated Linux container; new retention permission tests exercise the POSIX mode path too. 623 passed, 11 skipped (10 registered Windows ACL nodes, 1 PostgreSQL subclass), 71 subtests. |
| Real/synthetic Chromium ACL lifecycle | Headless Windows Chromium synthetic temporary-profile/loopback tests executed: `test_browser_profile_acl_windows.py`, `test_named_browser_profile.py`, `test_mj_req_127_browser_session_lifecycle.py`, `test_windows_browser_profile_readmission_127.py` (with `MJOBS_WINDOWS_BROWSER_READMISSION_127=1`): 11 passed, 2 subtests. No real profile or site sign-in. |
| Guarded PostgreSQL fixtures | Guarded disposable PostgreSQL 17 fixture executed `test_credential_error_privacy.py`, `test_application_log_privacy.py`, `test_profile_ai_credentials_postgres.py`, `test_provider_credential_connection_bounds.py`, `test_backup_credential_recoverability_postgres.py`: 63 passed, 34 subtests, 0 skips; guard reported `Disposed PostgreSQL fixture`. |
| Frontend build | Workspace lockfile install `npm --prefix apps/web ci` and `npm --prefix apps/web run build` passed (238 packages; TypeScript/Vite build passed with the existing chunk-size warning). |
| Hosted CI and independent exact-head audit | Pending publication gates on the final PR #2383 head; first pass requested through the lead. Not represented as passed. |

Criterion 1 (no passwords/cookies/tokens/API secrets/session credentials in
normal logs) retains its merged regression coverage and exact-head local
results below for the exercised paths. It is not a proof about every possible
third-party process, proxy, OS log, deployed host, or future log site.
Criterion 2 (server-side secrets and appropriate file permissions) had one
remaining locally actionable defect on current main, fixed here.

## First unmet criterion, reproduction, and fix

**First unmet criterion (quoted):** "Use server-side secrets and appropriate
file permissions."

**Gap found on current main:** the bounded debug-capture retention path in
`services/applications/debug_capture.py` created a missing capture root with
`root.mkdir(parents=True, exist_ok=True)` (default OS permissions) and pruned
an existing root without verifying or tightening its permissions. Direct
retention calls therefore produced a Windows directory whose inherited DACL
failed `private_storage.require_private_directory` with
`DOCUMENT_STORAGE_NOT_PRIVATE`, and on POSIX depended on umask instead of the
required owner-only `0o700` mode; an existing broad root could be pruned
without first being made private.

**First reproducing fixture/command (before fix):**

```text
.venv\Scripts\python.exe -m pytest -q -rs -p no:cacheprovider tests/unit/test_mj_req_127_debug_capture_retention_permissions.py
```

Before the fix all three tests failed: `test_prune_debug_captures_creates_private_capture_root`
and `test_prune_debug_captures_migrates_existing_broad_root_without_data_loss`
failed on the broad root check, and
`test_prune_debug_captures_fails_closed_before_deleting_in_broad_root` did not
raise and deleted the expired fixture. Fixtures are synthetic pytest temporary
files only.

**Change:** `_prune_debug_captures_impl` now creates a missing root through the
existing `_ensure_capture_root` private boundary. On Windows it verifies an
existing root with `require_private_directory`; on POSIX it requires an
owner-only `0o700` root. When that check fails it runs the existing bounded
`_ensure_capture_root` migration before any scanning or deletion, and a
restriction failure propagates fail-closed before anything is removed.
Existing capture/safeguard behavior and tests are preserved. No held path
(`services/documents/private_storage.py`, browser-profile files,
`apps/api/main.py`, `services/applications/mock_adapter.py`) was edited.

New regression file `tests/unit/test_mj_req_127_debug_capture_retention_permissions.py`:
- `test_prune_debug_captures_creates_private_capture_root`
- `test_prune_debug_captures_migrates_existing_broad_root_without_data_loss`
- `test_prune_debug_captures_fails_closed_before_deleting_in_broad_root`

## Executed checks on exact source `662fb73ee`

| Check | Result |
| --- | --- |
| Windows focused credential unit suite (29 files including new regression file, POSIX-only tests skipped and then executed in Linux container) | **708 passed, 25 skipped, 82 subtests passed** |
| Windows non-browser credential integration suite (11 files; PostgreSQL-gated cases skipped here and executed via guarded fixture) | **80 passed, 15 skipped, 17 subtests passed** |
| Isolated read-only Linux container, non-root 1001, `--network none`, `--cap-drop ALL`, existing local image `mjobs-main-integration:bf2ed4f` (targeted POSIX permission/symlink suite including new regression file, backup mode/symlink checks, notification, browser-profile, debug-capture and `test_protected_config_credential_recovery.py`) | **623 passed, 11 skipped, 71 subtests passed** (skips: 10 Windows-only ACL nodes and the PostgreSQL subclass; no POSIX permission/symlink check skipped) |
| Headless synthetic Chromium ACL lifecycle/readmission on Windows | **11 passed, 2 subtests passed** |
| Guarded disposable PostgreSQL 17 fixture (5 integration files, synthetic data only; fixture disposed) | **63 passed, 34 subtests passed, 0 skipped** |
| `npm --prefix apps/web ci` + `npm --prefix apps/web run build` | **PASS** |
| Repository validators: `verification.catalogue`, `verification.progress validate`, `verification.progress_dashboard --check`, `verification.reference_provenance`, `verification.agent_skills`, `tools.ci.check_repository`, `git diff --check`, `verification.commit_provenance --commit HEAD` | **PASS** |
| Ruff on new test file; baseline comparison on `services/applications/debug_capture.py` | New test clean; debug_capture baseline/current identical 22 pre-existing findings (no new findings) |

The Windows run of `tests/integration/test_protected_config_credential_recovery.py`
hits a pre-existing host environment condition: this workstation's `%TEMP%`
ancestor DACL contains non-trusted sandbox principals, so the intentional
`migration_precondition` private-ancestor check refuses it. Its SQLite recovery
test passed in the Linux container; its PostgreSQL subclass was not executed
locally because this host's Windows ancestor ACL is outside the test's private
fixture boundary. This is recorded as a limitation, not converted into a pass.

## Remaining gates (NOT_RUN or pending for the lead)

1. Hosted `CI / required` on the final PR #2383 exact head (including hosted
   Linux unit inventory, integration PostgreSQL shards, web build, and CI
   secret-scan job). The draft PR was opened from source commit `662fb73ee`;
   hosted results are checked and reported in the PR/handoff, not claimed here.
2. Fresh independent non-author exact-head audit of the final PR #2383 head
   and the integration-owner acceptance decision. Prior GO records apply to
   older heads only; this author record is not independent review.
3. Real deployed-provider, deployment, deployed-host log, provider-side log,
   reverse-proxy and OS-log checks remain **NOT_RUN** and require a separately
   authorized environment; they are not claimed as PASS from synthetic local
   tests.
4. Real operator `.env`, notification token/password files, browser profiles,
   provider/mailbox credentials and real site sign-ins were never opened or
   used. All fixtures were synthetic temporary files/profiles; external
   submission stayed OFF; no GUI dialog/window, host setting, secret, ruleset,
   named hold, force-push, queue action or merge action was touched.

Canonical `MJ-REQ-127` remains **PARTIAL**; issue #128 remains **OPEN**.
