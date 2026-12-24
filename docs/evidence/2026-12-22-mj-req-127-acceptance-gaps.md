# MJ-REQ-127 acceptance-gap verification

Issue #128. Task `task_d4b5c02c4a97`, branch `MulattoTech/finish-128-acceptance-gaps`.
Base `dba1378a4fd9e55f4306bb8b9ae6df8cf214d9b7`; tested source commit
`9bc70e915bcdea754dc36f7f073d8cb2d2bae2d0`. Run 2026-12-22. Synthetic values
only: no real credentials, provider calls, mailbox access or submissions.

Follows PR #1895 (merged, `Refs #128`). Disposition: **PARTIAL**. Canonical
acceptance records are unchanged.

## What changed

- `apps/api/gmail_verification.py`: an unexpected exception in a Gmail route now
  becomes `503 GMAIL_CREDENTIAL_STORE_UNAVAILABLE`. Before, it was a 500 whose
  original exception the server logged. Known `GMAIL_*` responses, request
  validation and cancellation are unchanged. The failure logs
  `GMAIL_ROUTE_FAILED type=<exception class>` and no exception text.
- Two new test files for Gmail token and SMTP password log privacy, and a real
  Chromium session-cookie lifecycle.

No path was found in which a real Gmail failure puts a token into an exception
message. A real database write failure logged a traceback with parameters hidden
(`hide_parameters=True`), with neither token nor ciphertext. The change is
defense in depth, matching the boundary that provider-key routes already have.

The two new test files now hold 14 tests. Against the base
`gmail_verification.py`, seven fail because the exception escapes the app: six
unexpected-failure cases and the database write failure. Seven pass: one Gmail
lifecycle, one validation status, three SMTP and two browser.

## Results

| Check | Result |
| --- | --- |
| Windows, focused credential and privacy suite (list below), Chromium readmission opt-in enabled | 429 passed, 27 skipped, 85 subtests, **1 failed** (see Known failure) |
| Linux container, same list, non-root, no network, all capabilities dropped | 424 passed, 33 skipped, 72 subtests, 0 failed |
| Guarded disposable PostgreSQL: credential errors, profile routing, application log privacy | 47 passed, 34 subtests, no skips; fixture disposed |
| `npm ci` and `npm run build` for `apps/web`, Node 24 container | PASS (existing chunk-size warning) |
| `tools.ci.secret_scan` (checksum-pinned scanner, full branch history) | PASS on the tested source commit |
| catalogue, progress validate, dashboard `--check`, reference provenance, repository policy, `git diff --check`, commit provenance | PASS |
| Ruff on the new test files | PASS |

Ruff reports two findings in `gmail_verification.py` (import order, unused
`Annotated`). Both are present on the base commit and were left alone.

The Linux run covered the POSIX directory-mode, file-mode, FIFO and symlink
checks that Windows skips. Its skips were Windows-only or PostgreSQL tests. The
Windows run covered Windows DACL and real Chromium tests. Its remaining skips
were PostgreSQL, POSIX-only, or symlink creation unavailable on that host.

The Linux container used the existing local image `mjobs-main-integration:bf2ed4f`
with `git archive HEAD` piped in and no mounts. Dependency manifests are
unchanged between that image's commit and the base.

## Follow-up after the first-pass review

The automated review of head `8b69ac659` (the tested source commit plus
evidence and handoff only) noted that the new 503 left no server-side signal and
that Starlette's base `HTTPException` should pass through. Both are changed, with
assertions for the log line and for a 422 validation response. The table above
is for `9bc70e915`. After this change only focused checks were rerun, on
Windows: the new secret-category tests, the Gmail API, migration and unit tests,
and the email provider tests. The PostgreSQL, Linux, browser, frontend and
secret-scan runs were not repeated, under a coordinator hold on heavy local
gates. The last commit that changes product or test code is `689db13dc`; later
commits change only this document and the handoff.

That focused run (66 passed) selected, under `tests/`:
`integration/test_mj_req_127_secret_category_logs.py`,
`integration/test_gmail_verification_api.py`,
`integration/test_gmail_verification_migration.py`,
`unit/test_gmail_verification.py`, `unit/test_verification_assistant.py` and
`unit/test_email_provider.py`.

## Independent audit of `ef7e352bf`

