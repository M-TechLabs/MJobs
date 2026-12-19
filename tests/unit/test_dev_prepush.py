"""Tests for the fast local pre-push validation tool."""
from __future__ import annotations

import io
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
import uuid

from tools.dev import prepush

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


def init_repo(root: Path) -> str:
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    git(root, "config", "user.name", "Test Author")
    git(root, "config", "user.email", "test@example.test")
    git(root, "config", "core.autocrlf", "false")
    write(root, "README.md", "# base\n")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "base")
    base = git(root, "rev-parse", "HEAD").strip()
    git(root, "update-ref", "refs/remotes/origin/main", base)
    return base


class PrepushTests(unittest.TestCase):
    def setUp(self):
        self.root = workspace_temp_dir("dev-prepush-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        init_repo(self.root)

    def test_collect_changed_paths_committed_staged_unstaged_untracked(self):
        git(self.root, "checkout", "-q", "-b", "feature")
        write(self.root, "committed.txt", "committed\n")
        git(self.root, "add", "committed.txt")
        git(self.root, "commit", "-q", "-m", "branch commit")
        write(self.root, "staged.txt", "staged\n")
        git(self.root, "add", "staged.txt")
        write(self.root, "README.md", "# modified\n")
        write(self.root, "untracked.txt", "untracked\n")
        changed = prepush.collect_changed_paths(self.root, "origin/main")
        self.assertEqual(
            changed,
            ["README.md", "committed.txt", "staged.txt", "untracked.txt"],
        )

    def test_missing_base_is_a_clear_failure(self):
        output = io.StringIO()
        code = prepush.run_prepush(
            root=self.root,
            base="origin/does-not-exist",
            runner=lambda argv, cwd, timeout: subprocess.CompletedProcess(list(argv), 0, "", ""),
            out=output,
        )
        self.assertEqual(code, 1)
        self.assertIn("PREPUSH: FAIL", output.getvalue())
        self.assertIn("unavailable", output.getvalue())

    def test_select_python_targets_scopes_and_broadens(self):
        write(self.root, "tests/unit/test_dev_prepush.py", "")
        write(self.root, "tests/unit/test_existing.py", "")
        write(self.root, "tests/unit/test_dev_worktree_helper.py", "")
        targets, broad = prepush.select_python_targets(
            self.root,
            [
                "tools/dev/prepush.py",
                "tools/dev/worktree_helper.py",
                "tests/unit/test_existing.py",
            ],
        )
        self.assertEqual(
            targets,
            [
                "tests/unit/test_dev_prepush.py",
                "tests/unit/test_dev_worktree_helper.py",
                "tests/unit/test_existing.py",
            ],
        )
        self.assertEqual(broad, [])

        targets, broad = prepush.select_python_targets(
            self.root,
            ["tools/dev/unmapped_module.py", "services/shared.py", "tests/integration/test_x.py"],
        )
        self.assertEqual(targets, [])
        self.assertTrue(any("unmapped_module.py" in reason for reason in broad))
        self.assertIn("services/shared.py", broad)

    def test_select_web_commands_scopes_vitest_and_lint(self):
        write(self.root, "apps/web/package.json", "{}\n")
        write(self.root, "apps/web/src/App.tsx", "export function App() { return null; }\n")
        write(self.root, "apps/web/src/App.test.tsx", "// test\n")
        commands, reason = prepush.select_web_commands(
            self.root,
            ["apps/web/src/App.tsx", "apps/web/src/styles.css"],
        )
        self.assertEqual(reason, "")
        self.assertIn(["npm", "run", "lint", "--prefix", "apps/web"], commands)
        self.assertIn(["npm", "run", "typecheck", "--prefix", "apps/web"], commands)
        self.assertIn(
            ["npm", "test", "--prefix", "apps/web", "--", "src/App.test.tsx"],
            commands,
        )
        commands, reason = prepush.select_web_commands(self.root, ["docs/dev/LOCAL_WORKFLOW.md"])
        self.assertEqual(commands, [])
        self.assertIn("no changed web files", reason)

    def test_build_steps_respects_skip_web_and_reports_plans(self):
        steps = prepush.build_steps(
            self.root,
            "origin/main",
            ["apps/web/src/App.tsx", "tools/dev/prepush.py"],
            skip_web=True,
        )
        by_name = {step.name: step for step in steps}
        self.assertEqual(by_name["web"].skip_reason, "disabled by --skip-web")
        self.assertEqual(by_name["secret-scan"].internal is not None, True)
        self.assertIn("prepush.py", by_name["python-tests"].description)

    def test_run_prepush_pass_prints_budget_and_step_results(self):
        write(self.root, "docs/note.md", "# note\n")
        calls: list[list[str]] = []

        def runner(argv, cwd, timeout):
            calls.append(list(argv))
            return subprocess.CompletedProcess(list(argv), 0, "ok", "")

        output = io.StringIO()
        code = prepush.run_prepush(
            root=self.root,
            base="origin/main",
            runner=runner,
            out=output,
        )
        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("runtime budget 240s", text)
        self.assertIn("[PASS] diff-check", text)
        self.assertIn("[PASS] repository-policy", text)
        self.assertIn("[PASS] secret-scan", text)
        self.assertIn("Runtime:", text)
        self.assertIn("PREPUSH: PASS", text)
        self.assertIn(["git", "diff", "--check", "HEAD"], calls)
        self.assertIn(["git", "diff", "--check", "origin/main...HEAD"], calls)
        self.assertIn([sys.executable, "-m", "tools.ci.check_repository"], calls)
        self.assertTrue(any("[SKIP] web" in line for line in text.splitlines()))

    def test_run_prepush_failure_exit_code_and_redacts_output(self):
        secret = "ghp_" + "A" * 36

        def runner(argv, cwd, timeout):
            if argv[-2:] == ["-m", "tools.ci.check_repository"]:
                return subprocess.CompletedProcess(list(argv), 1, f"leaked {secret}", "")
            return subprocess.CompletedProcess(list(argv), 0, "ok", "")

        output = io.StringIO()
        code = prepush.run_prepush(
            root=self.root,
            base="origin/main",
            runner=runner,
            out=output,
        )
        self.assertEqual(code, 1)
        text = output.getvalue()
        self.assertIn("[FAIL] repository-policy", text)
        self.assertIn("PREPUSH: FAIL", text)
        self.assertIn("[REDACTED]", text)
        self.assertNotIn(secret, text)
        self.assertNotIn("[PASS] secret-scan", text)

    def test_run_prepush_dry_run_never_executes_commands(self):
        def runner(argv, cwd, timeout):
            raise AssertionError("dry-run must not execute commands")

        output = io.StringIO()
        code = prepush.run_prepush(
            root=self.root,
            base="origin/main",
            dry_run=True,
            runner=runner,
            out=output,
        )
        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("PLAN diff-check", text)
        self.assertIn("PREPUSH: DRY-RUN", text)

    def test_run_prepush_reports_timeout_as_failure(self):
        def runner(argv, cwd, timeout):
            raise subprocess.TimeoutExpired(list(argv), timeout)

        output = io.StringIO()
        code = prepush.run_prepush(
            root=self.root,
            base="origin/main",
            runner=runner,
            out=output,
        )
        self.assertEqual(code, 1)
        self.assertIn("timed out", output.getvalue())
        self.assertIn("PREPUSH: FAIL", output.getvalue())

    def test_secret_scan_detects_working_tree_and_branch_diff_redacted(self):
        git(self.root, "checkout", "-q", "-b", "feature")
        branch_secret = "AKIA" + "ABCDEFGHIJKLMNOP"
        tree_secret = "ghp_" + "B" * 36
        write(self.root, "committed-leak.txt", f"aws={branch_secret}\n")
        git(self.root, "add", "committed-leak.txt")
        git(self.root, "commit", "-q", "-m", "add leak")
        write(self.root, "untracked-leak.txt", f"github={tree_secret}\n")
        result = prepush.scan_secrets(self.root, "origin/main")
        findings = result["findings"]
        self.assertTrue(
            any(f["path"] == "committed-leak.txt" and f["source"] == "branch-diff" for f in findings)
        )
        self.assertTrue(
            any(f["path"] == "untracked-leak.txt" and f["source"] == "working-tree" for f in findings)
        )
        rendered = prepush.format_findings(findings)
        self.assertIn("committed-leak.txt:1", rendered)
        self.assertNotIn(branch_secret, rendered)
        self.assertNotIn(tree_secret, rendered)

    def test_secret_scan_does_not_scan_removed_base_history(self):
        secret = "sk-" + "a1b2" * 6
        write(self.root, "old-secret.txt", f"key={secret}\n")
        git(self.root, "add", "old-secret.txt")
        git(self.root, "commit", "-q", "-m", "base secret")
        base = git(self.root, "rev-parse", "HEAD").strip()
        git(self.root, "update-ref", "refs/remotes/origin/main", base)
        git(self.root, "checkout", "-q", "-b", "feature")
        git(self.root, "rm", "-q", "old-secret.txt")
        git(self.root, "commit", "-q", "-m", "remove old secret")
        result = prepush.scan_secrets(self.root, "origin/main")
        self.assertEqual(result["findings"], [])

    def test_secret_scan_never_uses_history_wide_log_opts(self):
        source = Path(prepush.__file__).read_text("utf-8")
        self.assertNotIn("--log-opts", source)
        self.assertNotIn("--all", source)

    def test_secret_scan_branch_diff_does_not_treat_added_content_as_file_header(self):
        git(self.root, "checkout", "-q", "-b", "feature")
        branch_secret = "AKIA" + "QRSTUVWXYZ234567"
        write(self.root, "committed-leak.txt", "++ decoded marker\naws=" + branch_secret + "\n")
        git(self.root, "add", "committed-leak.txt")
        git(self.root, "commit", "-q", "-m", "add marker and leak")
        findings, added_lines = prepush._scan_branch_diff(self.root, "origin/main")
        self.assertEqual(added_lines, 2)
        self.assertTrue(
            any(
                f["path"] == "committed-leak.txt"
                and f["line"] == 2
                and f["rule"] == "aws-access-key-id"
                and f["source"] == "branch-diff"
                for f in findings
            ),
            findings,
        )

    def test_secret_scan_unquotes_non_ascii_paths_in_branch_diff_and_working_tree(self):
        git(self.root, "checkout", "-q", "-b", "feature")
        branch_secret = "AKIA" + "QRSTUVWXYZ234567"
        tree_secret = "ghp_" + "C" * 36
        write(self.root, ".env-é", f"aws={branch_secret}\n")
        git(self.root, "add", ".env-é")
        git(self.root, "commit", "-q", "-m", "add quoted sensitive path leak")
        findings, added_lines = prepush._scan_branch_diff(self.root, "origin/main")
        self.assertEqual(added_lines, 1)
        self.assertTrue(
            any(
                f["path"] == ".env-é"
                and f["line"] == 1
                and f["source"] == "branch-diff"
                for f in findings
            ),
            findings,
        )
        write(self.root, "café-untracked.txt", f"github={tree_secret}\n")
        collected = prepush.collect_changed_paths(self.root, "origin/main")
        self.assertIn(".env-é", collected)
        self.assertIn("café-untracked.txt", collected)
        scan = prepush.scan_secrets(self.root, "origin/main")
        self.assertTrue(
            any(
                f["path"] == "café-untracked.txt"
                and f["line"] == 1
                and f["source"] == "working-tree"
                for f in scan["findings"]
            ),
            scan["findings"],
        )

    def test_secret_scan_branch_diff_unquotes_renamed_non_ascii_path(self):
        git(self.root, "checkout", "-q", "-b", "feature")
        write(self.root, "config.txt", "safe = 1\n")
        git(self.root, "add", "config.txt")
        git(self.root, "commit", "-q", "-m", "add safe config")
        base = git(self.root, "rev-parse", "HEAD").strip()
        git(self.root, "update-ref", "refs/remotes/origin/main", base)
        git(self.root, "mv", "config.txt", "café-renamed.txt")
        renamed_secret = "AKIA" + "MNOPQRSTUVWXYZ23"
        write(self.root, "café-renamed.txt", f"aws={renamed_secret}\n")
        git(self.root, "add", "café-renamed.txt")
        git(self.root, "commit", "-q", "-m", "rename to quoted path and add leak")
        findings, added_lines = prepush._scan_branch_diff(self.root, "origin/main")
        self.assertGreaterEqual(added_lines, 1)
        self.assertTrue(
            any(
                f["path"] == "café-renamed.txt"
                and f["rule"] == "aws-access-key-id"
                and f["source"] == "branch-diff"
                for f in findings
            ),
            findings,
        )
        self.assertFalse(any("\\303" in str(f["path"]) for f in findings))


if __name__ == "__main__":
    unittest.main()
