# Local development workflow: worktree → prepush → review → draft PR

This is the fast local loop for MJobs changes. It mirrors the locally available
fast CI gates and never replaces hosted **CI / required**, independent
non-author review, or integration/Compose/browser checks.

Run all commands with the project Python environment (for example
`.venv\Scripts\python.exe` on Windows or `.venv/bin/python` on Linux/macOS).
`git` and `gh` must be installed and authenticated for the PR step.

## 1. Create an isolated worktree

From a clean checkout (the helper refuses a dirty base checkout):

```powershell
python tools/dev/worktree_helper.py create my-task --base origin/main
```

On Linux/macOS use the same command. The helper fetches `origin/main` by default;
pass `--no-fetch` for offline or local bases. It creates:

- a unique worktree directory under `<repo>/.worktrees/<slug>` (with `-2`, `-3`,
  … suffixes if the path or branch already exists),
- a new local branch `mworker/<slug>` starting at the resolved `origin/main`
  commit (override with `--branch`),
- never a force checkout and never a repository settings change.

Configure the worktree parent directory with `--root <path>` or the
`MJOBS_WORKTREE_ROOT` environment variable:

```powershell
$env:MJOBS_WORKTREE_ROOT = 'D:\worktrees\MJobs'
python tools/dev/worktree_helper.py create my-task --root 'D:\worktrees\MJobs'
```

Then enter the created worktree:

```powershell
cd <worktree-path>
```

## 2. Run local pre-push validation (CI-fast plus Docker PostgreSQL/Redis)

The full pre-push gate runs the fast local CI checks **and** PostgreSQL/Redis
integration tests against a fresh, bounded disposable Docker fixture. Run it
from the repository or worktree root before every push:

```powershell
# Equivalent full commands (use whichever is available on your workstation):
make prepush
python tools/dev/prepush.py --integration
```

`make prepush` invokes `$(PYTHON) tools/dev/prepush.py --integration`; pass
`PYTHON=<interpreter>` when the project Python is not the default `python`, and
pass extra flags through `PREPUSH_ARGS` (for example
`make prepush PYTHON=.venv/Scripts/python.exe PREPUSH_ARGS="--budget-seconds 1800 --python-timeout-seconds 1800"`).
The fast-only subset for quick iteration is `make prepush-fast` or
`python tools/dev/prepush.py`.

One command prints the runtime budget, each step result and a final summary;
the exit code is the verdict (`0` pass, `1` failure, `2` usage error,
`3` cleanup could not be proven / manual review required). Steps:

1. `diff-check` — `git diff --check HEAD` and `git diff --check <base>...HEAD`.
2. `repository-policy` — `python -m tools.ci.check_repository`.
3. `secret-scan` — high-confidence local secret patterns across the working
   tree (tracked plus untracked non-ignored files) and lines added on the branch
   versus `--base` (`<base>...HEAD`). It never scans full history and never
   prints matched secret text; findings are reported as path, line and rule.
4. `python-tests` — scoped unit tests for changed Python paths using the
   `tests/unit/test_<module>.py` / `test_dev_<module>.py` convention; shared or
   unmapped Python changes fall back to the broad `tests/unit` suite.
5. `web` — when files under `apps/web/` (or the trusted-review test) change:
   web lint and typecheck for JS/TS changes, scoped Vitest files when a changed
   source/test maps to one, otherwise the web test script. Skipped when there
   are no web changes.
