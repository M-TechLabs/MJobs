"""Create isolated worktrees, run local review, and open draft PRs safely.

The helper never force-pushes, never changes repository settings, refuses a
dirty checkout/base, and opens draft PRs by default using ``gh pr create``.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Callable, Sequence, TextIO

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.dev import prepush as prepush_module  # noqa: E402
from tools.verification.commit_provenance import validate as validate_provenance  # noqa: E402

DEFAULT_BASE = "origin/main"
DEFAULT_PR_BASE = "main"
ENV_WORKTREE_ROOT = "MJOBS_WORKTREE_ROOT"
CLOSING_ISSUE = re.compile(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#\d+\b")
BRANCH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
CONFLICT_MARKER = re.compile(r"^(<<<<<<< |=======|>>>>>>> )")


class HelperError(RuntimeError):
    """A safe-refusal or command failure with a user-facing message."""


Runner = Callable[[Sequence[str], Path, float], subprocess.CompletedProcess[str]]


def _resolve_argv(argv: Sequence[str]) -> list[str]:
    if not argv:
        return []
    executable = shutil.which(argv[0])
    return [executable or argv[0], *argv[1:]]


def default_runner(
    argv: Sequence[str],
    cwd: Path,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            _resolve_argv(argv),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(list(argv), 127, "", f"command not found: {argv[0]}")


def _run(
    argv: Sequence[str],
    cwd: Path,
    *,
    runner: Runner | None = None,
    timeout: float = 120,
) -> subprocess.CompletedProcess[str]:
    active = runner or default_runner
    try:
        return active(argv, cwd, timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(list(argv), 124, "", f"timed out after {timeout:.0f}s")
    except OSError as exc:
        return subprocess.CompletedProcess(list(argv), 127, "", str(exc))


def discover_repo(start: Path, *, runner: Runner | None = None) -> Path:
    result = _run(
        ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
        start,
        runner=runner,
        timeout=30,
    )
    root = result.stdout.strip()
    if result.returncode != 0 or not root:
        detail = result.stderr.strip()[:200] or "not a Git worktree"
        raise HelperError(f"cannot find repository root: {detail}")
    return Path(root).resolve()


def _dirty_entries(repo: Path, *, runner: Runner | None = None) -> list[str]:
    result = _run(
        ["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=all"],
        repo,
        runner=runner,
        timeout=30,
    )
    if result.returncode != 0:
        raise HelperError(f"git status failed: {result.stderr.strip()[:200]}")
    return [line for line in result.stdout.splitlines() if line.strip()]


def _refuse_dirty(repo: Path, *, runner: Runner | None = None, label: str = "working tree") -> None:
    dirty = _dirty_entries(repo, runner=runner)
    if dirty:
        sample = ", ".join(line[3:] if len(line) > 3 else line for line in dirty[:5])
        more = f" (+{len(dirty) - 5} more)" if len(dirty) > 5 else ""
        raise HelperError(
            f"refusing dirty {label}: {len(dirty)} uncommitted/untracked path(s): {sample}{more}"
        )


def sanitize_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", name.strip().lower()).strip("-")
    if not slug:
        raise HelperError("task name must contain at least one letter or digit")
    slug = slug[:48].rstrip("-")
    if not slug:
        raise HelperError("task name must contain at least one letter or digit")
    return slug


def _validate_branch(branch: str, base: str) -> str:
    if (
        not BRANCH_NAME.fullmatch(branch)
        or ".." in branch
        or "//" in branch
        or branch.endswith(("/", ".lock"))
        or branch in {"main", "master", base}
    ):
        raise HelperError(f"invalid or protected branch name: {branch}")
    return branch


def _branch_exists(repo: Path, branch: str, *, runner: Runner | None = None) -> bool:
    for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        result = _run(
            ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", ref],
            repo,
            runner=runner,
            timeout=15,
        )
        if result.returncode == 0:
            return True
    return False


def _resolve_base(repo: Path, base: str, *, runner: Runner | None = None) -> str:
    result = _run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"],
        repo,
        runner=runner,
        timeout=30,
    )
    commit = result.stdout.strip()
    if result.returncode != 0 or not commit:
        raise HelperError(f"base ref '{base}' is unavailable; fetch it or pass --base")
    return commit


def create_worktree(
    name: str,
    *,
    repo: Path | None = None,
    root: Path | None = None,
    base: str = DEFAULT_BASE,
    branch: str | None = None,
    fetch: bool = True,
    runner: Runner | None = None,
    out: TextIO | None = None,
) -> Path:
    out = out or sys.stdout
    start = Path(repo or Path.cwd()).resolve()
    repo_root = discover_repo(start, runner=runner)
    _refuse_dirty(repo_root, runner=runner, label="base checkout")
    slug = sanitize_name(name)
    branch_base = _validate_branch(branch or f"mworker/{slug}", base)
    if fetch and base.startswith("origin/"):
        remote_branch = base.split("/", 1)[1]
        fetched = _run(
            ["git", "-C", str(repo_root), "fetch", "--no-tags", "origin", remote_branch],
            repo_root,
            runner=runner,
            timeout=120,
        )
        if fetched.returncode != 0:
            detail = fetched.stderr.strip()[:240] or "git fetch failed"
            raise HelperError(f"git fetch failed (use --no-fetch for offline/local bases): {detail}")
    base_sha = _resolve_base(repo_root, base, runner=runner)
    if root is None:
        configured = os.environ.get(ENV_WORKTREE_ROOT)
        root = Path(configured) if configured else repo_root / ".worktrees"
    root = root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)

    target_path: Path | None = None
    target_branch: str | None = None
    for index in range(1, 100):
        suffix = "" if index == 1 else f"-{index}"
        candidate_path = (root / f"{slug}{suffix}").resolve()
        candidate_branch = f"{branch_base}{suffix}"
        if candidate_path.exists():
            continue
        if _branch_exists(repo_root, candidate_branch, runner=runner):
            continue
        target_path = candidate_path
        target_branch = candidate_branch
        break
    if target_path is None or target_branch is None:
        raise HelperError("could not allocate a unique worktree path and branch")
    if not target_path.is_relative_to(root):
        raise HelperError("refusing worktree path outside configured root")
    added = _run(
        [
            "git",
            "-C",
            str(repo_root),
            "worktree",
            "add",
            "--no-track",
            "-b",
            target_branch,
            str(target_path),
            base_sha,
        ],
        repo_root,
        runner=runner,
        timeout=180,
    )
    if added.returncode != 0:
        detail = added.stderr.strip()[:300] or "git worktree add failed"
        raise HelperError(f"git worktree add failed: {detail}")
    print(f"worktree: {target_path}", file=out)
    print(f"branch: {target_branch}", file=out)
    print(f"base: {base} ({base_sha})", file=out)
    print(f"next: cd {target_path}", file=out)
    return target_path


def _conflict_markers(root: Path, changed_paths: Sequence[str]) -> list[str]:
    hits: list[str] = []
    for raw in changed_paths:
        path = raw.replace("\\", "/")
        if path.startswith("docs/evidence/"):
            continue
        candidate = root / path
        try:
            if not candidate.is_file() or candidate.is_symlink():
                continue
            text = candidate.read_text("utf-8", errors="replace")
        except OSError:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if CONFLICT_MARKER.match(line):
                hits.append(f"{path}:{number}")
                break
    return hits


def review_worktree(
    *,
    repo: Path | None = None,
    base: str = DEFAULT_BASE,
    skip_web: bool = False,
    budget_seconds: int = prepush_module.DEFAULT_BUDGET_SECONDS,
    runner: Runner | None = None,
    prepush_runner: Runner | None = None,
    out: TextIO | None = None,
) -> int:
    out = out or sys.stdout
    start = Path(repo or Path.cwd()).resolve()
    repo_root = discover_repo(start, runner=runner)
    print("MJobs local review: prepush first", file=out)
    prepush_code = prepush_module.run_prepush(
        root=repo_root,
        base=base,
        skip_web=skip_web,
        dry_run=False,
        budget_seconds=budget_seconds,
        runner=prepush_runner,
        out=out,
    )
    if prepush_code != 0:
        print("REVIEW: FAIL - prepush failed", file=out)
        return 1

    try:
        _resolve_base(repo_root, base, runner=runner)
        commits_result = _run(
            ["git", "-C", str(repo_root), "rev-list", f"{base}..HEAD"],
            repo_root,
            runner=runner,
            timeout=30,
        )
        if commits_result.returncode != 0:
            raise HelperError(f"git rev-list failed: {commits_result.stderr.strip()[:200]}")
        commits = [line.strip() for line in commits_result.stdout.splitlines() if line.strip()]
        log_result = _run(
            ["git", "-C", str(repo_root), "log", "--oneline", "-10", f"{base}..HEAD"],
            repo_root,
            runner=runner,
            timeout=30,
        )
        stat_result = _run(
            ["git", "-C", str(repo_root), "diff", "--stat", f"{base}...HEAD"],
            repo_root,
            runner=runner,
            timeout=60,
        )
        changed = prepush_module.collect_changed_paths(repo_root, base)
        dirty = _dirty_entries(repo_root, runner=runner)
    except (HelperError, prepush_module.PrepushError) as exc:
        print(f"REVIEW: FAIL - {exc}", file=out)
        return 1

    failed = False
    print("Local review packet", file=out)
    print(f"base: {base}", file=out)
    print(f"commits: {len(commits)}", file=out)
    if log_result.stdout.strip():
        print("commit log:", file=out)
        for line in log_result.stdout.strip().splitlines():
            print(f"  {line}", file=out)
    print(f"changed paths: {len(changed)}", file=out)
    if stat_result.stdout.strip():
        print("diffstat:", file=out)
        for line in stat_result.stdout.strip().splitlines():
            print(f"  {line}", file=out)
    if dirty:
        print(f"working tree: dirty ({len(dirty)} path(s)); commit before opening a PR", file=out)
    else:
        print("working tree: clean", file=out)

    conflicts = _conflict_markers(repo_root, changed)
    if conflicts:
        failed = True
        print("conflict markers: FAIL - " + ", ".join(conflicts[:10]), file=out)
    else:
        print("conflict markers: PASS", file=out)

    if not commits:
        print("provenance: SKIP - no commits ahead of base", file=out)
    else:
        for commit in commits:
            try:
                ok, message = validate_provenance(repo_root, commit)
            except (OSError, RuntimeError, ValueError) as exc:
                ok, message = False, f"FAIL: provenance check error: {exc}"
            print(f"provenance {commit[:12]}: {message}", file=out)
            if not ok:
                failed = True
    print(
        "reminder: local review is deterministic pre-flight; it is not the "
        "independent non-author review or hosted CI / required.",
        file=out,
    )
    print(f"REVIEW: {'FAIL' if failed else 'PASS'}", file=out)
    return 1 if failed else 0


def open_pr(
    *,
    title: str,
    body: str = "",
    body_file: Path | None = None,
    issue: int | None = None,
    base: str = DEFAULT_PR_BASE,
    repo: Path | None = None,
    draft: bool = True,
    push: bool = True,
    runner: Runner | None = None,
    out: TextIO | None = None,
) -> int:
    out = out or sys.stdout
    start = Path(repo or Path.cwd()).resolve()
    repo_root = discover_repo(start, runner=runner)
    branch_result = _run(
        ["git", "-C", str(repo_root), "symbolic-ref", "--short", "-q", "HEAD"],
        repo_root,
        runner=runner,
        timeout=30,
    )
    branch = branch_result.stdout.strip()
    if branch_result.returncode != 0 or not branch:
        raise HelperError("detached HEAD; checkout a feature branch before opening a PR")
    if branch in {"main", "master"} or branch == base:
        raise HelperError(f"refusing to open a PR from protected/base branch '{branch}'")
    _refuse_dirty(repo_root, runner=runner, label="working tree")
    if not title.strip():
        raise HelperError("--title is required and must not be empty")
    if body_file is not None:
        if body.strip():
            raise HelperError("pass only one of --body or --body-file")
        try:
            body = Path(body_file).read_text("utf-8")
        except OSError as exc:
            raise HelperError(f"cannot read --body-file: {exc}") from exc
    body = body.strip()
    if issue is not None:
        reference = f"Refs #{issue}"
        if reference not in body:
            body = f"{body}\n\n{reference}".strip() if body else reference
    if not body:
        raise HelperError("--body, --body-file or --issue is required")
    if CLOSING_ISSUE.search(body):
        raise HelperError("PR body must use Refs #N; closing keywords are not allowed")
    local_base_ref = None
    for candidate in (f"origin/{base}", base):
        result = _run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"],
            repo_root,
            runner=runner,
            timeout=30,
        )
        if result.returncode == 0 and result.stdout.strip():
            local_base_ref = candidate
            break
    if local_base_ref is None:
        raise HelperError(f"base ref for '{base}' is unavailable; fetch origin first")
    ahead = _run(
        ["git", "-C", str(repo_root), "rev-list", "--count", f"{local_base_ref}..HEAD"],
        repo_root,
        runner=runner,
        timeout=30,
    )
    if ahead.returncode != 0 or ahead.stdout.strip() in {"", "0"}:
        raise HelperError(f"no commits ahead of {local_base_ref}; refusing empty PR")
    if push:
        pushed = _run(
            ["git", "-C", str(repo_root), "push", "-u", "origin", branch],
            repo_root,
            runner=runner,
            timeout=180,
        )
        if pushed.returncode != 0:
            detail = pushed.stderr.strip()[:300] or "git push failed"
            raise HelperError(f"git push failed (force-push is never used): {detail}")
    argv = [
        "gh",
        "pr",
        "create",
        "--base",
        base,
        "--head",
        branch,
        "--title",
        title.strip(),
        "--body",
        body,
    ]
    if draft:
        argv.append("--draft")
    created = _run(argv, repo_root, runner=runner, timeout=120)
    if created.returncode != 0:
        detail = (created.stderr.strip() or created.stdout.strip())[:300] or "gh pr create failed"
        raise HelperError(f"gh pr create failed: {detail}")
    if created.stdout.strip():
        print(created.stdout.strip(), file=out)
    print(f"PR opened ({'draft' if draft else 'ready'}) from {branch} into {base}", file=out)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create", help="create an isolated worktree from origin/main")
    create.add_argument("name", help="short task slug")
    create.add_argument("--repo", type=Path, help="repository or worktree path (default: cwd)")
    create.add_argument(
        "--root",
        type=Path,
        help=f"worktree parent directory (default: ${ENV_WORKTREE_ROOT} or <repo>/.worktrees)",
    )
    create.add_argument("--base", default=DEFAULT_BASE)
    create.add_argument("--branch", help="branch name (default: mworker/<slug>)")
    create.add_argument("--no-fetch", action="store_true", help="skip git fetch of origin base")

    review = sub.add_parser("review", help="run prepush plus deterministic local review")
    review.add_argument("--repo", type=Path, help="repository or worktree path (default: cwd)")
    review.add_argument("--base", default=DEFAULT_BASE)
    review.add_argument("--skip-web", action="store_true")
    review.add_argument(
        "--budget-seconds",
        type=int,
        default=prepush_module.DEFAULT_BUDGET_SECONDS,
    )

    pr = sub.add_parser("pr", help="push the feature branch and open a draft PR with gh")
    pr.add_argument("--repo", type=Path, help="repository or worktree path (default: cwd)")
    pr.add_argument("--title", required=True)
    pr.add_argument("--body", default="")
    pr.add_argument("--body-file", type=Path)
    pr.add_argument("--issue", type=int)
    pr.add_argument("--base", default=DEFAULT_PR_BASE)
    pr.add_argument("--ready", action="store_true", help="open a ready PR instead of draft")
    pr.add_argument("--no-push", action="store_true", help="do not push before gh pr create")

    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            create_worktree(
                args.name,
                repo=args.repo,
                root=args.root,
                base=args.base,
                branch=args.branch,
                fetch=not args.no_fetch,
            )
            return 0
        if args.command == "review":
            return review_worktree(
                repo=args.repo,
                base=args.base,
                skip_web=args.skip_web,
                budget_seconds=args.budget_seconds,
            )
        return open_pr(
            title=args.title,
            body=args.body,
            body_file=args.body_file,
            issue=args.issue,
            base=args.base,
            repo=args.repo,
            draft=not args.ready,
            push=not args.no_push,
        )
    except HelperError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
