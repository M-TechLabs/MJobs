# Local worktree and obsolete branch retirement summary — 2026-12-18 sprint

Sanitized public acceptance evidence for **#526** `[Maintenance] Safely retire historical worktrees and obsolete local branch refs` (maintenance/bookkeeping; no canonical matrix row or MJ-REQ-292 step). Machine-readable companion: `docs/evidence/2026-12-18-local-worktree-retirement-summary.json`.

This record contains aggregate counts, classifications, reason categories, hashes, commit SHAs and public repository paths only. Raw local paths, user names, tokens, sensitive branch names, worktree contents and per-item manifest paths remain in the private local archive and are intentionally not copied here.

## What safe tooling exists (merged on main)

- `tools/maintenance/local_drift.py` (448 lines) — `report` and `cleanup-merged`. It fetches/prunes only `origin` (or warns `UNVERIFIED` with `--no-fetch` / failed fetch and refuses `--apply`), reports tracked/untracked/ignored counts and unpublished commits, and removes only clean linked worktrees whose HEAD is reachable from `origin/main` and that have **no ignored content**. Apply re-checks path, branch, HEAD and `.git` marker immediately before each removal; it uses `git worktree remove` without `--force` and deletes a branch with `git branch -d` only when fully merged. It never touches the main checkout, current directory, dirty worktrees, stashes, or `refs/orca/*`, and never prints file contents.
- `docs/runbooks/LOCAL_DRIFT.md` — operating rules and, added by this change, the sanitized recovery/restore procedure.
- `tests/unit/test_local_drift.py` — 22 synthetic tests covering clean merged removal with branch, ignored-content preservation, replacement/branch/HEAD identity refusals, failed inventory fail-closed, deleted-upstream prune behavior, unverified apply refusal, tracked/untracked/ahead/unmerged protection, main-checkout/current-directory exclusion, threshold exit codes, JSON no-file-contents, ignored-only `local` labelling, and missing `origin/main`.
- Merged PRs:
  - **#1704** merge `5cd7f9bc6d2eea9d790ea473b53286c999773f53` (2026-12-18 14:25:26 -06:00) — adds the local drift report and merged-worktree cleanup.
  - **#1709** merge `bff6a40d9d9a97ee8f4033e7b0286d030411b536` (2026-12-18 15:18:35 -06:00) — corrects docs and labels ignored-only worktrees `local` (preserved), not `clean`; PR body reports `tests/unit/test_local_drift.py`: 22 passed.

## Sources read (private local sprint archive)

Both drift report headers state `origin fetch --prune origin succeeded` (authoritative snapshots).

| Relative artifact | Lines | SHA-256 |
|---|---:|---|
| `README.md` | 7 | `ce784cac264b230f8b159b0cb507edb2445b259b4521ed44e1ad16492922e1e0` |
| `cleanup/report-before.txt` | 2,139 | `2c19b5a1b12e5b381e3e11d90949da62a48e6dab63b93a45382c04e267dbaa5b` |
| `cleanup/cleanup-dry-run.txt` | 1,482 | `428a879ed73206283abddc7594fa0e21fcf6fa547572860405bf9419369310cc` |
| `cleanup/removal-log.jsonl` | 183 | `cb29eb45e9118920c23eb6722b3ade8f203562528c8d279c28a8ccdbd16c0ee6` |
| `cleanup/report-after.txt` | 1,968 | `21f0a3367165655a065475a3f76dfa0be9ee88d727f9b8a62c8d4224991d515c` |
| `triage/SUMMARY.md` | 145 | `07a7039720020ee8122252599b1651b769f1dc080edf0d8162eaf551e6cf8b06` |
| `triage/LEDGER-UPDATE.md` | 60 | `7f923cd71d31098cc94cdd287a01877b768bc5fdf119bcfca1616fd48bf7ef34` |

Assigned base/audited revision: `a8531c173ead0e06b025b5cc72a9ce239e3b792f` (MulattoTech/MJobs). Tool source read at this revision: `tools/maintenance/local_drift.py` (448 lines), `docs/runbooks/LOCAL_DRIFT.md` (88 lines before this change), `tests/unit/test_local_drift.py` (357 lines, 22 tests).

## Before and after (authoritative drift reports)

Threshold 12h, base `origin/main`.

| State | Before (report-before.txt) | After (report-after.txt) |
|---|---:|---:|
| Worktrees total | **1,475** | **1,304** |
| `clean` (no local work, no ignored) | 186 | 4 |
| `local` (local work, not stale) | 649 | 660 |
| `STALE` (unpublished/untracked older than threshold or unreadable) | 640 | 640 |
| With local work (`local` + `STALE`) | 1,289 | 1,300 |
| Unreadable inventory failures | 0 | 0 |
| Local branches with unpublished commits | 657 | 657 |
| — non-stale / stale branches | 1 / 656 | 1 / 656 |

