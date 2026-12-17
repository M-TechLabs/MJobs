# Local drift report and merged-worktree cleanup

`tools/maintenance/local_drift.py` shows local work that is not on GitHub and removes
linked worktrees whose work is already merged. It is a maintainer utility; it does not
publish, merge, fetch, or change any PR or remote state.

## Report (read-only)

```powershell
python -m tools.maintenance.local_drift report [--older-than-hours 12] [--json]
```

- Covers every worktree from `git worktree list --porcelain`, including the main checkout
  (marked `main checkout`).
- For each worktree it reports the count of tracked changes, the count of untracked
  (non-ignored) files, and the count of commits that are reachable from HEAD but not from
  `origin/main` and not on any remote branch. File names and contents are never printed.
- It also lists local branches that have commits on no remote.
- "Age" is the newest of: the commit time of the newest unpublished commit, and the
  modification time of a changed file. An item with local work whose age is unknown (for
  example, only deleted files) counts as stale.
- Exit code: `0` when nothing with local work is older than the threshold, `1` when
  something is, `2` when `origin/main` is missing or git fails. A scheduler can flag `1`.
- Git runs with `--no-optional-locks`. The tool does not run `git fetch`; the result uses
  the remote-tracking refs as last fetched. Run `git fetch origin` first for a current view.

`--json` prints the same data with keys `worktrees`, `branches`, `summary`, and `stale`.

## Cleanup of merged worktrees

```powershell
python -m tools.maintenance.local_drift cleanup-merged          # dry run (default)
python -m tools.maintenance.local_drift cleanup-merged --apply  # removes qualifying worktrees
```

A linked worktree qualifies only when all of these hold:

- it has no tracked changes and no untracked, non-ignored files;
- its HEAD is reachable from `origin/main`;
- it is not the main checkout, not bare, not locked, and its directory exists;
- it is not the current directory or a parent of it.

With `--apply`, each qualifying worktree is re-checked immediately before removal and then
removed with `git worktree remove` (no `--force`). Its local branch is deleted with
`git branch -d` only when the branch is fully merged into `origin/main`. The tool never
uses `-D`, `--force`, `refs/orca/*`, or stashes. Anything dirty, unpushed, or unmerged is
kept and the reason is printed.

Exit code: `0` on success or dry run, `1` if any removal or branch deletion failed, `2` on
error.

## Safety notes

- Run `git fetch origin` before cleanup. A stale `origin/main` makes "merged" more
  conservative, so the tool keeps more work, not less.
- Review the dry run output before `--apply`.
- Tests use only synthetic temporary repositories: `python -m pytest -q tests/unit/test_local_drift.py`.
