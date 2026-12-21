"""Tests for the fast local pre-push validation tool."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import unittest
import uuid
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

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
            budget_seconds=240,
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

    def test_default_budget_is_at_least_fifteen_minutes_and_phase_override_extends_it(self):
        self.assertGreaterEqual(prepush.DEFAULT_BUDGET_SECONDS, 900)
        write(self.root, "docs/note.md", "# note\n")
        observed: list[tuple[list[str], float]] = []

        def runner(argv, cwd, timeout):
            observed.append((list(argv), timeout))
            return subprocess.CompletedProcess(list(argv), 0, "ok", "")

        output = io.StringIO()
        code = prepush.run_prepush(
            root=self.root,
            base="origin/main",
            runner=runner,
            out=output,
        )
        self.assertEqual(code, 0)
        self.assertIn(f"runtime budget {prepush.DEFAULT_BUDGET_SECONDS}s", output.getvalue())
        write(self.root, "tools/dev/prepush.py", "# changed\n")
        observed.clear()
        output = io.StringIO()
        code = prepush.run_prepush(
            root=self.root,
            base="origin/main",
            runner=runner,
            out=output,
            python_timeout_seconds=1800,
        )
        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("runtime budget 1800s", text)
        pytest_timeout = next(
            timeout
            for argv, timeout in observed
            if any("pytest" in str(part) for part in argv)
        )
        self.assertGreater(pytest_timeout, 1500)

    def test_python_phase_timeout_reports_command_flag_and_override(self):
        write(self.root, "tools/dev/prepush.py", "# changed\n")

        def runner(argv, cwd, timeout):
            if any("pytest" in str(part) for part in argv):
                raise subprocess.TimeoutExpired(list(argv), timeout)
            return subprocess.CompletedProcess(list(argv), 0, "ok", "")

        output = io.StringIO()
        code = prepush.run_prepush(
            root=self.root,
            base="origin/main",
            runner=runner,
            out=output,
            budget_seconds=240,
            python_timeout_seconds=300,
        )
        self.assertEqual(code, 1)
        text = output.getvalue()
        self.assertIn("[FAIL] python-tests", text)
        self.assertIn("timed out", text)
        self.assertIn("python -m pytest", text)
        self.assertIn("--python-timeout-seconds", text)
        self.assertIn("runtime budget 300s", text)
        self.assertIn("PREPUSH: FAIL", text)

    def test_cli_rejects_nonpositive_phase_timeout(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as captured:
            prepush.main(["--python-timeout-seconds", "0", "--dry-run"])
        self.assertEqual(captured.exception.code, 2)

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

    # --- Local Docker PostgreSQL/Redis integration prepush -----------------

    def _write_core_integration_targets(self, root: Path) -> None:
        for target in prepush.CORE_INTEGRATION_TARGETS:
            path = target.split("::", 1)[0]
            write(root, path, "# synthetic integration target\n")

    def test_compose_image_pins_must_match_reviewed_constants(self):
        self.assertEqual(prepush.POSTGRES_IMAGE_REF, "postgres:17")
        self.assertEqual(prepush.REDIS_IMAGE_REF, "redis:7")
        self.assertEqual(
            prepush.compose_service_images(REPO_ROOT),
            {"postgres": "postgres:17", "redis": "redis:7"},
        )
        prepush.validate_compose_image_pins(REPO_ROOT)
        tampered = workspace_temp_dir("compose-pins-")
        self.addCleanup(shutil.rmtree, tampered, ignore_errors=True)
        write(
            tampered,
            "compose.yml",
            "services:\n  postgres:\n    image: postgres:16\n  redis:\n    image: redis:7\n",
        )
        with self.assertRaises(prepush.PrepushError):
            prepush.validate_compose_image_pins(tampered)
        write(tampered, "compose.yml", "services:\n  postgres:\n    image: postgres:17\n")
        with self.assertRaises(prepush.PrepushError):
            prepush.validate_compose_image_pins(tampered)
        write(
            tampered,
            "compose.yml",
            "services:\r\n  postgres:\r\n    image: \"postgres:17\"\r\n"
            "  redis:\r\n    image: 'redis:7'  # reviewed pin\r\n",
        )
        self.assertEqual(
            prepush.compose_service_images(tampered),
            {"postgres": "postgres:17", "redis": "redis:7"},
        )
        prepush.validate_compose_image_pins(tampered)

    def test_fixture_project_names_refuse_live_and_non_allowlisted_identities(self):
        self.assertEqual(
            prepush.validate_fixture_project("mjobs-prepush-0123456789ab"),
            "mjobs-prepush-0123456789ab",
        )
        for unsafe in (
            "mjobs-micro",
            "mjobs",
            "mjobs-personal",
            "mjobs-fixture-0123456789ab",
            "mjobs-prepush-0123456789AB",
            "mjobs-prepush-0123456789a",
            "",
        ):
            with self.subTest(project=unsafe), self.assertRaises(prepush.PrepushError):
                prepush.validate_fixture_project(unsafe)

    def test_fixture_create_arguments_are_bounded_isolated_and_secret_free(self):
        project = "mjobs-prepush-0123456789ab"
        token = "a" * 32
        expiry = 1799999999
        network = prepush.build_network_create_args(project, token, expiry)
        self.assertEqual(network[:3], ["docker", "network", "create"])
        self.assertIn("mjobs-prepush-0123456789ab-net", network)
        self.assertIn(f"com.mjobs.dev.prepush={token}", network)
        self.assertIn("com.mjobs.dev.prepush.service=network", network)
        self.assertIn("com.mjobs.dev.prepush.project=" + project, network)
        self.assertIn("com.mjobs.dev.prepush.expires=" + str(expiry), network)

        postgres = prepush.build_postgres_create_args(
            project, token, expiry, prepush.POSTGRES_IMAGE_ID, "b" * 64
        )
        redis = prepush.build_redis_create_args(
            project, token, expiry, prepush.REDIS_IMAGE_ID, "b" * 64
        )
        for argv, image_id, name, port in (
            (postgres, prepush.POSTGRES_IMAGE_ID, "mjobs-prepush-0123456789ab-postgres", "5432"),
            (redis, prepush.REDIS_IMAGE_ID, "mjobs-prepush-0123456789ab-redis", "6379"),
        ):
            joined = " ".join(argv)
            self.assertEqual(argv[:3], ["docker", "create", "--name"])
            self.assertIn(name, argv)
            self.assertIn("--pull", argv)
            self.assertEqual(argv[argv.index("--pull") + 1], "never")
            self.assertEqual(argv[argv.index("--restart") + 1], "no")
            self.assertIn("--memory", argv)
            self.assertIn("--memory-swap", argv)
            self.assertIn("--cpus", argv)
            self.assertIn("--pids-limit", argv)
            self.assertEqual(argv[argv.index("--security-opt") + 1], "no-new-privileges")
            self.assertIn("--tmpfs", argv)
            self.assertNotIn("--volume", argv)
            self.assertNotIn("-v", argv)
            self.assertEqual(argv[argv.index("--network") + 1], "b" * 64)
            self.assertEqual(argv[argv.index("--publish") + 1], f"127.0.0.1::{port}")
            self.assertIn(image_id, argv)
            self.assertIn(f"com.mjobs.dev.prepush={token}", argv)
            self.assertIn("com.mjobs.dev.prepush.project=" + project, argv)
            self.assertIn("com.mjobs.dev.prepush.expires=" + str(expiry), argv)
            self.assertNotIn("POSTGRES_PASSWORD=", joined)
            self.assertNotIn("synthetic-test-password", joined)
        self.assertIn("POSTGRES_PASSWORD", postgres)
        self.assertNotIn("POSTGRES_PASSWORD=", " ".join(postgres))
        redis_joined = " ".join(redis)
        self.assertIn("--appendonly", redis_joined)
        self.assertIn("--protected-mode", redis_joined)
        self.assertIn("redis-server", redis_joined)

    def test_docker_client_and_child_environment_strip_agent_tokens_and_targets(self):
        fake_github = "ghp_" + "Z" * 36
        fake_sk = "sk-" + "a1b2" * 6
        source = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", "C:\\Windows"),
            "DOCKER_HOST": "npipe:////./pipe/docker_engine",
            "DOCKER_CONTEXT": "desktop-linux",
            "DOCKER_CONFIG": "C:\\Users\\synthetic\\.docker",
            "DOCKER_TLS_VERIFY": "1",
            "DOCKER_CERT_PATH": "C:\\Users\\synthetic\\.docker\\certs",
            "DOCKER_AUTH_CONFIG": '{"auths":{"registry.invalid":{"auth":"c3ludGhldGlj"}}}',
            "DOCKER_EXTRA_SECRET": "do-not-forward",
            "GH_TOKEN": fake_github,
            "GITHUB_TOKEN": fake_github,
            "DEEPSEEK_API_KEY": fake_sk,
            "ORCA_TOKEN": "orca-token-value",
            "OPENAI_API_KEY": fake_sk,
            "HTTP_PROXY": "http://proxy.invalid:8080",
            "MJOBS_DATABASE_URL": "postgresql://user:pass@prod.invalid/mjobs",
            "MJOBS_TEST_POSTGRES_URL": "postgresql://old.invalid/mjobs_test",
            "MJOBS_REDIS_URL": "redis://old.invalid:6379/0",
        }
        docker_env = prepush.docker_client_environment(source)
        self.assertEqual(docker_env["DOCKER_HOST"], source["DOCKER_HOST"])
        self.assertEqual(docker_env["DOCKER_CONTEXT"], source["DOCKER_CONTEXT"])
        self.assertEqual(docker_env["DOCKER_CONFIG"], source["DOCKER_CONFIG"])
        self.assertEqual(docker_env["DOCKER_TLS_VERIFY"], source["DOCKER_TLS_VERIFY"])
        self.assertEqual(docker_env["DOCKER_CERT_PATH"], source["DOCKER_CERT_PATH"])
        self.assertNotIn("POSTGRES_PASSWORD", docker_env)
        self.assertNotIn("PGPASSWORD", docker_env)
        for forbidden in (
            "DOCKER_AUTH_CONFIG",
            "DOCKER_EXTRA_SECRET",
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "DEEPSEEK_API_KEY",
            "ORCA_TOKEN",
            "OPENAI_API_KEY",
            "HTTP_PROXY",
            "MJOBS_DATABASE_URL",
            "MJOBS_TEST_POSTGRES_URL",
            "MJOBS_REDIS_URL",
        ):
            self.assertNotIn(forbidden, docker_env)

        child = prepush.integration_child_environment(
            source,
            password="synthetic-password-1",
            postgres_port=55432,
            redis_port=56379,
        )
        self.assertEqual(
            child["PATH"].split(os.pathsep)[0],
            str(Path(sys.executable).parent),
        )
        self.assertEqual(child["PYTHONUTF8"], "1")
        self.assertEqual(
            child["MJOBS_TEST_POSTGRES_URL"],
            "postgresql+psycopg://mjobs:synthetic-password-1@127.0.0.1:55432/mjobs_test",
        )
        self.assertEqual(
            child["MJOBS_WORKER_RECOVERY_POSTGRES_URL"],
            "postgresql+psycopg://mjobs:synthetic-password-1@127.0.0.1:55432/mjobs_worker_recovery",
        )
        self.assertEqual(child["MJOBS_REDIS_URL"], "redis://127.0.0.1:56379/0")
        self.assertEqual(child["MJOBS_T11_REDIS_URL"], "redis://127.0.0.1:56379/14")
        self.assertEqual(child["MJOBS_AI_REDIS_TEST_URL"], "redis://127.0.0.1:56379/15")
        self.assertEqual(child["MJOBS_OPERATION_MODE"], "FIXTURE")
        self.assertEqual(child["PGPASSWORD"], "synthetic-password-1")
        for forbidden in (
            "DOCKER_AUTH_CONFIG",
            "DOCKER_EXTRA_SECRET",
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "DEEPSEEK_API_KEY",
            "ORCA_TOKEN",
            "OPENAI_API_KEY",
            "HTTP_PROXY",
            "MJOBS_DATABASE_URL",
            "MJOBS_CREDENTIAL_ENCRYPTION_KEY",
        ):
            self.assertNotIn(forbidden, child)

    @unittest.skipIf(os.name == "nt", "POSIX symlink virtualenv layout")
    def test_posix_venv_symlink_python_bin_directory_is_preserved_in_path(self):
        bin_dir = self.root / "venv" / "bin"
        bin_dir.mkdir(parents=True)
        link = bin_dir / "python"
        link.symlink_to(sys.executable)
        with patch.object(prepush.sys, "executable", str(link)):
            child = prepush.integration_child_environment(
                {"PATH": "/usr/bin"},
                password="synthetic-password-1",
                postgres_port=55432,
                redis_port=56379,
            )
        entries = child["PATH"].split(os.pathsep)
        self.assertEqual(entries[0], str(bin_dir))
        self.assertNotEqual(entries[0], str(Path(sys.executable).resolve().parent))

    def test_fixture_watchdog_command_env_drops_forbidden_docker_variables(self):
        project = "mjobs-prepush-0123456789ab"
        expiry = 1_800_000_000
        token = "a" * 32
        source = {
            "PATH": os.environ.get("PATH", ""),
            "DOCKER_HOST": "npipe:////./pipe/docker_engine",
            "DOCKER_CONTEXT": "desktop-linux",
            "DOCKER_CONFIG": "C:\\Users\\synthetic\\.docker",
            "DOCKER_AUTH_CONFIG": '{"auths":{"registry.invalid":{"auth":"c3ludGhldGlj"}}}',
            "DOCKER_EXTRA_SECRET": "do-not-forward",
            "POSTGRES_PASSWORD": "synthetic-db-password",
            "PGPASSWORD": "synthetic-db-password",
            "GH_TOKEN": "ghp_" + "Z" * 36,
        }
        sentinel = object()
        with patch.object(prepush.subprocess, "Popen", return_value=sentinel) as popen:
            result = prepush.spawn_fixture_watchdog(
                project,
                expiry,
                token,
                root=self.root,
                source_env=source,
            )
        self.assertIs(result, sentinel)
        args, kwargs = popen.call_args
        command = args[0]
        self.assertIn("--reap-fixture", command)
        self.assertIn(project, command)
        self.assertIn(str(expiry), command)
        watchdog_env = kwargs["env"]
        self.assertEqual(watchdog_env[prepush.FIXTURE_REAP_TOKEN_ENV], token)
        self.assertEqual(watchdog_env["DOCKER_HOST"], source["DOCKER_HOST"])
        self.assertEqual(watchdog_env["DOCKER_CONTEXT"], source["DOCKER_CONTEXT"])
        self.assertEqual(watchdog_env["DOCKER_CONFIG"], source["DOCKER_CONFIG"])
        for forbidden in (
            "DOCKER_AUTH_CONFIG",
            "DOCKER_EXTRA_SECRET",
            "POSTGRES_PASSWORD",
            "PGPASSWORD",
            "GH_TOKEN",
        ):
            self.assertNotIn(forbidden, watchdog_env)
        self.assertTrue(
            (self.root / "outputs" / "dev-prepush" / f"{project}.watchdog.log").is_file()
        )

    def test_resolve_integration_targets_is_allowlisted_and_guards_paths(self):
        targets = prepush.resolve_integration_targets(REPO_ROOT)
        self.assertEqual(targets, list(prepush.CORE_INTEGRATION_TARGETS))
        self.assertTrue(all(target.startswith("tests/integration/test_") for target in targets))
        self.assertTrue(
            any("postgres" in target for target in targets)
            and any("redis" in target or "rq" in target for target in targets)
        )
        extra = (
            "tests/integration/test_operation_concurrency_postgres.py"
            "::PostgreSQLConcurrencyTests"
        )
        self.assertIn(extra, prepush.resolve_integration_targets(REPO_ROOT, [extra]))
        for invalid in (
            "tests/unit/test_dev_prepush.py",
            "tests/integration/../unit/test_dev_prepush.py",
            "tests/integration/test_missing_file.py",
            "tests/integration/not_a_test.py",
            "tests/integration/test_operation_concurrency_postgres.py;rm",
            "tests/integration/test_operation_concurrency_postgres.py::bad-node",
            "tests/integration/test_operation_concurrency_postgres.py\n--collect-only",
        ):
            with self.subTest(target=invalid), self.assertRaises(prepush.PrepushError):
                prepush.resolve_integration_targets(REPO_ROOT, [invalid])

    def test_run_prepush_integration_step_success_failure_and_manual_review(self):
        self._write_core_integration_targets(self.root)
        calls = []

        def runner(argv, cwd, timeout):
            calls.append(list(argv))
            return subprocess.CompletedProcess(list(argv), 0, "ok", "")

        def integration_runner(root, targets, out):
            self.assertEqual(root, self.root.resolve())
            self.assertEqual(targets, list(prepush.CORE_INTEGRATION_TARGETS))
            return True, "disposable PostgreSQL 17 + Redis 7; 4 target(s); 7 passed", ""

        output = io.StringIO()
        code = prepush.run_prepush(
            root=self.root,
            base="origin/main",
            runner=runner,
            out=output,
            integration=True,
            integration_runner=integration_runner,
        )
        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("[PASS] docker-integration", text)
        self.assertIn("7 passed", text)
        self.assertIn("PREPUSH: PASS", text)
        self.assertIn(["git", "diff", "--check", "HEAD"], calls)

        def failing_integration(root, targets, out):
            secret = "ghp_" + "A" * 36
            return False, "disposable fixture", f"failed with {secret}"

        output = io.StringIO()
        code = prepush.run_prepush(
            root=self.root,
            base="origin/main",
            runner=runner,
            out=output,
            integration=True,
            integration_runner=failing_integration,
        )
        self.assertEqual(code, 1)
        text = output.getvalue()
        self.assertIn("[FAIL] docker-integration", text)
        self.assertIn("[REDACTED]", text)
        self.assertNotIn("ghp_" + "A" * 36, text)
        self.assertIn("PREPUSH: FAIL", text)

        def manual_review_integration(root, targets, out):
            raise prepush.ManualReviewRequired(
                "MANUAL_REVIEW_REQUIRED: prepush fixture project=mjobs-prepush-0123456789ab "
                "container_ids=abc; cleanup not proven"
            )

        output = io.StringIO()
        code = prepush.run_prepush(
            root=self.root,
            base="origin/main",
            runner=runner,
            out=output,
            integration=True,
            integration_runner=manual_review_integration,
        )
        self.assertEqual(code, 3)
        text = output.getvalue()
        self.assertIn("MANUAL_REVIEW_REQUIRED", text)
        self.assertIn("PREPUSH: FAIL", text)

    def test_run_prepush_dry_run_with_integration_never_executes_docker(self):
        self._write_core_integration_targets(self.root)

        def integration_runner(root, targets, out):
            raise AssertionError("dry-run must not execute integration")

        def runner(argv, cwd, timeout):
            raise AssertionError("dry-run must not execute commands")

        output = io.StringIO()
        code = prepush.run_prepush(
            root=self.root,
            base="origin/main",
            integration=True,
            integration_runner=integration_runner,
            runner=runner,
            dry_run=True,
            out=output,
        )
        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("PLAN docker-integration", text)
        self.assertIn("PREPUSH: DRY-RUN", text)

    def test_makefile_exposes_prepush_target_with_integration(self):
        makefile = (REPO_ROOT / "Makefile").read_text("utf-8")
        lines = makefile.splitlines()
        index = next(i for i, line in enumerate(lines) if line.startswith("prepush:"))
        recipe = []
        for line in lines[index + 1 :]:
            if line.startswith("\t"):
                recipe.append(line.strip())
            elif line.strip():
                break
        joined = " ".join(recipe)
        self.assertIn("tools/dev/prepush.py", joined)
        self.assertIn("--integration", joined)
        self.assertIn("PREPUSH_ARGS", joined)


class FakeDocker:
    """Stateful Docker CLI fake for disposable fixture lifecycle tests."""

    def __init__(self, *, fail_info=False, image_ids=None, cleanup_fail=False):
        self.calls = []
        self.containers = {}
        self.networks = {}
        self.fail_info = fail_info
        self.cleanup_fail = cleanup_fail
        self.image_ids = image_ids or {
            prepush.POSTGRES_IMAGE_REF: prepush.POSTGRES_IMAGE_ID,
            prepush.REDIS_IMAGE_REF: prepush.REDIS_IMAGE_ID,
        }
        self._next_id = 1
        self.created_container_args = []
        self.created_network_args = []

    def _new_id(self) -> str:
        value = f"{self._next_id:064x}"
        self._next_id += 1
        return value

    def seed_fixture(self, project: str, token: str, expiry: int) -> dict[str, str]:
        network_id = self._new_id()
        self.networks[network_id] = {
            "Id": network_id,
            "Name": f"{project}-net",
            "Labels": {
                "com.mjobs.dev.prepush": token,
                "com.mjobs.dev.prepush.expires": str(expiry),
                "com.mjobs.dev.prepush.project": project,
                "com.mjobs.dev.prepush.service": "network",
            },
        }
        ids = {"network": network_id}
        for service, image, port in (
            ("postgres", prepush.POSTGRES_IMAGE_ID, 55432),
            ("redis", prepush.REDIS_IMAGE_ID, 56379),
        ):
            container_id = self._new_id()
            self.containers[container_id] = {
                "Id": container_id,
                "Name": f"/{project}-{service}",
                "Image": image,
                "Config": {
                    "Labels": {
                        "com.mjobs.dev.prepush": token,
                        "com.mjobs.dev.prepush.expires": str(expiry),
                        "com.mjobs.dev.prepush.project": project,
                        "com.mjobs.dev.prepush.service": service,
                    }
                },
                "Mounts": [],
                "State": {"Status": "running"},
                "port": port,
            }
            ids[service] = container_id
        return ids

    def _completed(self, argv, code=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    def __call__(self, argv, timeout, env):
        argv = list(argv)
        self.calls.append((argv, timeout, dict(env or {})))
        if argv[:1] != ["docker"]:
            raise AssertionError(f"unexpected executable: {argv}")
        args = argv[1:]
        if args[:2] == ["info", "--format"]:
            if self.fail_info:
                return self._completed(argv, 1, "", "Cannot connect to the Docker daemon")
            return self._completed(argv, 0, "29.9.3\n")
        if args[:2] == ["image", "inspect"]:
            ref = args[-1]
            image_id = self.image_ids.get(ref)
            if not image_id:
                return self._completed(argv, 1, "", "Error: No such image")
            return self._completed(argv, 0, image_id + "\n")
        if args[:2] == ["ps", "-aq"]:
            return self._completed(argv, 0, "\n".join(self.containers) + ("\n" if self.containers else ""))
        if args[:2] == ["inspect", "--format"]:
            ids = args[3:]
            if any(container_id not in self.containers for container_id in ids):
                return self._completed(argv, 1, "", "No such container")
            rows = []
            for container_id in ids:
                row = dict(self.containers[container_id])
                row.pop("port", None)
                rows.append(json.dumps(row))
            return self._completed(argv, 0, "\n".join(rows) + "\n")
        if args[:2] == ["network", "ls"]:
            return self._completed(argv, 0, "\n".join(self.networks) + ("\n" if self.networks else ""))
        if args[:2] == ["network", "inspect"]:
            ids = args[4:]
            if any(network_id not in self.networks for network_id in ids):
                return self._completed(argv, 1, "", "No such network")
            rows = [json.dumps(self.networks[network_id]) for network_id in ids]
            return self._completed(argv, 0, "\n".join(rows) + "\n")
        if args[:2] == ["network", "create"]:
            self.created_network_args.append(argv)
            network_id = self._new_id()
            labels = {}
            name = args[-1]
            for position, token in enumerate(args):
                if token == "--label" and position + 1 < len(args):
                    key, _, value = args[position + 1].partition("=")
                    labels[key] = value
            self.networks[network_id] = {"Id": network_id, "Name": name, "Labels": labels}
            return self._completed(argv, 0, network_id + "\n")
        if args[:1] == ["create"]:
            self.created_container_args.append(argv)
            name = args[args.index("--name") + 1]
            labels = {}
            for position, token in enumerate(args):
                if token == "--label" and position + 1 < len(args):
                    key, _, value = args[position + 1].partition("=")
                    labels[key] = value
            image = next(token for token in args if token.startswith("sha256:"))
            service = labels["com.mjobs.dev.prepush.service"]
            port = 55432 if service == "postgres" else 56379
            container_id = self._new_id()
            self.containers[container_id] = {
                "Id": container_id,
                "Name": f"/{name}",
                "Image": image,
                "Config": {"Labels": labels},
                "Mounts": [],
                "State": {"Status": "created"},
                "port": port,
            }
            return self._completed(argv, 0, container_id + "\n")
        if args[:1] == ["start"]:
            container_id = args[1]
            if container_id not in self.containers:
                return self._completed(argv, 1, "", "No such container")
            self.containers[container_id]["State"]["Status"] = "running"
            return self._completed(argv, 0, container_id + "\n")
        if args[:1] == ["port"]:
            container_id = args[1]
            if container_id not in self.containers:
                return self._completed(argv, 1, "", "No such container")
            return self._completed(argv, 0, f"127.0.0.1:{self.containers[container_id]['port']}\n")
        if args[:1] == ["exec"]:
            joined = " ".join(args)
            if "psql" in joined and "SELECT 1" in joined:
                return self._completed(argv, 0, "1\n")
            if "psql" in joined and "CREATE DATABASE" in joined:
                return self._completed(argv, 0, "CREATE DATABASE\n")
            if "redis-cli" in joined and "ping" in joined:
                return self._completed(argv, 0, "PONG\n")
            return self._completed(argv, 1, "", "unexpected exec")
        if args[:1] == ["rm"]:
            if self.cleanup_fail:
                return self._completed(argv, 1, "", "synthetic rm failure")
            ids = args[args.index("--volumes") + 1 :]
            for container_id in ids:
                self.containers.pop(container_id, None)
            return self._completed(argv, 0, "\n".join(ids) + "\n")
        if args[:2] == ["network", "rm"]:
            if self.cleanup_fail:
                return self._completed(argv, 1, "", "synthetic network rm failure")
            for network_id in args[2:]:
                self.networks.pop(network_id, None)
            return self._completed(argv, 0, "\n".join(args[2:]) + "\n")
        return self._completed(argv, 1, "", f"unexpected docker command: {args}")


class PrepushIntegrationTests(unittest.TestCase):
    def test_run_docker_integration_lifecycle_cleans_up_and_sanitizes_env(self):
        fake_docker = FakeDocker()
        command_calls = []
        output = io.StringIO()

        def command_runner(argv, cwd, timeout, env):
            command_calls.append((list(argv), cwd, timeout, dict(env)))
            return subprocess.CompletedProcess(list(argv), 0, "7 passed in 1.23s\n", "")

        secret_token = "ghp_" + "Z" * 36
        source_env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", "C:\\Windows"),
            "DOCKER_HOST": "npipe:////./pipe/docker_engine",
            "DOCKER_CONTEXT": "desktop-linux",
            "DOCKER_CONFIG": "C:\\Users\\synthetic\\.docker",
            "DOCKER_AUTH_CONFIG": '{"auths":{"registry.invalid":{"auth":"c3ludGhldGlj"}}}',
            "DOCKER_EXTRA_SECRET": "do-not-forward",
            "GH_TOKEN": secret_token,
            "DEEPSEEK_API_KEY": "sk-" + "a1b2" * 6,
            "MJOBS_DATABASE_URL": "postgresql://user:pass@prod.invalid/mjobs",
        }
        targets = prepush.resolve_integration_targets(REPO_ROOT)
        ok, detail, failure = prepush.run_docker_integration(
            REPO_ROOT,
            targets,
            out=output,
            docker_runner=fake_docker,
            command_runner=command_runner,
            spawn_watchdog=False,
            tcp_probe=lambda address, timeout: None,
            docker_env_source=source_env,
        )
        self.assertTrue(ok, failure)
        self.assertEqual(failure, "")
        self.assertIn("PostgreSQL 17 + Redis 7", detail)
        self.assertIn("7 passed", detail)
        self.assertEqual(fake_docker.containers, {})
        self.assertEqual(fake_docker.networks, {})
        self.assertEqual(len(command_calls), 1)
        argv, cwd, _timeout, child_env = command_calls[0]
        self.assertEqual(cwd, REPO_ROOT.resolve())
        self.assertEqual(argv[:4], [sys.executable, "-m", "pytest", "-q"])
        self.assertEqual(argv[4:], targets)
        self.assertEqual(
            child_env["MJOBS_TEST_POSTGRES_URL"],
            "postgresql+psycopg://mjobs:"
            + child_env["PGPASSWORD"]
            + "@127.0.0.1:55432/mjobs_test",
        )
        self.assertEqual(child_env["MJOBS_REDIS_URL"], "redis://127.0.0.1:56379/0")
        self.assertEqual(child_env["MJOBS_T11_REDIS_URL"], "redis://127.0.0.1:56379/14")
        self.assertEqual(child_env["MJOBS_AI_REDIS_TEST_URL"], "redis://127.0.0.1:56379/15")
        for forbidden in (
            "GH_TOKEN",
            "DEEPSEEK_API_KEY",
            "MJOBS_DATABASE_URL",
            "DOCKER_AUTH_CONFIG",
            "DOCKER_EXTRA_SECRET",
        ):
            self.assertNotIn(forbidden, child_env)
        self.assertNotIn(secret_token, output.getvalue())
        password = child_env["PGPASSWORD"]
        self.assertNotIn(password, output.getvalue())
        for argv, _timeout, env in fake_docker.calls:
            self.assertNotIn(password, " ".join(argv))
            self.assertNotIn("DOCKER_AUTH_CONFIG", env)
            self.assertNotIn("DOCKER_EXTRA_SECRET", env)
            if argv[1:2] == ["create"] and any(arg.endswith("-postgres") for arg in argv):
                self.assertEqual(env.get("POSTGRES_PASSWORD"), password)
                self.assertNotIn("PGPASSWORD", env)
            elif argv[1:2] == ["exec"] and "psql" in argv:
                self.assertEqual(env.get("PGPASSWORD"), password)
                self.assertNotIn("POSTGRES_PASSWORD", env)
            else:
                self.assertNotIn("POSTGRES_PASSWORD", env)
                self.assertNotIn("PGPASSWORD", env)
        network_ls_calls = [
            argv for argv, _timeout, _env in fake_docker.calls
            if argv[1:3] == ["network", "ls"]
        ]
        self.assertTrue(network_ls_calls)
        self.assertTrue(all("--no-trunc" in argv for argv in network_ls_calls))
        self.assertEqual(len(fake_docker.created_container_args), 2)
        self.assertEqual(len(fake_docker.created_network_args), 1)
        for argv in fake_docker.created_container_args:
            self.assertIn("--restart", argv)
            self.assertEqual(argv[argv.index("--restart") + 1], "no")
            self.assertIn("--publish", argv)
            self.assertNotIn("--volume", argv)
        rm_calls = [argv for argv, _timeout, _env in fake_docker.calls if argv[1:2] == ["rm"]]
        network_rm_calls = [
            argv for argv, _timeout, _env in fake_docker.calls if argv[1:3] == ["network", "rm"]
        ]
        self.assertEqual(len(rm_calls), 1)
        self.assertEqual(len(network_rm_calls), 1)

    def test_run_docker_integration_failure_redacts_and_still_cleans_up(self):
        fake_docker = FakeDocker()
        output = io.StringIO()
        captured_env: dict[str, str] = {}

        def command_runner(argv, cwd, timeout, env):
            captured_env.update(env)
            secret = "ghp_" + "A" * 36
            return subprocess.CompletedProcess(
                list(argv),
                1,
                f"failed with {secret} password={env['PGPASSWORD']} url={env['MJOBS_TEST_POSTGRES_URL']}\n",
                "",
            )

        ok, _detail, failure = prepush.run_docker_integration(
            REPO_ROOT,
            prepush.resolve_integration_targets(REPO_ROOT),
            out=output,
            docker_runner=fake_docker,
            command_runner=command_runner,
            spawn_watchdog=False,
            tcp_probe=lambda address, timeout: None,
            docker_env_source={"PATH": os.environ.get("PATH", "")},
        )
        self.assertFalse(ok)
        self.assertTrue(failure)
        self.assertIn("[REDACTED]", failure)
        self.assertNotIn("ghp_" + "A" * 36, failure)
        password = captured_env["PGPASSWORD"]
        self.assertNotIn(password, failure)
        self.assertNotIn("postgresql+psycopg://", failure)
        self.assertEqual(fake_docker.containers, {})
        self.assertEqual(fake_docker.networks, {})

    def test_run_docker_integration_ttl_extends_beyond_test_timeout(self):
        fake_docker = FakeDocker()
        now = 1_800_000_000
        ok, _detail, failure = prepush.run_docker_integration(
            REPO_ROOT,
            prepush.resolve_integration_targets(REPO_ROOT),
            out=io.StringIO(),
            docker_runner=fake_docker,
            command_runner=lambda argv, cwd, timeout, env: subprocess.CompletedProcess(
                list(argv), 0, "7 passed\n", ""
            ),
            spawn_watchdog=False,
            tcp_probe=lambda address, timeout: None,
            docker_env_source={"PATH": os.environ.get("PATH", "")},
            timeout_seconds=600,
            ttl_seconds=60,
            now=lambda: now,
        )
        self.assertTrue(ok, failure)
        network_args = fake_docker.created_network_args[0]
        expiry_label = next(
            arg for arg in network_args if arg.startswith("com.mjobs.dev.prepush.expires=")
        )
        expiry = int(expiry_label.split("=", 1)[1])
        self.assertGreaterEqual(expiry - now, 600 + 300)

    def test_run_docker_integration_cleanup_failure_requires_manual_review(self):
        fake_docker = FakeDocker(cleanup_fail=True)
        output = io.StringIO()

        def command_runner(argv, cwd, timeout, env):
            return subprocess.CompletedProcess(list(argv), 0, "7 passed\n", "")

        with self.assertRaises(prepush.ManualReviewRequired) as captured:
            prepush.run_docker_integration(
                REPO_ROOT,
                prepush.resolve_integration_targets(REPO_ROOT),
                out=output,
                docker_runner=fake_docker,
                command_runner=command_runner,
                spawn_watchdog=False,
                tcp_probe=lambda address, timeout: None,
                docker_env_source={"PATH": os.environ.get("PATH", "")},
            )
        message = str(captured.exception)
        self.assertIn("MANUAL_REVIEW_REQUIRED", message)
        self.assertIn("mjobs-prepush-", message)
        self.assertIn("do not prune", message)

    def test_run_docker_integration_refuses_unavailable_docker_and_wrong_images(self):
        output = io.StringIO()
        fake_docker = FakeDocker(fail_info=True)
        ok, _detail, failure = prepush.run_docker_integration(
            REPO_ROOT,
            prepush.resolve_integration_targets(REPO_ROOT),
            out=output,
            docker_runner=fake_docker,
            command_runner=lambda *args: self.fail("Docker unavailable must not run tests"),
            spawn_watchdog=False,
            tcp_probe=lambda address, timeout: None,
            docker_env_source={"PATH": os.environ.get("PATH", "")},
        )
        self.assertFalse(ok)
        self.assertIn("Docker", failure)
        self.assertEqual(fake_docker.created_container_args, [])

        wrong_images = FakeDocker(
            image_ids={
                prepush.POSTGRES_IMAGE_REF: prepush.POSTGRES_IMAGE_ID,
                prepush.REDIS_IMAGE_REF: "sha256:" + "0" * 64,
            }
        )
        ok, _detail, failure = prepush.run_docker_integration(
            REPO_ROOT,
            prepush.resolve_integration_targets(REPO_ROOT),
            out=io.StringIO(),
            docker_runner=wrong_images,
            command_runner=lambda *args: self.fail("wrong image must not run tests"),
            spawn_watchdog=False,
            tcp_probe=lambda address, timeout: None,
            docker_env_source={"PATH": os.environ.get("PATH", "")},
        )
        self.assertFalse(ok)
        self.assertIn("digest", failure.lower())
        self.assertEqual(wrong_images.created_container_args, [])

    def test_run_docker_integration_sweeps_only_expired_prepush_fixtures(self):
        fake_docker = FakeDocker()
        now = 1_800_000_000
        old_project = "mjobs-prepush-aaaaaaaaaaaa"
        old_token = "c" * 32
        old_expiry = now - 60
        old_ids = fake_docker.seed_fixture(old_project, old_token, old_expiry)
        fresh_project = "mjobs-prepush-bbbbbbbbbbbb"
        fresh_token = "d" * 32
        fresh_expiry = now + 3600
        fake_docker.seed_fixture(fresh_project, fresh_token, fresh_expiry)
        output = io.StringIO()
        ok, _detail, failure = prepush.run_docker_integration(
            REPO_ROOT,
            prepush.resolve_integration_targets(REPO_ROOT),
            out=output,
            docker_runner=fake_docker,
            command_runner=lambda argv, cwd, timeout, env: subprocess.CompletedProcess(
                list(argv), 0, "7 passed\n", ""
            ),
            spawn_watchdog=False,
            tcp_probe=lambda address, timeout: None,
            docker_env_source={"PATH": os.environ.get("PATH", "")},
            now=lambda: now,
        )
        self.assertTrue(ok, failure)
        remaining_tokens = {
            row["Config"]["Labels"]["com.mjobs.dev.prepush"]
            for row in fake_docker.containers.values()
        }
        self.assertEqual(remaining_tokens, {fresh_token})
        remaining_networks = {
            row["Labels"]["com.mjobs.dev.prepush"]
            for row in fake_docker.networks.values()
        }
        self.assertEqual(remaining_networks, {fresh_token})
        self.assertTrue(set(old_ids.values()).isdisjoint(fake_docker.containers))
        self.assertTrue(old_ids["network"] not in fake_docker.networks)
        # Clean up the fresh synthetic seed so nothing is left behind in the fake.
        for container_id in list(fake_docker.containers):
            del fake_docker.containers[container_id]
        fake_docker.networks.clear()

    def test_reap_fixture_removes_only_matching_token_and_fails_closed(self):
        fake_docker = FakeDocker()
        project = "mjobs-prepush-cccccccccccc"
        token = "e" * 32
        expiry = 1_800_000_000
        fake_docker.seed_fixture(project, token, expiry)
        prepush.reap_fixture(
            project,
            expiry,
            token=token,
            docker_runner=fake_docker,
            docker_env_source={"PATH": os.environ.get("PATH", "")},
            sleep=lambda seconds: None,
            now=lambda: expiry,
        )
        self.assertEqual(fake_docker.containers, {})
        self.assertEqual(fake_docker.networks, {})

        fake_docker.seed_fixture(project, token, expiry)
        prepush.reap_fixture(
            project,
            expiry,
            token="f" * 32,
            docker_runner=fake_docker,
            docker_env_source={"PATH": os.environ.get("PATH", "")},
            sleep=lambda seconds: None,
            now=lambda: expiry,
        )
        self.assertEqual(len(fake_docker.containers), 2)
        failing = FakeDocker(cleanup_fail=True)
        failing.seed_fixture(project, token, expiry)
        with self.assertRaises(prepush.ManualReviewRequired):
            prepush.reap_fixture(
                project,
                expiry,
                token=token,
                docker_runner=failing,
                docker_env_source={"PATH": os.environ.get("PATH", "")},
                sleep=lambda seconds: None,
                now=lambda: expiry,
            )


if __name__ == "__main__":
    unittest.main()