Reconciliation: **183** clean worktrees were removed (all 183 appear in `removal-log.jsonl`, all were `clean` in the before report, and all 183 are absent from the after report). **12** new worktrees were created between snapshots (all `local`), and one common worktree moved `local -> clean`. Arithmetic: `1475 - 183 + 12 = 1304`; clean `186 - 183 = 3` preserved + 1 transition = 4; local `649 - 1 + 12 = 660`; stale unchanged at 640.

The dry run snapshot (`cleanup-dry-run.txt`, 1,482 lines) covered **1,481** worktrees = 1,475 before-snapshot paths + 6 later-created worktrees; it reported **1,297 keep** and **184 would remove** (179 with a branch, 5 detached/no branch). The actual removal log has **183** removals: the 184th dry-run candidate was a clean workspace retained in the after snapshot as `clean`; the removal log records no reason. All 184 dry-run candidates were `clean` in the before snapshot.

## Removals and branches retired

`cleanup/removal-log.jsonl`: 183 JSON records, all distinct worktrees.

- **183 worktrees removed** through Orca: `outcome=removed`, `orca_returncode=0`, `orca_ok=true`, `orca_result_removed=true`, `worktree_removed=true`; Orca reported `orca_result_branchDeleted=false` for all 183 (branch deletion happened in a separate step).
- **178 unique branches deleted** after the worktree removal: `planned_delete_branch=true`, `branch_merged_audit=true`, `branch_delete_returncode=0`, `branch_outcome=deleted`. All 178 are absent from the 657 unpublished-branch list before/after.
- **5 detached worktrees** had no branch: `planned_delete_branch=false`, empty branch, `branch_outcome=no_branch`.

Evidence note on method: the log stores outcome fields, not command lines or a force flag. The documented method is non-force worktree removal and merged-only `git branch -d`; the artifact independently shows Orca removed the worktrees without deleting branches, and a separate merged-audited branch deletion returned 0 for 178 branches.

## Preserved / blocked counts and reason categories

Preserved from the before snapshot: **1,292** worktrees = 649 local-with-local-work (not stale) + 640 stale + 3 clean (2 whose HEAD is not reachable from `origin/main`, plus the 1 retained dry-run candidate).

Dry-run keep reasons (`cleanup-dry-run.txt`, 1,297 keep rows; counts overlap):

| Reason category | Worktrees |
|---|---:|
| Ignored content present (preserved) | 1,081 |
| HEAD not reachable from `origin/main` | 464 |
| Tracked changes | 154 |
| Untracked non-ignored files | 133 |
| Main checkout / current directory | 1 |

Exact dry-run keep reason combinations (sum = 1,297):

| Combination | Count |
|---|---:|
| ignored only | 611 |
| ignored + HEAD unreachable | 335 |
| HEAD unreachable only | 96 |
| tracked only | 62 |
| ignored + untracked | 46 |
| ignored + tracked | 44 |
| untracked only | 40 |
| ignored + tracked + untracked | 20 |
| ignored + HEAD unreachable + untracked | 12 |
| ignored + tracked + HEAD unreachable | 9 |
| tracked + untracked | 9 |
| tracked + HEAD unreachable | 6 |
| ignored + tracked + untracked + HEAD unreachable | 4 |
| HEAD unreachable + untracked | 2 |
| main checkout + current directory | 1 |

The explicit per-item preserved/blocked list (worktree names, branch names, paths and reason strings) is retained in the private local archive/triage ledger and is not copied into the public repository.

## Private recovery archive reference

- Location category: maintainer workstation private local storage **outside** the repository; not committed or pushed; retained after the run.
- Git bundle of unpublished refs: **4,221 refs** (local branches, `refs/orca/*`, tags, scratch/recovery refs, plus 15 detached worktree HEADs under `refs/archive/*`), excluding history reachable from `origin/main`; SHA-256 `f7dab2ff06621420c9aeed36473e93c5d1c98aa22f0065afc78396ea5b38ea52`.
- Worktree inventory: **1,447 scanned**, **234 dirty worktrees** archived, **712 untracked files** copied, **0 errors**. Each dirty worktree directory holds `staged.patch`, `unstaged.patch`, `untracked-list.txt`, `untracked/` copies, and `ignored-list.txt` (paths only — ignored contents were not copied).
- Private manifest: ref and worktree inventory retained locally; not published.

Archive triage (`triage/SUMMARY.md`, `triage/LEDGER-UPDATE.md`) against `origin/main` `14c5440fc7df6bb4c2d53e52809e6e1fac3ef147`: all **4,221 refs** and **234 dirty worktrees** accounted for; **1,443 unique changes**; **16 CANDIDATE groups** (19 rows).