6. `docker-integration` (with `--integration`) — starts a disposable local
   Docker fixture with **PostgreSQL 17 and Redis 7** (two containers) and runs
   the core cross-platform PostgreSQL/Redis integration tests:
   `tests/integration/test_operation_concurrency_postgres.py`,
   `tests/integration/test_application_state_machine_postgres.py`,
   `tests/integration/test_durable_ai_dispatch.py` and
   `tests/integration/test_fleet_t11_rq_recovery.py::FleetT11RqRecoveryTests`.
   Use `--integration-target <PATH>` (repeatable) to add more allowlisted
   `tests/integration/test_*.py` targets (optionally `file::Class::test`) to the
   same fixture run, for example:

   ```powershell
   python tools/dev/prepush.py --integration `
     --integration-target tests/integration/test_operation_concurrency_postgres.py::PostgreSQLConcurrencyTests
   ```

### Docker fixture safety and resource bounds

The `docker-integration` step is implemented in
[`tools/dev/prepush.py`](../../tools/dev/prepush.py) and follows the repository
[ephemeral fixture rules](../runbooks/EPHEMERAL_FIXTURES.md):

- It validates the reviewed `postgres:17` / `redis:7` pins in
  [`compose.yml`](../../compose.yml) and the reviewed local image digests before
  starting anything. It **never pulls or builds images** and never installs
  packages; missing/mismatched local images fail clearly before container
  creation. Project dependencies must already be installed in the pinned
  project environment. Pin parsing handles CRLF checkouts, quoted values and
  inline comments.
- It creates one uniquely named `mjobs-prepush-<12 hex>` bridge network and two
  containers (PostgreSQL 512 MiB / 1 CPU / 256 pids; Redis 256 MiB / 0.5 CPU /
  128 pids). All resources carry an ownership token, project, expiry and
  service label. Containers use `--restart no`, `--pull never`, tmpfs data
  directories (256 MiB PostgreSQL data, 128 MiB Redis data; no volumes),
  `no-new-privileges`, and loopback-only random host ports
  (`127.0.0.1::5432`, `127.0.0.1::6379`) outside the MJobs live ports.
- A fresh synthetic PostgreSQL password is generated per run and passed only
  through the environment of the PostgreSQL create and `psql` exec Docker calls
  (not other Docker `ps`/`inspect`/`rm` calls, not the watchdog, never Docker
  arguments and never printed); fixture URLs and outputs are redacted before
  display. The container is fresh, so Redis databases `14` and `15` and the
  disposable `mjobs_test*` databases are empty and isolated. Redis is
  intentionally passwordless because repository integration tests reject
  credentials in Redis URLs; it is confined to the unique bridge network and
  loopback-only publish for the short fixture lifetime. Treat that as an
  accepted local-loopback trust boundary for synthetic data only and do not run
  it on a shared untrusted multi-user host.
- The Docker CLI and detached watchdog receive only benign OS values plus the
  explicit Docker connection allowlist (`DOCKER_HOST`, `DOCKER_CONTEXT`,
  `DOCKER_TLS_VERIFY`, `DOCKER_CERT_PATH`, `DOCKER_CONFIG`). `DOCKER_AUTH_CONFIG`
  (registry credential payload) and every other inherited `DOCKER_*` variable
  are dropped; the integration test subprocess receives no `DOCKER_*` variables
  at all.
- The integration test subprocess receives an allowlisted environment containing
  only benign OS values plus the generated `MJOBS_*_POSTGRES_URL` /
  `MJOBS_*_REDIS*` fixture endpoints and `MJOBS_OPERATION_MODE=FIXTURE`.
  Inherited agent tokens (`GH_TOKEN`, `GITHUB_TOKEN`, `DEEPSEEK_API_KEY`,
  `ORCA_*`, provider keys), proxy variables, and inherited database/Redis
  targets are **not** passed to Docker or the tests.
- Normal completion, nonzero test failure, timeout or interruption always
  verifies ownership labels and removes only the exact token-labelled
  containers and network (`docker rm --force --volumes`, `docker network rm`),
  then re-lists to prove removal. It never prunes and never touches live
  `mjobs-micro`, `mjobs`, `mjobs-personal`, unlabelled or other fixtures.
  Failure to prove cleanup prints `MANUAL_REVIEW_REQUIRED` with the exact
  project/container/network IDs and returns exit code `3`; do not prune.
- A detached watchdog carries a one-hour TTL lease (extended past
  `--integration-timeout-seconds + 300s` when that is larger, avoiding a TTL
  race on maximum timeouts) and reaps only an expired, token-verified
  `mjobs-prepush-*` fixture if the foreground process dies. Each run first
  sweeps only expired, validly labelled prepush fixtures.
- Docker unavailable or permission denied makes the step **FAIL** with a clear
  message (it is `NOT_RUN`, never a pass). The integration subprocess has its
  own timeout via `--integration-timeout-seconds` (default 600 seconds) in
  addition to the fast-step `--budget-seconds` (default 900 seconds / 15
  minutes). Heavy scoped suites can raise the total budget or the per-phase
  timeout (`--python-timeout-seconds`, `--web-timeout-seconds`); a timeout or
  exhausted budget reports the exact failing command, phase and flag to raise.

Useful options:

```powershell
python tools/dev/prepush.py --base origin/main
python tools/dev/prepush.py --skip-web
python tools/dev/prepush.py --dry-run --budget-seconds 900
python tools/dev/prepush.py --integration --dry-run
python tools/dev/prepush.py --integration --integration-timeout-seconds 600
# Heavy scoped Python suite (for example workflow/checker regression tests):
python tools/dev/prepush.py --integration --python-timeout-seconds 1800
python tools/dev/prepush.py --integration --budget-seconds 1800 --python-timeout-seconds 1800
```

- `--base <rev>` changes the comparison base (default `origin/main`).
- `--skip-web` skips web lint/typecheck/Vitest.
- `--dry-run` prints the planned steps without running any command or Docker.
- `--budget-seconds` sets the fast-step runtime budget (default 900 seconds /
  15 minutes).
- `--python-timeout-seconds` optionally overrides the `python-tests` phase
  timeout; when larger than `--budget-seconds`, it extends the fast budget to
  match (useful for large scoped Python suites).
- `--web-timeout-seconds` optionally overrides the `web` phase timeout; when
  larger than `--budget-seconds`, it extends the fast budget to match.
- `--integration` enables the disposable PostgreSQL/Redis Docker integration
  step.
- `--integration-target <PATH>` adds a validated extra integration target
  (requires `--integration`).
- `--integration-timeout-seconds` bounds the Docker integration test command
  (default 600 seconds, maximum 3600).

The tool fails clearly if the base ref is unavailable; fetch `origin` first or
pass an available `--base`. It is intentionally small and deterministic, prints
no secrets, and does not modify the repository or push anything. The final
lines (`Revision`, `Base`, `Steps`, `PREPUSH`) are a concise summary to record
in the PR body together with the exact command you ran.

Run the tool's own guard/command-construction tests with:

```powershell
python -m pytest -q tests/unit/test_dev_prepush.py
```

## 3. Run fast prepush plus local review

```powershell
python tools/dev/worktree_helper.py review --base origin/main
```

`review` runs the fast prepush checks (the Docker integration step is not run by
`worktree_helper.py review`; run `make prepush` or
`python tools/dev/prepush.py --integration` for the full B2 gate) and stops if
they fail. When they pass, it prints a deterministic local review packet:
commits ahead of base,
diffstat, changed-path count, working-tree state, unresolved conflict-marker
check, and commit provenance validation for commits in the range
(`python -m tools.verification.commit_provenance`). It also prints a reminder
that this packet is pre-flight only; it is not an independent non-author review
and not hosted CI.

Use `--skip-web` or `--budget-seconds` to match prepush options.

### Optional local DeepSeek diff review

After prepush passes on a committed branch, you can run the optional local
DeepSeek branch-diff review helper:

```powershell
python -m tools.dev.deepseek_review --dry-run
python -m tools.dev.deepseek_review
```

See `docs/dev/DEEPSEEK_REVIEW.md` for configuration (`DEEPSEEK_API_KEY`),
chunking, report location and offline fixture usage. Its output is advisory
only: it is not the independent non-author review, a GitHub review/GO, or a
required status. Commit first; uncommitted changes are not included.

## 4. Commit and open a draft PR

Commit with valid trailers in the final paragraph (for AI-authored source
commits):

```text
AI-Agent: DeepSeek
AI-Model: <actual model ID>
Requirement: <issue / MJ-REQ / housekeeping>
Validation: <executed checks; NOT_RUN where needed>
UTC-Date: <ISO-8601 UTC>
```

Verify provenance and the diff before publishing:

```powershell
python -m tools.verification.commit_provenance --commit HEAD
git diff --check
```

Record the exact pre-push evidence in the PR body: the command used
(`make prepush` or `python tools/dev/prepush.py --integration`), the tested
revision/base, the `Steps:` line, the Docker integration result (for example
`16 passed, 18 subtests passed`) and any `NOT_RUN`/blocked items. Never report a
skipped or unavailable check as passed.

Open a draft PR with the helper:

```powershell
python tools/dev/worktree_helper.py pr `
  --title 'Short focused title' `
  --issue 123 `
  --body 'What changed and which checks ran.'
```

