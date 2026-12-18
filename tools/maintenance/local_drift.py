"""Report local work that is not on GitHub, and remove worktrees whose work is merged.

report: read-only apart from one verified-origin refresh. Runs `git fetch --prune origin` first
(only origin is pruned; other remotes are never fetched or pruned) unless --no-fetch is given.
Without a successful fetch the result is an UNVERIFIED snapshot.
cleanup-merged: dry run unless --apply. Removes only clean linked worktrees whose HEAD is
reachable from origin/main and that hold no ignored content, and deletes their branch only
when it is merged into origin/main (git branch -d, never -D). Each planned worktree's identity
(path, branch, HEAD and .git marker) is compared again immediately before removal; a changed
or replaced worktree is refused even if it has become eligible. A failed inventory fails
closed. Never touches refs/orca/*, stashes, the main checkout, the current directory, or any
dirty worktree. Never prints file contents.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

BASE_REF = 'origin/main'
DEFAULT_THRESHOLD_HOURS = 12.0


class GitError(RuntimeError):
    pass


def _run(repo: Path, args: list[str], ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    command = ['git', '--no-optional-locks', '-C', str(repo), *args]
    proc = subprocess.run(command, capture_output=True, text=True, encoding='utf-8',
                          errors='replace', timeout=300)
    if proc.returncode not in ok:
        raise GitError(f"git {' '.join(args[:2])} failed in {repo}: {proc.stderr.strip()[:300]}")
    return proc


@dataclass
class Worktree:
    path: Path
    head: str | None
    branch: str | None
    main: bool
    bare: bool
    locked: bool
    prunable: bool

    @property
    def present(self) -> bool:
        return not self.prunable and self.path.is_dir()


def list_worktrees(repo: Path) -> list[Worktree]:
    out = _run(repo, ['worktree', 'list', '--porcelain']).stdout
    blocks: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in out.splitlines():
        if not line:
            if current:
                blocks.append(current)
                current = {}
            continue
        key, _, value = line.partition(' ')
        current[key] = value
    if current:
        blocks.append(current)
    worktrees = []
    for index, block in enumerate(blocks):
        branch = block.get('branch')
        if branch and branch.startswith('refs/heads/'):
            branch = branch[len('refs/heads/'):]
        worktrees.append(Worktree(
            path=Path(block['worktree']), head=block.get('HEAD') or None, branch=branch or None,
            main=index == 0, bare='bare' in block, locked='locked' in block,
            prunable='prunable' in block,
        ))
    return worktrees


def _require_base(repo: Path) -> None:
    if _run(repo, ['rev-parse', '--verify', '--quiet', BASE_REF], ok=(0, 1)).returncode:
        raise GitError(f'{BASE_REF} is not available; fetch the repository before running this tool')


def verify_origin(repo: Path, *, skip_fetch: bool) -> dict:
    """Refresh origin with fetch --prune so deleted upstream branches stop hiding unpublished work.

    Only the origin remote is pruned. The writes are refs/remotes/origin/* and FETCH_HEAD.
    A failed or skipped fetch yields an UNVERIFIED snapshot: results are warned about, and
    cleanup-merged refuses to apply.
    """
    if skip_fetch:
        return {'authoritative': False, 'status': 'skipped by --no-fetch'}
    try:
        _run(repo, ['fetch', '--prune', '--no-tags', '--quiet', 'origin'])
    except GitError as error:
        return {'authoritative': False, 'status': f'fetch --prune failed: {str(error)[:300]}'}
    return {'authoritative': True, 'status': 'fetch --prune origin succeeded'}


def _unpublished_timestamps(repo: Path, commit: str) -> list[int]:
    """Commit times of commits reachable from commit but on neither origin/main nor any remote ref."""
    out = _run(repo, ['log', '--format=%ct', commit, '--not', BASE_REF, '--remotes']).stdout
    return [int(value) for value in out.split()]


def _dirty(path: Path, include_ignored: bool = False) -> tuple[list[str], list[str], list[str]]:
    """Return (tracked change paths, untracked non-ignored paths, ignored paths).

    Paths are used internally only and are never printed. Ignored entries are listed only when
    include_ignored is set; ignored directories are reported collapsed, so any ignored content
    shows up as at least one entry.
    """
    args = ['status', '--porcelain=v1', '-z', '--untracked-files=all']
    if include_ignored:
        args.append('--ignored=traditional')
    out = _run(path, args).stdout
    tracked: list[str] = []
    untracked: list[str] = []
    ignored: list[str] = []
    entries = out.split('\0')
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        code, rel = entry[:2], entry[3:]
        if 'R' in code or 'C' in code:
            index += 1  # the next NUL-separated entry is the rename source
        if code == '!!':
            ignored.append(rel)
        elif code == '??':
            untracked.append(rel)
        else:
            tracked.append(rel)
    return tracked, untracked, ignored


def _mtimes(root: Path, rels: list[str]) -> list[float]:
    values = []
    for rel in rels:
        try:
            values.append(os.stat(root / rel).st_mtime)
        except OSError:
            continue  # deleted or unreadable: no usable timestamp
    return values


def _age_hours(now: float, newest: float | None) -> float | None:
    return None if newest is None else round((now - newest) / 3600, 2)


def _identity(wt: Worktree) -> dict:
    """Fingerprint a worktree so a planned removal can be refused if it changed or was replaced."""
    try:
        stat = os.stat(wt.path / '.git')
        marker: list | None = [stat.st_dev, stat.st_ino, stat.st_mtime_ns]
    except OSError:
        marker = None
    return {'path': _key(wt.path), 'branch': wt.branch, 'head': wt.head, 'git_marker': marker}


def _worktree_row(repo: Path, wt: Worktree, now: float, threshold: float) -> dict:
    row = {
        'path': str(wt.path),
        'branch': wt.branch,
        'head': wt.head[:12] if wt.head else None,
        'main_checkout': wt.main,
        'present': wt.present,
        'tracked_changes': None,
        'untracked_files': None,
        'ignored_entries': None,
        'unpublished_commits': 0,
        'newest_change_age_hours': None,
        'has_local_work': False,
        'inventory_error': None,
        'stale': False,
    }
    try:
        unpublished = _unpublished_timestamps(repo, wt.head) if wt.head else []
        mtimes: list[float] = []
        tracked_count = untracked_count = ignored_count = None
        if wt.present:
            tracked, untracked, ignored = _dirty(wt.path, include_ignored=True)
            tracked_count, untracked_count, ignored_count = len(tracked), len(untracked), len(ignored)
            mtimes = _mtimes(wt.path, tracked + untracked)
    except GitError as error:
        # Fail closed: an inventory we cannot read is flagged as stale, never as clean.
        row.update(inventory_error=str(error)[:300], stale=True)
        return row
    # Ignored content is preserved by cleanup, so it makes a worktree non-clean (local), but it
    # does not by itself make the worktree stale: staleness concerns unpublished tracked work.
    has_unpublished = bool((tracked_count or 0) + (untracked_count or 0) + len(unpublished))
    newest = max(unpublished + mtimes, default=None)
    age = _age_hours(now, newest)
    row.update(
        tracked_changes=tracked_count,
        untracked_files=untracked_count,
        ignored_entries=ignored_count,
        unpublished_commits=len(unpublished),
        newest_change_age_hours=age,
        has_local_work=has_unpublished or bool(ignored_count),
        stale=bool(has_unpublished and (age is None or age > threshold)),
    )
    return row


def _local_branches(repo: Path) -> list[str]:
    out = _run(repo, ['for-each-ref', '--format=%(refname)', 'refs/heads/']).stdout
    return [line[len('refs/heads/'):] for line in out.splitlines() if line.startswith('refs/heads/')]


def build_report(repo: Path, *, now: float, threshold_hours: float, verification: dict) -> dict:
    _require_base(repo)
    worktrees = [_worktree_row(repo, wt, now, threshold_hours) for wt in list_worktrees(repo)]
    branches = []
    for name in _local_branches(repo):
        timestamps = _unpublished_timestamps(repo, f'refs/heads/{name}')
        if not timestamps:
            continue
        age = _age_hours(now, max(timestamps))
        branches.append({
            'branch': name,
            'unpublished_commits': len(timestamps),
            'newest_change_age_hours': age,
            'stale': age is None or age > threshold_hours,
        })
    summary = {
        'linked_and_main_worktrees': len(worktrees),
        'worktrees_with_local_work': sum(row['has_local_work'] for row in worktrees),
        'worktrees_stale': sum(row['stale'] for row in worktrees),
        'worktrees_inventory_errors': sum(row['inventory_error'] is not None for row in worktrees),
        'branches_with_unpublished_commits': len(branches),
        'branches_stale': sum(row['stale'] for row in branches),
    }
    return {
        'base_ref': BASE_REF,
        'verification': verification,
        'threshold_hours': threshold_hours,
        'worktrees': worktrees,
        'branches': branches,
        'summary': summary,
        'stale': summary['worktrees_stale'] > 0 or summary['branches_stale'] > 0,
    }


def _fmt_age(age: float | None) -> str:
    return 'unknown' if age is None else f'{age:.1f}h'


def _warning(verification: dict) -> list[str]:
    if verification['authoritative']:
        return []
    return [f"WARNING: UNVERIFIED snapshot ({verification['status']}). Unpublished work may be "
            'hidden by stale remote-tracking refs; do not rely on this result for cleanup.']


def render_report_text(report: dict) -> str:
    lines = _warning(report['verification']) + [
        f"Local drift report (threshold {report['threshold_hours']:g}h, "
        f"base {report['base_ref']}, origin {report['verification']['status']})", '', 'Worktrees:']
    for row in report['worktrees']:
        role = ' (main checkout)' if row['main_checkout'] else ''
        if row['inventory_error']:
            lines.append(f"  [STALE] {row['path']}{role} inventory failed (fail closed)")
            continue
        flag = 'STALE' if row['stale'] else ('local' if row['has_local_work'] else 'clean')
        if not row['present']:
            state = 'directory missing'
        else:
            state = (f"tracked={row['tracked_changes']} untracked={row['untracked_files']} "
                     f"ignored={row['ignored_entries']}")
        lines.append(f"  [{flag}] {row['path']}{role} branch={row['branch'] or 'detached'} "
                     f"{state} unpublished_commits={row['unpublished_commits']} "
                     f"newest_change={_fmt_age(row['newest_change_age_hours'])}")
    lines += ['', 'Local branches with commits on no remote:']
    if not report['branches']:
        lines.append('  none')
    for row in report['branches']:
        flag = 'STALE' if row['stale'] else 'local'
        lines.append(f"  [{flag}] {row['branch']} unpublished_commits={row['unpublished_commits']} "
                     f"newest_change={_fmt_age(row['newest_change_age_hours'])}")
    summary = report['summary']
    lines += ['', f"Summary: {summary['linked_and_main_worktrees']} worktrees, "
              f"{summary['worktrees_with_local_work']} with local work, "
              f"{summary['worktrees_stale']} stale (older than threshold or unreadable); "
              f"{summary['branches_with_unpublished_commits']} branches with unpublished commits, "
              f"{summary['branches_stale']} older than threshold."]
    return '\n'.join(lines)


def _key(path: Path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def _contains(outer: Path, inner: Path) -> bool:
    outer_key, inner_key = _key(outer), _key(inner)
    try:
        return os.path.commonpath([outer_key, inner_key]) == outer_key
    except ValueError:  # different drives
        return False


def _assess(repo: Path, wt: Worktree, current_dir: Path) -> dict:
    reasons: list[str] = []
    if wt.main:
        reasons.append('main checkout')
    if wt.bare:
        reasons.append('bare repository')
    if wt.locked:
        reasons.append('locked worktree')
    if not wt.present:
        reasons.append('directory missing')
    if _contains(wt.path, current_dir):
        reasons.append('current directory')
    delete_branch = False
    try:
        if wt.head is None:
            reasons.append('no HEAD')
        elif _run(repo, ['merge-base', '--is-ancestor', wt.head, BASE_REF], ok=(0, 1)).returncode:
            reasons.append(f'HEAD not reachable from {BASE_REF}')
        if wt.present and not wt.main:
            tracked, untracked, ignored = _dirty(wt.path, include_ignored=True)
            if tracked:
                reasons.append(f'{len(tracked)} tracked changes')
            if untracked:
                reasons.append(f'{len(untracked)} untracked files')
            if ignored:
                reasons.append(f'{len(ignored)} ignored entries (kept: ignored content is preserved)')
        if wt.branch and not reasons:
            delete_branch = _run(repo, ['merge-base', '--is-ancestor', f'refs/heads/{wt.branch}', BASE_REF],
                                 ok=(0, 1)).returncode == 0
    except GitError as error:
        reasons.append(f'inventory failed (fail closed): {str(error)[:200]}')
        delete_branch = False
    return {
        'path': str(wt.path), 'branch': wt.branch, 'identity': _identity(wt),
        'qualifies': not reasons, 'reasons': reasons, 'delete_branch': delete_branch,
    }


def plan_cleanup(repo: Path, current_dir: Path) -> list[dict]:
    _require_base(repo)
    return [_assess(repo, wt, current_dir) for wt in list_worktrees(repo)]


def apply_cleanup(repo: Path, current_dir: Path, plans: list[dict]) -> tuple[list[str], int]:
    """Remove only worktrees that qualified in plans and are still identical to their plan.

    Worktrees that were not eligible in the plan are never removed, even if they became eligible
    later. A replaced, renamed or moved-HEAD worktree at a planned path is refused.
    """
    lines: list[str] = []
    failures = 0
    fresh = {_key(wt.path): wt for wt in list_worktrees(repo)}
    for plan in plans:
        if not plan['qualifies']:
            continue
        wt = fresh.get(_key(Path(plan['path'])))
        if wt is None:
            lines.append(f"  skipped {plan['path']}: no longer a worktree")
            continue
        check = _assess(repo, wt, current_dir)  # re-check immediately before removal
        if check['identity'] != plan['identity']:
            lines.append(f"  skipped {plan['path']}: identity changed since plan "
                         '(branch, HEAD or worktree replaced)')
            continue
        if not check['qualifies']:
            lines.append(f"  skipped {plan['path']}: changed since plan ({'; '.join(check['reasons'])})")
            continue
        try:
            _run(repo, ['worktree', 'remove', str(wt.path)])
            lines.append(f"  removed worktree {wt.path}")
        except GitError as error:
            failures += 1
            lines.append(f"  FAILED to remove {wt.path}: {error}")
            continue
        if check['delete_branch']:
            try:
                _run(repo, ['branch', '-d', wt.branch])
                lines.append(f"  deleted merged branch {wt.branch}")
            except GitError as error:
                failures += 1
                lines.append(f"  FAILED to delete branch {wt.branch}: {error}")
    return lines, failures


def render_cleanup_text(plans: list[dict], *, apply: bool, verification: dict) -> str:
    header = 'Merged-worktree cleanup (' + ('APPLY' if apply else 'dry run; pass --apply to remove') + ')'
    lines = _warning(verification) + [header]
    for plan in plans:
        if plan['qualifies']:
            action = 'would remove' if not apply else 'candidate'
            branch = f" and branch {plan['branch']}" if plan['delete_branch'] else ''
            lines.append(f"  {action}: {plan['path']}{branch}")
        else:
            lines.append(f"  keep: {plan['path']} ({'; '.join(plan['reasons'])})")
    if not plans:
        lines.append('  no worktrees')
    return '\n'.join(lines)


def main(argv: list[str] | None = None, *, cwd: Path | None = None, now: float | None = None) -> int:
    parser = argparse.ArgumentParser(prog='python -m tools.maintenance.local_drift')
    sub = parser.add_subparsers(dest='command', required=True)
    report = sub.add_parser('report', help='read-only drift report')
    report.add_argument('--older-than-hours', type=float, default=DEFAULT_THRESHOLD_HOURS)
    report.add_argument('--json', action='store_true', help='print machine-readable JSON')
    report.add_argument('--no-fetch', action='store_true',
                        help='skip fetch --prune; the result is an UNVERIFIED snapshot')
    cleanup = sub.add_parser('cleanup-merged', help='remove clean worktrees merged into origin/main')
    cleanup.add_argument('--apply', action='store_true', help='actually remove (default: dry run)')
    cleanup.add_argument('--no-fetch', action='store_true',
                         help='skip fetch --prune; apply is refused on an unverified snapshot')
    args = parser.parse_args(argv)

    repo = Path(cwd) if cwd is not None else Path.cwd()
    current_time = time.time() if now is None else now
    try:
        verification = verify_origin(repo, skip_fetch=args.no_fetch)
        if args.command == 'report':
            data = build_report(repo, now=current_time, threshold_hours=args.older_than_hours,
                                verification=verification)
            print(json.dumps(data, indent=2) if args.json else render_report_text(data))
            return 1 if data['stale'] else 0
        if args.apply and not verification['authoritative']:
            print(f"REFUSED: cleanup --apply needs a verified origin ({verification['status']}).",
                  file=sys.stderr)
            return 2
        plans = plan_cleanup(repo, repo)
        print(render_cleanup_text(plans, apply=args.apply, verification=verification))
        if not args.apply:
            return 0
        lines, failures = apply_cleanup(repo, repo, plans)
        print('\n'.join(lines) if lines else '  nothing to remove')
        return 1 if failures else 0
    except GitError as error:
        print(f'error: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
