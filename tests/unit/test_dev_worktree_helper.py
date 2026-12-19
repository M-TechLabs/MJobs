"""Tests for the isolated worktree, review and PR helper."""
from __future__ import annotations

import io
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch
import uuid

from tools.dev import worktree_helper

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMP_PARENT = REPO_ROOT / "test-tmp"


def workspace_temp_dir(prefix: str) -> Path:
    TEMP_PARENT.mkdir(parents=True, exist_ok=True)
    path = TEMP_PARENT / f"{prefix}{uuid.uuid4().hex[:10]}"
    path.mkdir()
    return path


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout


def write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def commit_all(root: Path, message: str, *, author: str = "Test Author") -> str:
    git(root, "add", ".")
    git(
        root,
        "-c",
        f"user.name={author}",
        "-c",
        "user.email=test@example.test",
        "commit",
        "-q",
        "-m",
        message,
    )
    return git(root, "rev-parse", "HEAD").strip()


def init_repo(root: Path) -> tuple[str, Path]:
    repo = root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    git(repo, "config", "user.name", "Test Author")
    git(repo, "config", "user.email", "test@example.test")
    git(repo, "config", "core.autocrlf", "false")
    write(repo, "README.md", "# base\n")
    base = commit_all(repo, "base")
    git(repo, "update-ref", "refs/remotes/origin/main", base)
    return base, repo


