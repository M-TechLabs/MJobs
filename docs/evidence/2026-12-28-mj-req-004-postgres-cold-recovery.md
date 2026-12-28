# MJ-REQ-004 PostgreSQL cold connection recovery

Issue #5 remains OPEN/PARTIAL. This is scoped local evidence, not full requirement acceptance.

- Base under test: PR #2257 head `499a394a0d63975e82f38dfc8aba82920e2d5f95` with the accompanying integration test modification. Protected main at admission was `c90cb6d0a014fa2e704ddd369671bdc349fe8265`.
- Test source SHA-256: `7a5b140c755399f87139b73048beaa2ac15c7f06420fbf105d638b3b8af8360a`. Windows Python 3.12 worktree environment prepared by the campaign bootstrap.
- At 2026-12-28 06:56–06:57 UTC, the guarded disposable PostgreSQL profile ran `tests/integration/test_aggregator_bootstrap_postgres.py::PostgresColdTimeoutRecoveryTests` and `::PostgresSessionTimeoutCapTests`: **2 passed, 4 subtests passed**. PostgreSQL image `sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f`; exact container `fa4edacf352d974a82265c6148414cb620ba278831e9dc054ae4483811cde2dd` was absent after guard cleanup and guard audit was empty.
- The normal `Store.engine.connect` path encountered a loopback proxy stall before a real PostgreSQL handshake, returned `DATABASE_CONNECT_TIMEOUT` within the test limit, recovered through a second real connection while the first remained blocked, then completed and closed the late first driver connection. A subsequent checkout succeeded. The proxy and database were isolated loopback fixtures; this does not prove every OS, network blackhole, DNS or database failure mode.
- Focused affected units `python -m pytest -q tests/unit/test_database_lifecycle_bounds_004.py tests/unit/test_worker_fork_database_serialization.py`: **19 passed, 3 POSIX-only skips, 15 subtests passed**. `git diff --check` passed. Linux signal and RQ evidence remains associated with original head `499a394a`, not this later test-only source change.
- Captured output: local test and guard output above. Cancellation and retry: the caller timeout, late close and a fresh checkout were demonstrated for this connection case; generic cancellation and retry policies across all external operations remain unproven. Classification: fixed `DATABASE_CONNECT_TIMEOUT` was asserted. Broader requirement remains PARTIAL.

## Prior scan binding

The one-use scan of original head `499a394a0d63975e82f38dfc8aba82920e2d5f95` used `ghcr.io/gitleaks/gitleaks@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f`, `--network none --cpus 1 --memory 2g`, repository `.gitleaksignore`, `--redact=100`, and `git /repo --log-opts='--full-history --diff-merges=first-parent 4960db5af3a96e05ad9aab973146ac9ed4994458..499a394a0d63975e82f38dfc8aba82920e2d5f95'`. One invocation scanned 12 commits and found zero leaks, exit 0. Redacted report SHA-256 `37517e5f3dc66819f61f5a7bb8ace1921282415f10551d2defa5c3eb0985b570`; diagnostics SHA-256 `7594ea61910f8ba21a1ccf58bec6ca9e91aca8c35c200559c9244e12c118517a`. It does not cover this subsequent change, which requires a new exact-head grant and scan before publication.

Refs #5.