DeepSeek Flash High gave a comment-only GO for the draft PARTIAL slice at
`ef7e352bffd78d5abc090cd4ba2cd2ec515b56cf`
([comment](https://github.com/M-TechLabs/MJobs/pull/1915#issuecomment-7966903724)).
It applies to that head only. It reported 61 focused tests passed, 20 more
privacy and validation tests passed with 12 skipped, the seven base failures
reproduced, and validators and commit provenance PASS. It did not run the secret
scan, Linux, PostgreSQL, full Windows, frontend or hosted heavy jobs.

Required before the PR leaves draft, on the final head: hosted `CI / required`
with the heavy jobs running, and the affected Linux, PostgreSQL, browser,
frontend and secret-scan checks. All are NOT_RUN on that head.

## Recheck on current main, 2026-12-24

Task `task_04f942672ecd`. `main` at `d69867f0e` was merged into the branch
without conflicts; tested commit `0b7322a30c57c50a5994f96e774c305c66b051c2`.
New file `tests/unit/test_mj_req_127_posix_secret_file_modes.py` (14 cases) uses
real files and real mode bits: a token or SMTP password file with any group or
other bit is rejected and left unchanged, and a new `.env` is `0600` under
umask `000` and `0277`. Product code is unchanged since `689db13dc`.

| Check | Result |
| --- | --- |
| Linux container, suite list below plus the new file and the two other notification credential files, non-root, no network, all capabilities dropped | 553 passed, 25 skipped (10 Windows ACL, 15 PostgreSQL), 72 subtests, 0 failed |
| Guarded disposable PostgreSQL: credential errors, application log privacy, provider connection bounds | 46 passed, 34 subtests, no skips; fixture disposed |
| Windows, focused Gmail, email, notification-file, `.env` and Chromium lifecycle tests | 147 passed, 15 skipped (POSIX only) |
| catalogue, progress validate, dashboard `--check`, reference provenance, agent skills, repository policy, `git diff --check` | PASS |
| Full unit suite, `apps/web` build, hosted heavy jobs | NOT_RUN locally; this branch changes no `apps/web` file |

The Linux image `mjobs-main-integration:bf2ed4f` has `pypdf` 6.21.4 while `main`
now pins 7.2.0; hosted CI installs the current pins. The PostgreSQL-backed
profile routing tests were not repeated.

The named-profile test below still fails on Windows on this commit. Open draft
PR #1951 (`Refs #127`) carries a fix that writes metadata after the owned session
ends; this branch does not duplicate it.

## Known failure, present on the base commit

`tests/integration/test_named_browser_profile.py::test_actual_mock_browser_and_auth_reopen_keep_configured_selection`
fails on this Windows host, also on an untouched archive of `dba1378a4`, and
passes on Linux. `record_browser_profile_use` runs while Chromium is open. It
re-checks the cookie-store ACLs, finds the capability ACE that the live browser
added, and refuses. It logs only `BROWSER_PROFILE_METADATA_UNAVAILABLE`. It
fails closed and exposes nothing, but profile metadata is not recorded on
Windows. Changing it means changing an ACL gate, so it is left for a separately
owned fix.

## Criterion mapping

"Never place passwords, cookies, tokens, API secrets, session credentials into
normal logs. Use server-side secrets and appropriate file permissions."

| Item | Evidence |
| --- | --- |
| Passwords | SMTP password failures (new); database exception privacy |
| Cookies, session credentials | Real Chromium create, rotate, delete, reopen in default and named profiles (new, Windows and Linux) |
| Tokens | Gmail refresh, access and client secret (new); Discord and Slack webhook filter |
| API secrets | Provider-key lifecycle (#1895) and error privacy |
| Server-side secrets | AES-GCM credential store; atomic `.env` creation |
| File permissions | POSIX modes and symlinks (Linux); browser-profile DACLs (Windows) |

## Still open

- Windows does not check DACLs on notification token or password files
  (`_private_file_info` checks mode and owner only off Windows), and `.env`
  inherits its directory's ACL. Whether to enforce either needs a decision:
  enforcing could refuse existing operator setups.
- The log tests exercise the paths above. They are not proof about every log
  site, proxy or third-party process.
- The final-head gates above, and a fresh independent audit of any new head.

## Suite list

```text
tests/unit: test_mj_req_127_credential_logging_boundary, test_credential_store,
  test_credential_connection_bounds, test_browser_profile_privacy,
  test_browser_profile_acl, test_browser_profile_metadata,
  test_browser_profile_configuration, test_browser_debug_capture, test_init_env,
  test_database_exception_privacy, test_validation_error_privacy,
  test_webhook_private_http, test_gmail_verification, test_email_provider,
  test_notification_credential_compatibility,
  test_notification_credential_file_safety
tests/integration: test_provider_credentials_api,
  test_provider_credential_timeout_api,
  test_provider_credential_connection_bounds, test_credential_error_privacy,
  test_gmail_verification_api, test_gmail_verification_migration,
  test_application_log_privacy, test_browser_profile_acl_windows,
  test_named_browser_profile, test_mj_req_127_browser_session_lifecycle,
  test_mj_req_127_secret_category_logs
tests/browser: test_windows_browser_profile_readmission_127
  (MJOBS_WINDOWS_BROWSER_READMISSION_127=1)
```