class WorktreeHelperTests(unittest.TestCase):
    def setUp(self):
        self.root = workspace_temp_dir("dev-worktree-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.base, self.repo = init_repo(self.root)

    def test_sanitize_name(self):
        self.assertEqual(worktree_helper.sanitize_name("  My Feature_1 "), "my-feature-1")
        with self.assertRaises(worktree_helper.HelperError):
            worktree_helper.sanitize_name("***")
        with self.assertRaises(worktree_helper.HelperError):
            worktree_helper.sanitize_name("!!")

    def test_create_worktree_from_origin_main_is_unique(self):
        worktrees = self.root / "worktrees"
        output = io.StringIO()
        first = worktree_helper.create_worktree(
            "Task One",
            repo=self.repo,
            root=worktrees,
            base="origin/main",
            fetch=False,
            out=output,
        )
        second = worktree_helper.create_worktree(
            "Task One",
            repo=self.repo,
            root=worktrees,
            base="origin/main",
            fetch=False,
            out=output,
        )
        self.assertEqual(first, (worktrees / "task-one").resolve())
        self.assertEqual(second, (worktrees / "task-one-2").resolve())
        self.assertTrue((first / "README.md").is_file())
        self.assertEqual(git(first, "branch", "--show-current").strip(), "mworker/task-one")
        self.assertEqual(git(second, "branch", "--show-current").strip(), "mworker/task-one-2")
        self.assertEqual(git(first, "rev-parse", "HEAD").strip(), self.base)
        self.assertIn("branch: mworker/task-one", output.getvalue())

    def test_create_refuses_dirty_base(self):
        write(self.repo, "notes.txt", "uncommitted\n")
        worktrees = self.root / "worktrees"
        with self.assertRaisesRegex(worktree_helper.HelperError, "refusing dirty base checkout"):
            worktree_helper.create_worktree(
                "task",
                repo=self.repo,
                root=worktrees,
                base="origin/main",
                fetch=False,
                out=io.StringIO(),
            )
        self.assertFalse((worktrees / "task").exists())

    def test_create_refuses_invalid_branch_and_missing_base(self):
        worktrees = self.root / "worktrees"
        with self.assertRaisesRegex(worktree_helper.HelperError, "invalid or protected branch"):
            worktree_helper.create_worktree(
                "task",
                repo=self.repo,
                root=worktrees,
                base="origin/main",
                branch="main",
                fetch=False,
                out=io.StringIO(),
            )
        with self.assertRaisesRegex(worktree_helper.HelperError, "unavailable"):
            worktree_helper.create_worktree(
                "task",
                repo=self.repo,
                root=worktrees,
                base="origin/missing",
                fetch=False,
                out=io.StringIO(),
            )

    def test_review_runs_prepush_then_local_review_packet(self):
        git(self.repo, "checkout", "-q", "-b", "feature")
        write(self.repo, "docs/note.md", "# note\n")
        commit_all(self.repo, "docs change")
        calls = []

        def fake_prepush(**kwargs):
            calls.append(kwargs)
            print("[PASS] fake-prepush", file=kwargs["out"])
            return 0

        with patch.object(worktree_helper.prepush_module, "run_prepush", side_effect=fake_prepush):
            output = io.StringIO()
            code = worktree_helper.review_worktree(
                repo=self.repo,
                base="origin/main",
                out=output,
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["root"], self.repo.resolve())
        self.assertEqual(calls[0]["base"], "origin/main")
        text = output.getvalue()
        self.assertIn("Local review packet", text)
        self.assertIn("commits: 1", text)
        self.assertIn("conflict markers: PASS", text)
        self.assertIn("provenance", text)
        self.assertIn("REVIEW: PASS", text)

    def test_review_stops_when_prepush_fails(self):
        output = io.StringIO()
        with patch.object(worktree_helper.prepush_module, "run_prepush", return_value=1):
            code = worktree_helper.review_worktree(
                repo=self.repo,
                base="origin/main",
                out=output,
            )
        self.assertEqual(code, 1)
        self.assertIn("REVIEW: FAIL - prepush failed", output.getvalue())
        self.assertNotIn("Local review packet", output.getvalue())

    def test_review_fails_conflict_markers_and_incomplete_provenance(self):
        git(self.repo, "checkout", "-q", "-b", "feature")
        write(self.repo, "tools/example.py", "print('hello')\n")
        git(self.repo, "add", "tools/example.py")
        git(
            self.repo,
            "-c",
            "user.name=Codex Agent",
            "-c",
            "user.email=test@example.test",
            "commit",
            "-q",
            "-m",
            "incomplete trailers",
            "-m",
            "AI-Agent: Codex",
        )
        write(self.repo, "conflict.txt", "<<<<<<< HEAD\nleft\n=======\nright\n>>>>>>> feature\n")
        output = io.StringIO()
        with patch.object(worktree_helper.prepush_module, "run_prepush", return_value=0):
            code = worktree_helper.review_worktree(
                repo=self.repo,
                base="origin/main",
                out=output,
            )
        self.assertEqual(code, 1)
        text = output.getvalue()
        self.assertIn("conflict markers: FAIL", text)
        self.assertIn("FAIL: missing commit trailers", text)
        self.assertIn("REVIEW: FAIL", text)

    def _pr_runner(self, calls: list[list[str]], *, gh_body: str = "https://github.com/example/pull/1\n"):
        real_default = worktree_helper.default_runner

        def runner(argv, cwd, timeout):
            calls.append(list(argv))
            if argv[0] == "gh":
                return subprocess.CompletedProcess(list(argv), 0, gh_body, "")
            if argv[0] == "git" and "push" in argv:
                return subprocess.CompletedProcess(list(argv), 0, "pushed\n", "")
            return real_default(argv, cwd, timeout)

        return runner

    def test_open_pr_defaults_to_draft_with_refs_and_no_force(self):
        git(self.repo, "checkout", "-q", "-b", "feat/task")
        write(self.repo, "docs/note.md", "# note\n")
        commit_all(self.repo, "docs change")
        calls: list[list[str]] = []
        output = io.StringIO()
        code = worktree_helper.open_pr(
            title="Add local workflow docs",
            body="Documents local workflow.",
            issue=12,
            repo=self.repo,
            runner=self._pr_runner(calls),
            out=output,
        )
        self.assertEqual(code, 0)
        push_calls = [argv for argv in calls if argv[0] == "git" and "push" in argv]
        self.assertEqual(len(push_calls), 1)
        self.assertEqual(push_calls[0][3:], ["push", "-u", "origin", "feat/task"])
        for argv in calls:
            self.assertNotIn("--force", argv)
            self.assertNotIn("-f", argv)
            self.assertNotIn("+refs/heads/feat/task:refs/heads/feat/task", argv)
            self.assertNotIn("config", argv)
            self.assertFalse(argv[:2] == ["gh", "api"])
        gh_calls = [argv for argv in calls if argv[0] == "gh"]
        self.assertEqual(len(gh_calls), 1)
        gh = gh_calls[0]
        self.assertEqual(gh[:3], ["gh", "pr", "create"])
        self.assertIn("--draft", gh)
        self.assertEqual(gh[gh.index("--base") + 1], "main")
        self.assertEqual(gh[gh.index("--head") + 1], "feat/task")
        body = gh[gh.index("--body") + 1]
        self.assertIn("Refs #12", body)
        self.assertIn("PR opened (draft)", output.getvalue())
        self.assertIn("https://github.com/example/pull/1", output.getvalue())

    def test_open_pr_ready_and_no_push(self):
        git(self.repo, "checkout", "-q", "-b", "feat/task")
        write(self.repo, "docs/note.md", "# note\n")
        commit_all(self.repo, "docs change")
        calls: list[list[str]] = []
        code = worktree_helper.open_pr(
            title="Ready PR",
            body="Body text.",
            repo=self.repo,
            draft=False,
            push=False,
            runner=self._pr_runner(calls),
            out=io.StringIO(),
        )
        self.assertEqual(code, 0)
        self.assertFalse(any("push" in argv for argv in calls if argv[0] == "git"))
        gh = next(argv for argv in calls if argv[0] == "gh")
        self.assertNotIn("--draft", gh)

    def test_open_pr_refuses_dirty_tree(self):
        git(self.repo, "checkout", "-q", "-b", "feat/task")
        write(self.repo, "docs/note.md", "# note\n")
        commit_all(self.repo, "docs change")
        write(self.repo, "scratch.txt", "dirty\n")
        calls: list[list[str]] = []
        with self.assertRaisesRegex(worktree_helper.HelperError, "refusing dirty working tree"):
            worktree_helper.open_pr(
                title="Title",
                body="Body",
                repo=self.repo,
                runner=self._pr_runner(calls),
                out=io.StringIO(),
            )
        self.assertFalse(any("push" in argv for argv in calls if argv[0] == "git"))
        self.assertFalse(any(argv[0] == "gh" for argv in calls))

    def test_open_pr_refuses_closing_keywords_and_protected_branch(self):
        git(self.repo, "checkout", "-q", "-b", "feat/task")
        write(self.repo, "docs/note.md", "# note\n")
        commit_all(self.repo, "docs change")
        for body in ("Closes #12", "Fixes #3", "Resolves #4", "closes #5"):
            with self.subTest(body=body):
                with self.assertRaisesRegex(worktree_helper.HelperError, "closing keywords"):
                    worktree_helper.open_pr(
                        title="Title",
                        body=body,
                        repo=self.repo,
                        runner=self._pr_runner([]),
                        out=io.StringIO(),
                    )
        git(self.repo, "checkout", "-q", "main")
        with self.assertRaisesRegex(worktree_helper.HelperError, "protected/base branch"):
            worktree_helper.open_pr(
                title="Title",
                body="Body",
                repo=self.repo,
                runner=self._pr_runner([]),
                out=io.StringIO(),
            )

    def test_open_pr_refuses_empty_branch_and_missing_body(self):
        git(self.repo, "checkout", "-q", "-b", "feat/task")
        with self.assertRaisesRegex(worktree_helper.HelperError, "refusing empty PR"):
            worktree_helper.open_pr(
                title="Title",
                body="Body",
                repo=self.repo,
                runner=self._pr_runner([]),
                out=io.StringIO(),
            )
        write(self.repo, "docs/note.md", "# note\n")
        commit_all(self.repo, "docs change")
        with self.assertRaisesRegex(worktree_helper.HelperError, "required"):
            worktree_helper.open_pr(
                title="Title",
                body="",
                repo=self.repo,
                runner=self._pr_runner([]),
                out=io.StringIO(),
            )

    def test_cli_reports_helper_error_without_traceback(self):
        write(self.repo, "dirty.txt", "dirty\n")
        code = worktree_helper.main(
            ["create", "task", "--repo", str(self.repo), "--no-fetch", "--root", str(self.root / "wt")]
        )
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
