# MJ-REQ-127 credential lifecycle verification

Task task_59abc7f47a78; branch MulattoTech/finish-128-refill-astra.
Base: 290a762863717e2f4707d427ce052d8245cb7648.
Executed on Windows using H:/DEV/MJobs/.venv/Scripts/python.exe, 2026-12-21
18:13–18:18 UTC. Synthetic fixtures only; no real provider calls or submissions.

The existing implementation already encrypts provider credentials, returns masked
metadata, sanitizes credential API failures, and checks browser profile permissions.
No production-code defect was established in the inspected scope. This change adds
API-level DEBUG log capture through rotation, SQLite reopen, server-side probe,
deletion, and failed rotation/deletion. Failed writes retain the original ciphertext
and rotation count. Deleted credentials cannot invoke a provider probe. Response,
database and formatted-log assertions exclude both synthetic secrets and the fixture
encryption key. The original negative logging control remains in place.

Test source SHA-256:
`3e9cb6a032c8d6ab2e2353dd59a3614a2a0ec56b062d4a50b4176e1526312ed7`.
Only this test file changes executable inputs; evidence and handoff are documentation.

Executed commands (python denotes the pinned interpreter above):

```text
python -m pytest -q -rs tests/unit/test_mj_req_127_credential_logging_boundary.py tests/unit/test_credential_store.py tests/integration/test_provider_credentials_api.py tests/integration/test_credential_error_privacy.py tests/unit/test_browser_profile_privacy.py tests/unit/test_browser_profile_acl.py tests/unit/test_browser_debug_capture.py
```

Result: 102 passed, 17 skipped, 75 subtests passed. Twelve PostgreSQL skips were
subsequently covered below. Remaining skips: three POSIX directory-mode checks,
two unavailable symlink-creation checks. Windows ACL unit checks passed.

```text
python -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 10 -- <pinned-python> -m pytest -q -rs tests/integration/test_credential_error_privacy.py tests/integration/test_profile_ai_credentials_postgres.py
```

Result: 23 passed, 18 subtests passed; 16 profile-routing tests skipped because that
suite needs a separate environment variable. A second guarded run explicitly mapped
the guard's disposable MJOBS_TEST_POSTGRES_URL to MJOBS_AI_EVALUATION_POSTGRES_URL
inside the child process before pytest imported the suite:

```text
python -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 10 -- <pinned-python> -c 'import os, pytest; os.environ["MJOBS_AI_EVALUATION_POSTGRES_URL"] = os.environ["MJOBS_TEST_POSTGRES_URL"]; raise SystemExit(pytest.main(["-q", "-rs", "tests/integration/test_profile_ai_credentials_postgres.py"]))'
```

Result: 16 passed. Both guarded fixtures reported disposal. The pinned local image
was used without downloads; no shared database or host settings were changed.

Additional PASS: Ruff on the changed test (after correcting import formatting),
py_compile on the changed test, verification.catalogue, verification.progress validate,
verification.progress_dashboard --check, verification.reference_provenance,
and git diff --check. Git commit provenance is checked after committing.

Disposition: PARTIAL for whole-requirement acceptance; local regression coverage
verified. Real Chromium session permission lifecycle, POSIX execution, unavailable
symlink cases, frontend production build and fresh independent DeepSeek audit are
NOT_RUN. No frontend or product source changed. Canonical acceptance matrices,
shared queue and session handoff remain coordinator-owned and unchanged.
Initial delivery preserved local commit 69988fe53f54321e5cfe89670628053f9f180f4c.
Follow-up task task_f5a177564197 authorizes a truthful draft PR with Refs #128;
auto-merge and issue closure remain off. At 18:21 UTC, fetched main was
e39331a111b43dd5dcf5d53ba44c9c5d1a62364e. Its intervening changes affect only
Diagnostics UI/screenshots and unrelated browser tests, so no merge was needed.
All five lifecycle tests passed again on 69988fe53, as did commit provenance and
diff validation. This follow-up changes documentation only; executable test bytes
retain the SHA-256 recorded above. Fresh exact-head independent DeepSeek security/code
review is requested through the coordinator after publication. Full acceptance
and any new credential-storage implementation remain unclaimed.