Safe defaults and refusals:

- refuses a dirty working tree, detached HEAD, `main`/`master`, or a branch
  equal to the PR base;
- refuses a branch with no commits ahead of the base;
- pushes the current feature branch with plain `git push -u origin <branch>`
  (never force-pushes) unless `--no-push` is passed;
- calls `gh pr create --base main --head <branch> --title ... --body ... --draft`;
  pass `--ready` only when the PR is ready for review;
- requires `--body`, `--body-file` or `--issue` and appends `Refs #N` for
  `--issue N`; refuses closing keywords (`Closes`, `Fixes`, `Resolves`);
- makes no repository, branch-protection, label, secret or settings changes.

After the PR exists, push follow-up commits normally (never force-push) and
monitor hosted checks. Update the branch with `main` only if GitHub reports a
merge conflict, recording the validated base SHA.

## Lifecycle cleanup

After the PR is merged and the merge is verified on `main`, from the canonical
checkout:

```powershell
git -C <canonical-checkout> fetch origin --prune
git -C <canonical-checkout> worktree remove <worktree-path>
git -C <canonical-checkout> branch -d <branch-name>
git -C <canonical-checkout> worktree prune
```

Never remove an unmerged or dirty worktree without a verified recovery copy
(for example a verified Git bundle); `git branch -d` refuses unmerged branches
by design. The conservative bulk cleanup helper is
`python tools/mjobs_prune_worktrees.py --bundle <verified-bundle>` (dry-run by
default, `--apply` to remove only clean internal worktrees). Never use
`git reset --hard`, `git clean`, force removal or force-push on someone else's
work.

