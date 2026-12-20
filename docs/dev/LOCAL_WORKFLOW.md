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

## 2. Run fast pre-push validation

```powershell
python tools/dev/prepush.py
```

One command prints the runtime budget, each step result and the verdict; the
exit code is the verdict (`0` pass, non-zero fail). Steps:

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

Useful options:

```powershell
python tools/dev/prepush.py --base origin/main
python tools/dev/prepush.py --skip-web
python tools/dev/prepush.py --dry-run --budget-seconds 240
```

- `--base <rev>` changes the comparison base (default `origin/main`).
- `--skip-web` skips web lint/typecheck/Vitest.
- `--dry-run` prints the planned steps without running any command.
- `--budget-seconds` sets the total runtime budget (default 240 seconds).

The tool fails clearly if the base ref is unavailable; fetch `origin` first or
pass an available `--base`. It is intentionally small and deterministic, prints
no secrets, and does not modify the repository or push anything.

## 3. Run prepush plus local review

```powershell
python tools/dev/worktree_helper.py review --base origin/main
```

`review` runs the same prepush checks first and stops if they fail. When they
pass, it prints a deterministic local review packet: commits ahead of base,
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

- Prepush runs fast local gates only. It does not replace the full hosted
  **CI / required** check, the complete unit inventory, coverage gates,
  provider/task matrix, site build, dependency review, or the hosted Gitleaks
  secret scan (which remains authoritative for history).
- Local secret scanning is a lightweight high-confidence pattern scan scoped to
  the working tree and branch diff; it does not scan all history and is not a
  full secret-detection engine.
- Web checks are scoped where feasible; lint/typecheck are package-wide scripts
  and run only when web JS/TS files change. `--skip-web` explicitly skips them.
- Compose-dependent integration tests, PostgreSQL/Redis integration, browser
  and E2E checks, connected acceptance and the guarded fixture stack
  (`python -m tools.dev_fixture_guard run ...`) are not run by prepush. Run the
  affected checks separately as described in `docs/USER_TESTING.md`.
- To run the hosted-CI disposable Compose mock end-to-end check locally, use
  `python -m tools.dev.compose_smoke --yes` as documented in
  `docs/dev/COMPOSE_SMOKE.md`. It requires a reachable local Docker daemon with
  Compose v2, starts only an allowlisted disposable `mjobs-fixture-*` project,
  cleans up that project, and reports **NOT_RUN** when Docker is unavailable.
- `review` is deterministic local pre-flight; it is not the required independent
  non-author review (DeepSeek Flash High or a human reviewer) and does not
  approve, merge, label, or post statuses. Hosted CI and the PR publication
  policy (`docs/PR_PUBLICATION_POLICY.md`) remain mandatory.
