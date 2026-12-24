# MJ-REQ-127 Windows owner-only secret-file restriction

Issue #128 (MJ-REQ-127), owner decision 2026-12-24. Task
`task_9d7f6e6a6384`, branch `MulattoTech/build-128-acl`. Base `origin/main`
`37598714e2deb7b5882613c65d9bd3ba3b517d86`; initial tested source commit
`22adbdd1c15f5f2603174f0f72bfee679a08b3f3`; review-fix tested source commit
`efc749760e0f32bccfd2aaf78fdba57eb5f0b598`; evidence commit follows it on the
same branch. Synthetic temporary files only: no real `.env`, notification token,
SMTP password file, provider credential, host ACL or production deployment was
opened or changed, and no full test suite, browser run or frontend build was
started.

This record covers the owner-decided Windows restriction slice. Canonical
acceptance records, shared planning matrices and the PR queue remain
coordinator-owned and unchanged.

## What changed

- `services/documents/private_storage.py` adds
  `restrict_file_descriptor_to_current_user(descriptor)`. On Windows it reopens
  the exact already-open file handle with `ReOpenFile` (`WRITE_DAC |
  READ_CONTROL`) and applies `SetSecurityInfo` with a protected DACL that grants
  full control only to the running token user. It verifies the result through
  the existing handle DACL check and fails with the fixed, value-free
  `PRIVATE_FILE_ACL_FAILED` error. Non-Windows callers are a no-op.
- `services/notifications/credential_acl.py` replaces the warn-only advisory
  with `restrict_windows_credential_file(descriptor, label=...)`.
  `services/notifications/configuration.py` now restricts notification token
  files and SMTP password files before any credential bytes are read, then
  refreshes handle metadata because the ACL write can update ctime. On failure
  it logs only `NOTIFICATION_CREDENTIAL_ACL_FAILED label=<fixed role>` and
  refuses the credential as `NOTIFICATION_CREDENTIAL_UNAVAILABLE`; no path,
  secret, principal or exception text is logged. Existing POSIX mode checks and
  their rejection behavior are unchanged.
- `cli/init_env.py` stays stdlib-only and runs isolated: its Windows ACL code
  is self-contained ctypes with no `services` import at module load or later.
  It restricts a newly created staging `.env` descriptor to the current
  Windows user before writing secrets, restricts an existing regular
  single-link `.env` on Windows, and fails closed with the fixed
  `PrivateConfigurationError` message and CLI exit 2 for existing Windows
  symlinks, hardlinks, directories or reparse points. POSIX keeps its existing
  `fchmod(0o600)` behavior and never rewrites existing POSIX modes.
- `Start-MJobs.ps1` adds the Windows-only
  `Set-MJobsPrivateConfigurationAcl` helper using .NET ACL APIs. It restricts
  the newly created temporary `.env` before secret bytes are written and
  restricts or verifies `.env` before reading it; a failure stops before Compose
  with the fixed message `Unable to restrict .env Windows permissions to the
  current user account; configuration was not used.` The helper is not called
  on non-Windows platforms, and an already exact owner-only ACL is verified and
  left unchanged.
- Tests use temporary files created under pytest or temporary directories
  only. The old warn-only test was replaced by
  `tests/unit/test_notification_credential_acl_restriction.py` and real
  temporary-file Windows ACL tests in
  `tests/unit/test_mj_req_127_windows_private_files.py`; launcher and
  stability/recovery expectations were updated for the post-restriction
  metadata read and `.env` ACL checks.

## Executed checks

### Windows focused tests (host: Windows, Python 3.12.10)

```text
python -m pytest -q -rs tests/unit/test_mj_req_127_windows_private_files.py tests/unit/test_notification_credential_acl_restriction.py tests/unit/test_notification_configuration.py tests/unit/test_notification_credential_file_safety.py tests/unit/test_notification_credential_compatibility.py tests/unit/test_notification_credential_stability.py tests/unit/test_notification_protective_recovery.py tests/unit/test_init_env.py tests/unit/test_start_mjobs.py tests/unit/test_mj_req_127_posix_secret_file_modes.py tests/unit/test_mj_req_127_credential_logging_boundary.py tests/unit/test_credential_store.py
```

Result on review-fix source commit `efc749760`: **421 passed, 15 skipped, 10
subtests passed** in 9.42s. The 15 skips
are the POSIX-only mode cases (12 + 2 in
`test_mj_req_127_posix_secret_file_modes.py`, 1 in
`test_notification_credential_stability.py`), not passes. The run executed real
Windows ACL checks on temporary token, SMTP-password and `.env` files, including
failure injection, cleanup and no-leak assertions. It also executed real
temporary symlink, hardlink and directory rejection tests for an existing
Windows `.env`, plus deterministic non-regular metadata cases.

The same PowerShell launcher script was also exercised against temporary
directories with both `pwsh` 7 and Windows PowerShell 5.1 for fresh and existing
`.env` files; both reached readiness and produced a single current-user `(F)`
ACE. The temporary directories were removed. Existing `test_start_mjobs.py`
also covers the fixed failure message when `.env` is an unusable directory.

### Linux focused tests (short-lived container, non-root, no network)

Executed in a short-lived container mounting the tested tree read-only,
`--rm --network none --cap-drop ALL --entrypoint /bin/sh` with the existing
`mjobs-main-integration:bf2ed4f` image:

```text
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q -rs -p no:cacheprovider tests/unit/test_linux_launcher.py tests/unit/test_mj_req_127_posix_secret_file_modes.py tests/unit/test_notification_credential_file_safety.py tests/unit/test_notification_credential_stability.py tests/unit/test_notification_credential_acl_restriction.py tests/unit/test_init_env.py
```

Result on review-fix source commit `efc749760`: **109 passed, 8 subtests
passed** in 24.98s. This covers the isolated `cli/init_env.py` Linux launcher
tests (the previous implementation failed 12 cases with `ModuleNotFoundError:
services`), the POSIX owner-only mode and
unchanged mode-rejection behavior (including the 14 tests skipped on Windows),
plus the platform-neutral restriction and `.env` tests. The container was
removed with `--rm`; no Docker Desktop or long-lived host process was started.

### Repository validators and secret scan

| Check | Result |
| --- | --- |
| `python -m tools.verification.catalogue` | PASS |
| `python -m tools.verification.progress validate` | PASS |
| `python -m tools.verification.progress_dashboard --check` | CURRENT |
| `python -m tools.verification.reference_provenance` | PASS |
| `git diff --check` | PASS |
| `python -m tools.verification.commit_provenance --commit HEAD` on `22adbdd1c` and `efc749760` | PASS (11 and 2 source files) |
| Gitleaks v8.30.1 via pinned Docker image `ghcr.io/gitleaks/gitleaks@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f` on a fresh temporary clone, `git /repo --log-opts=<merge-base>..HEAD --redact --no-banner --gitleaks-ignore-path /repo/.gitleaksignore` on `efc749760` | PASS, exit 0, 3 commits scanned, no leaks found; temporary clone removed |

## Known limitations / not run

- Full unit/integration suites, browser tests, frontend build and hosted CI were
  not run locally; the task asked for targeted headless tests only. Hosted
  `CI / required` and the CI secret-scan job remain for the draft PR run.
- The Linux check used the existing local image and the focused file list above;
  it did not run PostgreSQL, Chromium or the full unit inventory.
- Real operator `.env`, token and SMTP-password files were deliberately not
  opened; behavior is demonstrated on temporary files created by the tests.
- Independent exact-head review and integration decisions remain with the
  coordinator/integration owner. This draft PR is `Refs #128` only and must not
  be armed for auto-merge or merged by this task.