## Limitations

- With `--integration`, prepush runs the fast local gates plus a bounded
  PostgreSQL 17 / Redis 7 integration subset in a disposable Docker fixture. It
  does not replace the full hosted
  **CI / required** check, the complete unit inventory, coverage gates,
  provider/task matrix, site build, dependency review, or the hosted Gitleaks
  secret scan (which remains authoritative for history).
- Local secret scanning is a lightweight high-confidence pattern scan scoped to
  the working tree and branch diff; it does not scan all history and is not a
  full secret-detection engine.
- Web checks are scoped where feasible; lint/typecheck are package-wide scripts
  and run only when web JS/TS files change. `--skip-web` explicitly skips them.
- The Docker integration step runs the core cross-platform PostgreSQL/Redis
  targets plus any explicitly passed `--integration-target` paths; it does not
  run all integration shards (the full hosted integration matrix has ~691 test
  files and browser/Playwright/Compose-stack suites), browser and E2E checks,
  connected acceptance, or the full guarded Compose fixture stack
  (`python -m tools.dev_fixture_guard run ...`). Run affected extras through
  `--integration-target` or separately as described in `docs/USER_TESTING.md`.
- The integration step requires a reachable local Docker daemon with the
  reviewed `postgres:17` and `redis:7` images already present locally; it never
  pulls images or installs packages. If Docker or an image is unavailable, the
  step fails honestly as `NOT_RUN` rather than passing.
- To run the hosted-CI disposable Compose mock end-to-end check locally, use
  `python -m tools.dev.compose_smoke --yes` as documented in
  `docs/dev/COMPOSE_SMOKE.md`. It requires a reachable local Docker daemon with
  Compose v2, starts only an allowlisted disposable `mjobs-fixture-*` project,
  cleans up that project, and reports **NOT_RUN** when Docker is unavailable.
- `review` is deterministic local pre-flight; it is not the required independent
  non-author review (DeepSeek Flash High or a human reviewer) and does not
  approve, merge, label, or post statuses. Hosted CI and the PR publication
  policy (`docs/PR_PUBLICATION_POLICY.md`) remain mandatory.