| Class | Unique changes | Refs | Dirty worktrees |
|---|---:|---:|---:|
| CANDIDATE | 19 | 51 | 5 |
| UNSURE | 8 | 9 | 3 |
| OPEN_PR | 0 | 0 | 0 |
| DRAFT_NEEDS_FOUNDATION | 25 | 28 | 4 |
| NEEDS_RUNTIME | 46 | 118 | 7 |
| SUPERSEDED | 907 | 1,422 | 87 |
| OBSOLETE_POLICY | 7 | 12 | 0 |
| NOISE | 314 | 2,342 | 114 |
| ON_MAIN | 117 | 239 | 14 |
| **Total** | **1,443** | **4,221** | **234** |

NOISE breakdown: 183 line-ending-only, 71 benchmark/model-comparison scratch, 56 evidence/receipt/log/generated/private path, 4 generated Dependabot tag bump. Ledger update: 23 rows (115 refs for PR #1618; 1 ref + 1 worktree for PR #1706) moved `OPEN_PR -> ON_MAIN` after those PRs merged; totals unchanged and no `OPEN_PR` rows remain.

## Recovery / restore procedure (summary)

Full procedure: `docs/runbooks/LOCAL_DRIFT.md` section “Recovery and restore from the private archive”.

1. Keep the private archive outside the repository; never commit, push or copy raw manifest paths/worktree contents into public evidence. Fetch `origin` first.
2. Restore bundled refs under a separate namespace: `git fetch <private-bundle> 'refs/*:refs/restored/*'`, then inspect `refs/restored/*` or create a normal branch from the chosen restored tip.
3. Restore a dirty worktree by creating a fresh worktree from the relevant base/commit, checking and applying `staged.patch` / `unstaged.patch` (`git apply --check`, then `git apply`; `--index` for staged changes), copying `untracked/` into matching relative paths, and regenerating ignored content from `ignored-list.txt`.
4. A retired branch tip was audited merged into `origin/main`; recover it from `origin/main` history or from `refs/restored/*` in the bundle. Do not force-push or rewrite `main`.
5. Verify with read-only `python -m tools.maintenance.local_drift report --no-fetch` and compare against the private manifest before retiring the archive or any recovery copy.

## Honest evidence status: independently evidenced vs reported

Independently evidenced from the local artifacts and repository read here:

- All before/after totals, classifications, dry-run keep counts/combinations, 183 removals, 178 branch deletions, 5 detached worktrees, 12 new after worktrees, 1 state transition, preserved counts, artifact hashes/line counts, archive/triage class totals, merged PR merge commits/dates, tool/runbook/test contents, and the read-only canonical checkout observation.
- The earlier closure audit called **183 / 178** coordinator-reported because it found no saved receipt; `cleanup/removal-log.jsonl` and the before/after reports read here now independently evidence those counts.

Reported / not independently proven here:

- Literal command lines/flags are not in `removal-log.jsonl`; “without `--force`” and `git branch -d` are the documented task/runbook method, while the artifact records Orca outcomes (`branchDeleted=false`) plus separate merged-audited branch deletions (`returncode=0`, `outcome=deleted`).
- The reason the 184th dry-run candidate was retained is not recorded (it stayed `clean` in the after snapshot).
- `tests/unit/test_local_drift.py` rerun was **NOT_RUN** in this worker session: the Windows sandbox denied pytest temporary-directory access (`WinError 5` during fixture setup for all 22 tests, not test failures). PR #1709 reports 22 passed on merged main.
- The older `drift-before.out` number quoted in the closure audit (1,470 worktrees / 651 with local work / 640 stale) predates PR #1709's ignored-only label change and the newer `cleanup/report-before.txt`; this record uses `cleanup/report-before.txt` as authoritative.
- Prior Dec 6 independent review findings and historical issue comments were not re-audited.

## Clean main and privacy review

- Read-only observation `2026-12-19T00:37Z`: canonical maintainer checkout clean (0 porcelain changes), `main` at `f3fa54cfa8e39f68a136870a3b2752478908b8c8`, 107 commits behind `origin/main`; assigned evidence worktree clean at `a8531c173ead0e06b025b5cc72a9ce239e3b792f`.
- Privacy review: no raw local paths, user names, tokens/credentials, sensitive branch names, worktree contents, or per-item manifest paths are present; only counts, reason categories, relative artifact names, content hashes and public commit/repository references.

## What remains before closure

- Independent non-author review of this draft evidence PR on its exact head and owner verification of the private per-item preserved/blocked list and archive.
- Re-observe canonical `main` clean at closure time (it was clean but behind `origin/main` here).
- Integration owner decides closure; this PR uses `Refs #526` only and makes no merge or issue-closure action.
