"""Synthetic-repo tests for tools.maintenance.local_drift. Never touches the real checkout."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tools.maintenance import local_drift


def _git(cwd: Path, *args: str) -> str:
    command = ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
               '-c', 'commit.gpgsign=false', '-c', 'core.autocrlf=false', *args]
    return subprocess.run(command, cwd=cwd, check=True, capture_output=True, text=True).stdout


def _commit(repo: Path, name: str, text: str = 'x\n') -> None:
    (repo / name).write_text(text, encoding='utf-8')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '-m', f'add {name}')


@pytest.fixture
def env(tmp_path: Path):
    origin = tmp_path / 'origin.git'
    _git(tmp_path, 'init', '-q', '--bare', '-b', 'main', str(origin))
    main = tmp_path / 'main'
    _git(tmp_path, 'init', '-q', '-b', 'main', str(main))
    _commit(main, 'README.md', 'base\n')
    (main / '.gitignore').write_text('cache/\n', encoding='utf-8')
    _git(main, 'add', '-A')
    _git(main, 'commit', '-q', '-m', 'gitignore')
    _git(main, 'remote', 'add', 'origin', str(origin))
    _git(main, 'push', '-q', '-u', 'origin', 'main')
    return tmp_path, main


def _worktree(main: Path, name: str, branch: str) -> Path:
    path = main.parent / name
    _git(main, 'worktree', 'add', '-q', '-b', branch, str(path))
    return path


def _worktree_paths(main: Path) -> set[str]:
    return {str(wt.path.resolve()) for wt in local_drift.list_worktrees(main)}


def _cleanup(main: Path, current: Path, apply: bool) -> int:
    args = ['cleanup-merged'] + (['--apply'] if apply else [])
    return local_drift.main(args, cwd=current)


def _branch_exists(main: Path, branch: str) -> bool:
    return bool(_git(main, 'branch', '--list', branch).strip())


def test_clean_merged_worktree_is_removed_with_its_branch(env):
    _, main = env
    path = _worktree(main, 'wt-merged', 'feat-merged')
    assert _cleanup(main, main, apply=False) == 0
    assert path.exists()  # dry run never removes
    assert _cleanup(main, main, apply=True) == 0
    assert not path.exists()
    assert str(path.resolve()) not in _worktree_paths(main)
    assert not _branch_exists(main, 'feat-merged')


def test_ignored_files_do_not_block_removal(env):
    _, main = env
    path = _worktree(main, 'wt-ignored', 'feat-ignored')
    (path / 'cache').mkdir()
    (path / 'cache' / 'blob.bin').write_bytes(b'\x00\x01')
    assert _cleanup(main, main, apply=True) == 0
    assert not path.exists()
    assert not _branch_exists(main, 'feat-ignored')


def test_tracked_change_is_never_removed_even_with_apply(env):
    _, main = env
    path = _worktree(main, 'wt-dirty', 'feat-dirty')
    (path / 'README.md').write_text('edited\n', encoding='utf-8')
    plans = local_drift.plan_cleanup(main, main)
    plan = next(p for p in plans if p['branch'] == 'feat-dirty')
    assert not plan['qualifies']
    assert any('tracked changes' in reason for reason in plan['reasons'])
    assert _cleanup(main, main, apply=True) == 0
    assert path.exists()
    assert (path / 'README.md').read_text(encoding='utf-8') == 'edited\n'
    assert _branch_exists(main, 'feat-dirty')


def test_untracked_file_is_never_removed_even_with_apply(env):
    _, main = env
    path = _worktree(main, 'wt-untracked', 'feat-untracked')
    (path / 'notes.txt').write_text('private\n', encoding='utf-8')
    assert _cleanup(main, main, apply=True) == 0
    assert path.exists()
    assert (path / 'notes.txt').read_text(encoding='utf-8') == 'private\n'
    assert _branch_exists(main, 'feat-untracked')


def test_ahead_commit_is_never_removed_even_with_apply(env):
    _, main = env
    path = _worktree(main, 'wt-ahead', 'feat-ahead')
    _commit(path, 'new.txt', 'unpushed\n')
    assert _cleanup(main, main, apply=True) == 0
    assert path.exists()
    assert _branch_exists(main, 'feat-ahead')
    plan = next(p for p in local_drift.plan_cleanup(main, main) if p['branch'] == 'feat-ahead')
    assert any('not reachable' in reason for reason in plan['reasons'])


def test_pushed_but_unmerged_commit_counts_as_published_yet_is_kept(env):
    _, main = env
    path = _worktree(main, 'wt-pushed', 'feat-pushed')
    _commit(path, 'pushed.txt', 'on a remote branch\n')
    _git(path, 'push', '-q', 'origin', 'feat-pushed')
    _git(main, 'fetch', '-q', 'origin')
    report = local_drift.build_report(main, now=_now(), threshold_hours=12)
    row = next(r for r in report['worktrees'] if r['branch'] == 'feat-pushed')
    assert row['unpublished_commits'] == 0
    assert _cleanup(main, main, apply=True) == 0
    assert path.exists()  # not merged into origin/main, so it stays
    assert _branch_exists(main, 'feat-pushed')


def test_main_checkout_is_never_removed(env):
    _, main = env
    _commit(main, 'other.txt')  # main checkout is on its own tip, still listed first
    assert _cleanup(main, main, apply=True) == 0
    assert main.is_dir()
    plans = local_drift.plan_cleanup(main, main)
    assert plans[0]['path'] == str(main)
    assert not plans[0]['qualifies']
    assert 'main checkout' in plans[0]['reasons']


def test_current_directory_worktree_is_excluded(env):
    _, main = env
    path = _worktree(main, 'wt-here', 'feat-here')
    assert _cleanup(main, path, apply=True) == 0
    assert path.exists()
    plan = next(p for p in local_drift.plan_cleanup(main, path) if p['branch'] == 'feat-here')
    assert 'current directory' in plan['reasons']


def test_report_shows_unpublished_branch_and_threshold_exit_codes(env):
    _, main = env
    _git(main, 'branch', 'local-only')
    _git(main, 'checkout', '-q', 'local-only')
    _commit(main, 'local.txt')
    _git(main, 'checkout', '-q', 'main')
    commit_time = int(_git(main, 'log', '-1', '--format=%ct', 'refs/heads/local-only').strip())
    old = commit_time + 13 * 3600
    assert local_drift.main(['report', '--older-than-hours', '12'], cwd=main, now=old) == 1
    fresh = commit_time + 3600
    assert local_drift.main(['report', '--older-than-hours', '12'], cwd=main, now=fresh) == 0


def test_report_json_contains_counts_and_no_file_contents(env, capsys):
    _, main = env
    path = _worktree(main, 'wt-json', 'feat-json')
    (path / 'README.md').write_text('SECRET-BODY-TEXT\n', encoding='utf-8')
    (path / 'loose.txt').write_text('SECRET-BODY-TEXT\n', encoding='utf-8')
    code = local_drift.main(['report', '--json'], cwd=main, now=_now())
    output = capsys.readouterr().out
    data = json.loads(output)
    assert 'SECRET-BODY-TEXT' not in output
    assert code == 0
    row = next(r for r in data['worktrees'] if r['branch'] == 'feat-json')
    assert row['tracked_changes'] == 1
    assert row['untracked_files'] == 1
    assert row['has_local_work'] is True
    assert data['summary']['linked_and_main_worktrees'] == 2


def test_report_fails_closed_without_origin_main(tmp_path):
    repo = tmp_path / 'lonely'
    _git(tmp_path, 'init', '-q', '-b', 'main', str(repo))
    _commit(repo, 'a.txt')
    assert local_drift.main(['report'], cwd=repo) == 2


def _now() -> float:
    import time

    return time.time()
