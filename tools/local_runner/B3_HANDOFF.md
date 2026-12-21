# B3 local PR checks — HELD

Worker task `task_af2814e6f0ee`, December 21, 2026. Worktree
`H:\DEV\MJobs-worktrees\b3-local-pr-checks`, branch
`MulattoTech/b3-local-pr-checks`, base `e39331a111b43dd5dcf5d53ba44c9c5d1a62364e`.
Only B3-owned workflows, controller, tests and narrow policy validation changed.
B1's `infra/local-runner/pool/` and existing reviewed workflow hashes are untouched.
Integration must reconcile B1's independent edits to `tools/ci/check_repository.py`.

Implemented: opt-in same-repository non-fork PR / merge-group local routing;
hosted fork and disabled routes; stable check names; original merge-source capture;
branch/source SHA guard before checkout; serialized watchdog; exact API mapping,
unstarted-job, cancellation-confirmation, workflow-blob and duplicate checks;
observe and disable controls. `README.md` contains the API contract, guard matrix,
platform limits and live qualification plan. Nothing was enabled or deployed.

## Executed local verification

Pinned interpreter: `H:\DEV\MJobs\.venv\Scripts\python.exe`, Windows, no installs.
Final focused validation on the committed source bytes, 2026-12-21 around 18:57Z:

- `python -m pytest -q tests/unit/test_local_pr_fallback.py tests/unit/test_public_ci_tools.py tests/unit/test_final_ci_integrity.py`: **PASS**, 107 tests and 76 subtests.
- `python -m tools.ci.check_repository`: **PASS**, zero errors.
- `python -m ruff check tools/local_runner/pr_fallback_watch.py tests/unit/test_local_pr_fallback.py`: **PASS**.
- `actionlint -shellcheck= .github/workflows/ci.yml .github/workflows/integration.yml .github/workflows/local-pr-fallback-watch.yml`: **PASS**. ShellCheck was disabled; no ShellCheck claim.
- `git diff --check`: **PASS**.

Broader attempt, 18:52–18:56Z:
`python -m tools.dev.prepush --base e39331a --budget-seconds 240`: **FAIL**.
Diff/policy/secret scan passed (4,891 files); full `pytest -q tests/unit` timed out
after 230.3 seconds within the 240-second command budget. B3 review edits continued
during that broader run; it is diagnostic output, not final-source acceptance.
No final full-unit PASS is claimed, and this run does not satisfy B2 integration.

## Publication and resume gate

Coordinator message `msg_60de05201a6d` explicitly holds push/PR until B2 is approved.
B2 PR #1898's published candidate was reported as
`f1a915c5a1f2007f247017556ac2ff1e0d144d17`, but review/checks remained pending and
its owner's worktree had newer edits. B3 did not run that worktree's integration
implementation, copy its code, or treat it as approved. PG17+Redis7 integration:
**NOT_RUN / HELD**, not replaced by PostgreSQL-only tests.

No push, PR, hosted validation, DeepSeek audit, auto-merge arming, merge, runner
provisioning or live fallback measurement occurred. Live timing and ephemeral
teardown: **NOT_MEASURED**. No settings/secrets/rulesets/permissions/billing changes.
The local check source has a self-review only, not independent approval.

After B2 merges or the coordinator supplies an approved stable command/revision:
reconcile and rebase current main, resolve the narrow policy overlap, run approved
`python tools/dev/prepush.py --integration`, capture exact-head fast + PG/Redis
evidence, rerun affected focused checks, and inspect A1 hosted counts before
publication (hold if running >=18 or queued >15; count local jobs separately).
Then push normally, open a PR with this evidence and the README contract, request
fresh exact-head independent DeepSeek review, and keep auto-merge off. Do not
claim measured fallback behavior or enable routing before B1/live qualification.
Stop new admissions at 2026-12-22T03:45Z and all work at 04:00Z unless newly directed.

Rollback before publication is removal of this isolated commit by normal review;
preserve branch/worktree and old refs. Runtime rollback is to disable either local
enable variable for future runs; in-flight/cancelled runs need explicit inspection.
