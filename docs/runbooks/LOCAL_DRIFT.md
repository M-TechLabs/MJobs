# Local drift report and merged-worktree cleanup

`tools/maintenance/local_drift.py` shows local work that is not on GitHub and removes
linked worktrees whose work is already merged. It is a maintainer utility. It never
publishes, merges, pushes, or changes a PR, and it never uses `--force` or `-D`.

## Verified origin inventory (both commands)

Before any result, both commands run `git fetch --prune --no-tags origin`. Pruning matters:
if an upstream branch was deleted, a stale `refs/remotes/origin/<branch>` would still
contain its commits and hide work that is in fact unpublished. The fetch is the only write:
it writes only `refs/remotes/origin/*` and `FETCH_HEAD`. Only the `origin` remote is pruned;
other remotes are not fetched or pruned. It never changes local branches, worktrees,
stashes, or `refs/orca/*`.

- A successful fetch makes the snapshot **authoritative** (`verification.authoritative`
  is `true` in JSON).
- A failed fetch, or `--no-fetch`, makes the snapshot **UNVERIFIED**. The output begins with
  a `WARNING: UNVERIFIED snapshot` line and must not be used for cleanup decisions.
- `cleanup-merged --apply` is refused (exit `2`, nothing removed) unless the fetch succeeded
  in that same run. A dry run on an unverified snapshot is allowed, with the warning.

`--no-fetch` skips the fetch and makes no writes at all. `report --no-fetch` is therefore
the strictly read-only mode.

## Report

```powershell
python -m tools.maintenance.local_drift report [--older-than-hours 12] [--json] [--no-fetch]
```

- Covers every worktree from `git worktree list --porcelain`, including the main checkout
  (marked `main checkout`).
- For each worktree it reports the count of tracked changes, the count of untracked
  (non-ignored) files, the count of ignored entries, and the count of commits reachable from
  HEAD but on neither `origin/main` nor any remote branch. File names and contents are never
  printed.
- A worktree whose only content is ignored (for example a cache directory) is labelled
  `local`, not `clean`, because cleanup preserves ignored content. It is not counted as
  stale on that basis alone, since stale refers to unpublished tracked work.
- It also lists local branches that have commits on no remote.
- "Age" is the newest of: the commit time of the newest unpublished commit, and the
  modification time of a changed file. An item with local work whose age is unknown
  (for example, only deleted files) counts as stale.
- A worktree whose inventory cannot be read (for example, a corrupt `.git` file) is reported
  as `inventory failed` and counts as stale. Failures are never shown as clean.
- Exit code: `0` when nothing with local work is older than the threshold and nothing is
  unreadable, `1` when something is (a scheduler can flag `1`), `2` when `origin/main` is
  missing or git fails.

`--json` prints the same data with keys `verification`, `worktrees`, `branches`, `summary`,
and `stale`.

## Cleanup of merged worktrees

```powershell
python -m tools.maintenance.local_drift cleanup-merged          # dry run (default)
python -m tools.maintenance.local_drift cleanup-merged --apply  # removes qualifying worktrees
```

A linked worktree qualifies only when all of these hold:

- its inventory can be read (any failure keeps it, with the reason);
- it has no tracked changes, no untracked non-ignored files, and **no ignored files or
  directories at all**. Ignored content such as private data, caches, or local settings is
  preserved, so such a worktree is kept;
- its HEAD is reachable from `origin/main`;
- it is not the main checkout, not bare, not locked, its directory exists, and it is not the
  current directory or a parent of it.

With `--apply`, the plan is made first and the planned worktrees are then re-checked just
before each removal. A worktree is removed only if it still matches its plan exactly: the
same path, branch, HEAD, and `.git` marker (device, inode, and modification time). A worktree
that was replaced at the same path, switched to another branch, or moved to another HEAD is
refused, even if it has since become eligible. A worktree that was not eligible in the plan
is never removed. Each removal uses `git worktree remove` without `--force`. The branch is
deleted with `git branch -d` only when it is fully merged into `origin/main`.

Exit code: `0` on success or dry run, `1` if any removal or branch deletion failed, `2` on
error or when apply is refused for an unverified origin.

## Recovery and restore from the private archive

A retirement run keeps a **private** recovery archive outside the repository (never commit
or push it; it contains local paths, branch names and private file copies):

- a git bundle of unpublished refs (local branches, `refs/orca/*`, tags, scratch/recovery
  refs, and detached worktree HEADs under `refs/archive/*`), excluding history already
  reachable from `origin/main`, with its SHA-256 in the private manifest;
- per dirty worktree: `staged.patch`, `unstaged.patch`, `untracked-list.txt`, copied
  `untracked/` files, and `ignored-list.txt` (paths only; ignored contents were not copied);
- a private manifest/triage ledger that records the per-item inventory and classification.

Restore procedure (use placeholders for private local paths; do not paste them into the
repository or a PR):

1. Fetch `origin` first so history already on main is present, and keep the archive outside
   the repository.
2. Restore bundled refs under a separate namespace:
   `git fetch <private-bundle> 'refs/*:refs/restored/*'`. Inspect `refs/restored/*` and create
   a normal local branch from the desired tip when you need to work on it.
3. Restore a dirty worktree from its archived directory:
   - create a fresh worktree at the relevant base commit (`git worktree add <new-path> <ref>`
     or `git worktree add --detach <new-path> <commit>`);
   - check and apply the patches in order:
     `git -C <new-path> apply --check <archive-dir>/staged.patch` then
     `git -C <new-path> apply --index <archive-dir>/staged.patch` (if present), and
     `git -C <new-path> apply --check <archive-dir>/unstaged.patch` then
     `git -C <new-path> apply <archive-dir>/unstaged.patch`;
   - copy `<archive-dir>/untracked/` over the same relative paths in the new worktree;
   - use `<archive-dir>/ignored-list.txt` to regenerate ignored files such as caches or
     local settings (their contents were not archived).
4. Restore a retired branch: branch tips retired by `cleanup-merged` / the merged-only
   retirement were audited reachable from `origin/main`, so they can be recovered from the
   main history or from `refs/restored/*` in the private bundle. Do not force-push, rewrite
   `main`, or delete the archive until recovery is verified.
5. Verify the restore with read-only
   `python -m tools.maintenance.local_drift report --no-fetch` and compare against the
   private manifest. Keep the archive and any recovery copy until the owner confirms the
   verification is complete.

## Safety notes

- Review the dry run output before `--apply`.
- Tests use only synthetic temporary repositories, including a deleted-upstream case:
  `python -m pytest -q tests/unit/test_local_drift.py`.
- Nothing in this tool prunes or cleans the real repository. Run `--apply` only after a
  reviewed dry run and an authoritative snapshot.
