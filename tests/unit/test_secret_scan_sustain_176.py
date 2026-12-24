from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tempfile
import tarfile
import unittest
from unittest.mock import patch

import yaml

from tools.ci import check_repository
from tools.ci import secret_scan


SYNTHETIC_CANARY = "SYNTHETIC_SECRET_CANARY_176"
ROOT = Path(__file__).resolve().parents[2]


class _Response:
    def __init__(self, payload: bytes):
        self.payload = payload
        self.read_limits: list[int] = []

    def __enter__(self):
        return self

    def __exit__(self, _type, _value, _traceback):
        return False

    def read(self, limit: int) -> bytes:
        self.read_limits.append(limit)
        return self.payload[:limit]


def _archive(*, member_type: bytes = tarfile.REGTYPE) -> bytes:
    payload = b"synthetic scanner executable"
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as package:
        member = tarfile.TarInfo("gitleaks")
        member.type = member_type
        member.mode = 0o700
        if member_type == tarfile.REGTYPE:
            member.size = len(payload)
            package.addfile(member, io.BytesIO(payload))
        else:
            member.linkname = "elsewhere"
            package.addfile(member)
    return stream.getvalue()


class SecretScanSustain176Tests(unittest.TestCase):
    def _root(self, directory: str, archive: bytes, *, floor: str | None = None) -> Path:
        root = Path(directory)
        (root / ".github").mkdir(parents=True, exist_ok=True)
        config = {
            "version": "0.0.176",
            "archive": "synthetic-scanner.tar.gz",
            "sha256": hashlib.sha256(archive).hexdigest(),
        }
        if floor is not None:
            config["main_history_floor"] = floor
        (root / ".github/secret-scanner.json").write_text(json.dumps(config), encoding="utf-8")
        (root / ".gitleaksignore").write_text("", encoding="utf-8")
        return root

    def _git(self, root: Path, *arguments: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=MJobs fixture",
             "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", *arguments],
            cwd=root, check=True, capture_output=True, text=True, timeout=10,
        ).stdout.strip()

    def _init_repo(self, root: Path) -> None:
        self._git(root, "init", "--initial-branch=main")

    def _commit_file(self, root: Path, name: str, content: str, message: str) -> str:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self._git(root, "add", name)
        self._git(root, "commit", "-m", message)
        return self._git(root, "rev-parse", "HEAD")

    def _scanner_command(self, root: Path, archive: bytes, env: dict[str, str]) -> list[str]:
        observed: dict[str, object] = {}
        real_run = subprocess.run

        def fake_run(command, **kwargs):
            if command[0] == "git":
                return real_run(command, **kwargs)
            observed["command"] = command
            report = Path(command[command.index("--report-path") + 1])
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text("[]", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0)

        with patch.object(secret_scan, "ROOT", root), patch.object(
                secret_scan.platform, "system", return_value="Linux"), patch.object(
                secret_scan.platform, "machine", return_value="x86_64"), patch.object(
                secret_scan, "urlopen", return_value=_Response(archive)), patch.object(
                secret_scan.subprocess, "run", side_effect=fake_run), redirect_stdout(io.StringIO()):
            self.assertEqual(secret_scan.main(env), 0)
        return observed["command"]

    @staticmethod
    def _log_opts(command: list[str]) -> str:
        return next(value.removeprefix("--log-opts=") for value in command if value.startswith("--log-opts="))

    def test_main_confines_child_output_and_retains_only_redacted_report(self):
        archive = _archive()
        response = _Response(archive)
        observed: dict[str, object] = {}
        real_run = subprocess.run

        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            base = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            config = json.loads((root / ".github/secret-scanner.json").read_text("utf-8"))
            config["main_history_floor"] = base
            (root / ".github/secret-scanner.json").write_text(json.dumps(config), encoding="utf-8")
            head = self._commit_file(root, "config-change.txt", "configuration\n", "Synthetic main change")

            def fake_run(command, **kwargs):
                if command[0] == "git":
                    return real_run(command, **kwargs)
                observed["command"] = command
                observed["kwargs"] = kwargs
                if kwargs.get("stdout") is None:
                    print(SYNTHETIC_CANARY)
                if kwargs.get("stderr") is None:
                    print(SYNTHETIC_CANARY, file=__import__("sys").stderr)
                report = Path(command[command.index("--report-path") + 1])
                report.write_text('[{"Secret":"REDACTED"}]', encoding="utf-8")
                return subprocess.CompletedProcess(command, 0)

            stdout = io.StringIO()
            stderr = io.StringIO()
            env = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_SHA": head}
            with patch.object(secret_scan, "ROOT", root), patch.object(
                    secret_scan.platform, "system", return_value="Linux"), patch.object(
                    secret_scan.platform, "machine", return_value="x86_64"), patch.object(
                    secret_scan, "urlopen", return_value=response) as download, patch.object(
                    secret_scan.subprocess, "run", side_effect=fake_run), redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(secret_scan.main(env), 0)

            command = observed["command"]
            kwargs = observed["kwargs"]
            self.assertEqual(download.call_args.kwargs, {"timeout": 60})
            self.assertEqual(response.read_limits, [50 * 1024 * 1024 + 1])
            self.assertIn(f"--log-opts={base}..{head}", command)
            self.assertNotIn("--log-opts=--all", command)
            self.assertIn("--redact", command)
            report_path = Path(command[command.index("--report-path") + 1])
            self.assertEqual(report_path, root / "outputs/ci/secret-scan-redacted.json")
            self.assertEqual(kwargs["timeout"], 600)
            self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
            self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(stdout.getvalue(), "Scanner result: PASS\n")
            self.assertEqual(stderr.getvalue(), "")
            self.assertNotIn(SYNTHETIC_CANARY, stdout.getvalue() + stderr.getvalue())

    def test_pull_request_mode_scans_only_the_pr_commit_range(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            base = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            self._git(root, "switch", "-c", "feature")
            feature_head = self._commit_file(root, "feature.txt", "feature\n", "Synthetic PR change")
            self._git(root, "switch", "main")
            self._git(root, "switch", "-c", "unrelated")
            unrelated = self._commit_file(root, "other.txt", "other\n", "Synthetic unrelated ref")
            self._git(root, "switch", "feature")

            env = {"GITHUB_EVENT_NAME": "pull_request", "PR_BASE_SHA": base,
                   "GITHUB_SHA": feature_head, "GITHUB_BASE_REF": "main"}
            command = self._scanner_command(root, archive, env)
            log_opts = self._log_opts(command)
            self.assertNotIn("--all", log_opts)
            self.assertEqual(log_opts, f"{base}..{feature_head}")
            commits = self._git(root, "log", "--format=%H", log_opts).splitlines()
            self.assertEqual(commits, [feature_head])
            self.assertNotIn(base, commits)
            self.assertNotIn(unrelated, commits)

    def test_pull_request_base_resolves_from_base_ref_when_explicit_sha_is_absent(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            base = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            self._git(root, "update-ref", "refs/remotes/origin/main", base)
            self._git(root, "switch", "-c", "feature")
            feature_head = self._commit_file(root, "feature.txt", "feature\n", "Synthetic PR change")
            env = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_BASE_REF": "main",
                   "GITHUB_SHA": feature_head}
            log_opts = secret_scan.resolve_log_opts(
                root, env, {"main_history_floor": base})
            self.assertEqual(log_opts, f"{base}..{feature_head}")

    def test_pull_request_base_failure_refuses_unscoped_scan(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._git(root, "init", "--initial-branch=feature")
            feature_head = self._commit_file(root, "feature.txt", "feature\n", "Synthetic feature")
            with self.assertRaisesRegex(RuntimeError, "base commit"):
                secret_scan.resolve_log_opts(
                    root, {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_SHA": feature_head}, {})

    def test_pull_request_base_ref_present_but_unresolvable_does_not_fall_back_to_origin_main(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            base = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            self._git(root, "update-ref", "refs/remotes/origin/main", base)
            self._git(root, "switch", "-c", "feature")
            feature_head = self._commit_file(root, "feature.txt", "feature\n", "Synthetic PR change")
            env = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_BASE_REF": "missing-base",
                   "GITHUB_SHA": feature_head}
            with self.assertRaisesRegex(RuntimeError, "base ref"):
                secret_scan.resolve_log_opts(root, env, {})

    def test_unresolvable_explicit_base_shas_fail_closed_even_with_origin_main(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            base = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            self._git(root, "update-ref", "refs/remotes/origin/main", base)
            self._git(root, "switch", "-c", "feature")
            feature_head = self._commit_file(root, "feature.txt", "feature\n", "Synthetic PR change")
            missing = "f" * 40
            cases = (
                ("PR_BASE_SHA", {"PR_BASE_SHA": missing}),
                ("MERGE_GROUP_BASE_SHA", {"MERGE_GROUP_BASE_SHA": missing}),
                ("payload pull_request.base.sha",
                 {"GITHUB_EVENT_NAME": "pull_request",
                  "EVENT_PAYLOAD": {"pull_request": {"base": {"sha": missing}}}}),
                ("payload merge_group.base_sha",
                 {"GITHUB_EVENT_NAME": "merge_group",
                  "EVENT_PAYLOAD": {"merge_group": {"base_sha": missing}}}),
                ("PR_BASE_SHA invalid shape", {"PR_BASE_SHA": "not-a-sha"}),
            )
            for label, case in cases:
                event_name = case.get("GITHUB_EVENT_NAME", "pull_request")
                payload = case.get("EVENT_PAYLOAD")
                env = {"GITHUB_EVENT_NAME": event_name, "GITHUB_SHA": feature_head}
                for key in ("PR_BASE_SHA", "MERGE_GROUP_BASE_SHA"):
                    if key in case:
                        env[key] = case[key]
                if payload is not None:
                    event = root / "event.json"
                    event.write_text(json.dumps(payload), encoding="utf-8")
                    env["GITHUB_EVENT_PATH"] = str(event)
                with self.subTest(case=label):
                    with self.assertRaisesRegex(RuntimeError, "explicit pull request base"):
                        secret_scan.resolve_log_opts(root, env, {})

    def test_conflicting_explicit_base_shas_fail_closed_and_agreeing_ones_resolve(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            first = self._commit_file(root, "a.txt", "a\n", "Synthetic first base")
            second = self._commit_file(root, "b.txt", "b\n", "Synthetic second base")
            self._git(root, "switch", "-c", "feature")
            feature_head = self._commit_file(root, "feature.txt", "feature\n", "Synthetic PR change")
            event = root / "event.json"
            event.write_text(
                json.dumps({"pull_request": {"base": {"sha": second}}}),
                encoding="utf-8",
            )
            env = {"GITHUB_EVENT_NAME": "pull_request", "PR_BASE_SHA": first,
                   "GITHUB_EVENT_PATH": str(event), "GITHUB_SHA": feature_head}
            with self.subTest(case="conflicting"):
                with self.assertRaisesRegex(RuntimeError, "Conflicting explicit"):
                    secret_scan.resolve_log_opts(root, env, {})
            agreeing = {"GITHUB_EVENT_NAME": "pull_request", "PR_BASE_SHA": first,
                        "GITHUB_EVENT_PATH": str(event), "GITHUB_SHA": feature_head}
            event.write_text(
                json.dumps({"pull_request": {"base": {"sha": first}}}),
                encoding="utf-8",
            )
            with self.subTest(case="agreeing"):
                self.assertEqual(
                    secret_scan.resolve_log_opts(root, agreeing, {}),
                    f"{first}..{feature_head}",
                )

    def test_pull_request_without_any_base_input_falls_back_to_origin_main(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            base = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            self._git(root, "update-ref", "refs/remotes/origin/main", base)
            self._git(root, "switch", "-c", "feature")
            feature_head = self._commit_file(root, "feature.txt", "feature\n", "Synthetic PR change")
            env = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_SHA": feature_head}
            self.assertEqual(
                secret_scan.resolve_log_opts(root, env, {}),
                f"{base}..{feature_head}",
            )

    def test_pull_request_base_equals_head_or_empty_range_refuses_scan(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            older = self._commit_file(root, "README.md", "base\n", "Synthetic older base")
            newer = self._commit_file(root, "main.txt", "main\n", "Synthetic newer base")
            with self.subTest(case="base equals head"):
                env = {"GITHUB_EVENT_NAME": "pull_request", "PR_BASE_SHA": newer,
                       "GITHUB_SHA": newer}
                with self.assertRaisesRegex(RuntimeError, "empty secret scan"):
                    secret_scan.resolve_log_opts(root, env, {})
            with self.subTest(case="zero commit range"):
                env = {"GITHUB_EVENT_NAME": "pull_request", "PR_BASE_SHA": newer,
                       "GITHUB_SHA": older}
                with self.assertRaisesRegex(RuntimeError, "no commits"):
                    secret_scan.resolve_log_opts(root, env, {})

    def test_pull_request_base_from_event_payload(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            base = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            self._git(root, "switch", "-c", "feature")
            feature_head = self._commit_file(root, "feature.txt", "feature\n", "Synthetic PR change")
            event = root / "event.json"
            event.write_text(json.dumps({"pull_request": {"base": {"sha": base}}}), encoding="utf-8")
            env = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(event),
                   "GITHUB_SHA": feature_head}
            self.assertEqual(
                secret_scan.resolve_log_opts(root, env, {}),
                f"{base}..{feature_head}",
            )

    def test_merge_group_scope_and_payload_base(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            base = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            self._git(root, "switch", "-c", "queue")
            queue_head = self._commit_file(root, "queue.txt", "queue\n", "Synthetic queue commit")
            event = root / "merge-group.json"
            event.write_text(json.dumps({"merge_group": {"base_sha": base}}), encoding="utf-8")
            env = {"GITHUB_EVENT_NAME": "merge_group", "GITHUB_EVENT_PATH": str(event),
                   "GITHUB_SHA": queue_head}
            self.assertEqual(
                secret_scan.resolve_log_opts(root, env, {}),
                f"{base}..{queue_head}",
            )
            command = self._scanner_command(root, archive, env)
            log_opts = self._log_opts(command)
            self.assertEqual(log_opts, f"{base}..{queue_head}")
            commits = self._git(root, "log", "--format=%H", log_opts).splitlines()
            self.assertEqual(commits, [queue_head])

    def test_merge_group_environment_base_sha_is_supported(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            base = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            self._git(root, "switch", "-c", "queue")
            queue_head = self._commit_file(root, "queue.txt", "queue\n", "Synthetic queue commit")
            env = {"GITHUB_EVENT_NAME": "merge_group", "MERGE_GROUP_BASE_SHA": base,
                   "GITHUB_SHA": queue_head}
            self.assertEqual(
                secret_scan.resolve_log_opts(root, env, {}),
                f"{base}..{queue_head}",
            )

    def test_provided_unresolvable_github_sha_fails_closed_instead_of_using_head(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            base = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            self._git(root, "switch", "-c", "feature")
            self._commit_file(root, "feature.txt", "feature\n", "Synthetic PR change")
            for bad in ("f" * 40, "None", "not-a-sha", "  "):
                with self.subTest(github_sha=bad):
                    env = {"GITHUB_EVENT_NAME": "pull_request", "PR_BASE_SHA": base,
                           "GITHUB_SHA": bad}
                    with self.assertRaisesRegex(RuntimeError, "GITHUB_SHA"):
                        secret_scan.resolve_log_opts(root, env, {})

    def test_absent_github_sha_uses_local_head_for_local_invocation(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            base = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            self._git(root, "switch", "-c", "feature")
            feature_head = self._commit_file(root, "feature.txt", "feature\n", "Synthetic PR change")
            env = {"GITHUB_EVENT_NAME": "pull_request", "PR_BASE_SHA": base}
            self.assertEqual(
                secret_scan.resolve_log_opts(root, env, {}),
                f"{base}..{feature_head}",
            )
            for normalized_absent in (None, ""):
                with self.subTest(github_sha=normalized_absent):
                    self.assertEqual(
                        secret_scan.resolve_log_opts(
                            root, {**env, "GITHUB_SHA": normalized_absent}, {}),
                        f"{base}..{feature_head}",
                    )

    def test_push_mode_scans_only_new_commits_on_main(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            before = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            self._git(root, "switch", "-c", "unrelated")
            unrelated = self._commit_file(root, "other.txt", "other\n", "Synthetic unrelated ref")
            self._git(root, "switch", "main")
            after = self._commit_file(root, "main.txt", "main\n", "Synthetic main push")
            env = {"GITHUB_EVENT_NAME": "push", "PUSH_BEFORE_SHA": before, "GITHUB_SHA": after}
            command = self._scanner_command(root, archive, env)
            log_opts = self._log_opts(command)
            self.assertEqual(log_opts, f"{before}..{after}")
            self.assertNotIn("--all", log_opts)
            commits = self._git(root, "log", "--format=%H", log_opts).splitlines()
            self.assertEqual(commits, [after])
            self.assertNotIn(before, commits)
            self.assertNotIn(unrelated, commits)

    def test_push_mode_without_reachable_before_falls_back_to_main_tip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, _archive())
            self._init_repo(root)
            base = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            head = self._commit_file(root, "main.txt", "main\n", "Synthetic main push")
            env = {"GITHUB_EVENT_NAME": "push", "PUSH_BEFORE_SHA": "0" * 40, "GITHUB_SHA": head}
            self.assertEqual(secret_scan.resolve_log_opts(root, env, {}), f"{base}..{head}")

    def test_zero_before_initial_root_commit_push_uses_tip_range(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, _archive())
            self._init_repo(root)
            root_head = self._commit_file(root, "README.md", "base\n", "Synthetic initial commit")
            env = {"GITHUB_EVENT_NAME": "push", "PUSH_BEFORE_SHA": "0" * 40,
                   "GITHUB_SHA": root_head}
            self.assertEqual(secret_scan.resolve_log_opts(root, env, {}), root_head)
            commits = self._git(root, "log", "--format=%H", root_head).splitlines()
            self.assertEqual(commits, [root_head])

    def test_push_force_rewrite_non_ancestor_before_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, _archive())
            self._init_repo(root)
            self._commit_file(root, "README.md", "base\n", "Synthetic base")
            self._git(root, "switch", "-c", "rewritten")
            rewritten_before = self._commit_file(root, "other.txt", "other\n", "Synthetic old tip")
            self._git(root, "switch", "main")
            head = self._commit_file(root, "main.txt", "main\n", "Synthetic pushed main head")
            env = {"GITHUB_EVENT_NAME": "push", "PUSH_BEFORE_SHA": rewritten_before,
                   "GITHUB_SHA": head}
            with self.assertRaisesRegex(RuntimeError, "not an ancestor"):
                secret_scan.resolve_log_opts(root, env, {})

    def test_push_before_and_head_equal_refuses_empty_scan(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, _archive())
            self._init_repo(root)
            head = self._commit_file(root, "main.txt", "main\n", "Synthetic main")
            env = {"GITHUB_EVENT_NAME": "push", "PUSH_BEFORE_SHA": head, "GITHUB_SHA": head}
            with self.assertRaisesRegex(RuntimeError, "empty secret scan"):
                secret_scan.resolve_log_opts(root, env, {})

    def test_push_before_from_event_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, _archive())
            self._init_repo(root)
            before = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            head = self._commit_file(root, "main.txt", "main\n", "Synthetic main push")
            event = root / "push-event.json"
            event.write_text(json.dumps({"before": before}), encoding="utf-8")
            env = {"GITHUB_EVENT_NAME": "push", "GITHUB_EVENT_PATH": str(event),
                   "GITHUB_SHA": head}
            self.assertEqual(
                secret_scan.resolve_log_opts(root, env, {}),
                f"{before}..{head}",
            )

    def test_commit_rejects_invalid_revisions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, _archive())
            self._init_repo(root)
            head = self._commit_file(root, "README.md", "base\n", "Synthetic base")
            self.assertEqual(secret_scan._commit(root, head), head)
            for bad in ("-main", "--help", "HEAD HEAD", " main", "main ", "main\n",
                        "0" * 40, "0" * 7, "", head.upper()):
                with self.subTest(revision=bad):
                    self.assertIsNone(secret_scan._commit(root, bad))

    def test_tip_range_fails_clearly_for_shallow_clone_without_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, _archive())
            self._init_repo(root)
            self._commit_file(root, "a.txt", "a\n", "Synthetic first commit")
            head = self._commit_file(root, "b.txt", "b\n", "Synthetic shallow tip")
            git_dir = Path(self._git(root, "rev-parse", "--absolute-git-dir"))
            (git_dir / "shallow").write_text(f"{head}\n", encoding="ascii")
            self.assertEqual(self._git(root, "rev-parse", "--is-shallow-repository"), "true")
            with self.assertRaisesRegex(RuntimeError, "Shallow clone"):
                secret_scan.resolve_log_opts(
                    root, {"GITHUB_EVENT_NAME": "push", "PUSH_BEFORE_SHA": "0" * 40,
                           "GITHUB_SHA": head}, {})

    def test_schedule_mode_scans_main_history_from_reviewed_floor_only(self):
        archive = _archive()
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            old = self._commit_file(root, "old.txt", "old\n", "Synthetic old main history")
            self._git(root, "switch", "-c", "pr-branch")
            fake_value = "".join(["sk", "-", "synthetic", "0123456789", "abcdef", "0123456789"])
            fake_secret_commit = self._commit_file(
                root, "fake_fixture.py", f'KEY = "{fake_value}"\n',
                "Synthetic transient PR fixture")
            self._git(root, "switch", "main")
            self._git(root, "merge", "--no-ff", "pr-branch", "-m", "Synthetic merge landing PR")
            floor = self._git(root, "rev-parse", "HEAD")
            self._git(root, "switch", "-c", "unrelated")
            unrelated = self._commit_file(root, "other.txt", "other\n", "Synthetic unrelated ref")
            self._git(root, "switch", "main")
            head = self._commit_file(root, "main.txt", "main\n", "Synthetic main change")
            config = json.loads((root / ".github/secret-scanner.json").read_text("utf-8"))
            config["main_history_floor"] = floor
            (root / ".github/secret-scanner.json").write_text(json.dumps(config), encoding="utf-8")
            env = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_SHA": head}
            self.assertEqual(secret_scan.resolve_log_opts(root, env, config), f"{floor}..{head}")

            command = self._scanner_command(root, archive, env)
            log_opts = self._log_opts(command)
            self.assertEqual(log_opts, f"{floor}..{head}")
            self.assertNotIn("--all", log_opts)
            commits = self._git(root, "log", "--format=%H", log_opts).splitlines()
            self.assertEqual(commits, [head])
            for excluded in (old, fake_secret_commit, floor, unrelated):
                self.assertNotIn(excluded, commits)

    def test_workflow_dispatch_uses_configured_floor_range(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, _archive())
            self._init_repo(root)
            floor = self._commit_file(root, "base.txt", "base\n", "Synthetic floor")
            head = self._commit_file(root, "main.txt", "main\n", "Synthetic head")
            env = {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_SHA": head}
            self.assertEqual(
                secret_scan.resolve_log_opts(root, env, {"main_history_floor": floor}),
                f"{floor}..{head}",
            )

    def test_schedule_floor_missing_empty_invalid_or_unavailable_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, _archive())
            self._init_repo(root)
            floor = self._commit_file(root, "base.txt", "base\n", "Synthetic floor")
            head = self._commit_file(root, "main.txt", "main\n", "Synthetic head")
            env = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_SHA": head}
            for config in (
                {},
                {"main_history_floor": ""},
                {"main_history_floor": "   "},
                {"main_history_floor": "not-a-sha"},
                {"main_history_floor": floor[:12]},
                {"main_history_floor": "f" * 40},
            ):
                with self.subTest(config=config):
                    with self.assertRaisesRegex(RuntimeError, "floor"):
                        secret_scan.resolve_log_opts(root, env, config)
            with self.subTest(config="environment fallback must not apply"):
                with self.assertRaisesRegex(RuntimeError, "floor"):
                    secret_scan.resolve_log_opts(
                        root, {**env, "SECRET_SCAN_MAIN_FLOOR": floor}, {})

    def test_schedule_floor_not_ancestor_of_head_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, _archive())
            self._init_repo(root)
            self._commit_file(root, "base.txt", "base\n", "Synthetic base")
            self._git(root, "switch", "-c", "unrelated")
            unrelated = self._commit_file(root, "other.txt", "other\n", "Synthetic unrelated")
            self._git(root, "switch", "main")
            head = self._commit_file(root, "main.txt", "main\n", "Synthetic main")
            env = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_SHA": head}
            with self.assertRaisesRegex(RuntimeError, "ancestor"):
                secret_scan.resolve_log_opts(root, env, {"main_history_floor": unrelated})

    def test_schedule_floor_equal_head_or_empty_range_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, _archive())
            self._init_repo(root)
            older = self._commit_file(root, "base.txt", "base\n", "Synthetic floor")
            newer = self._commit_file(root, "main.txt", "main\n", "Synthetic later main")
            with self.subTest(case="floor equals head"):
                env = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_SHA": newer}
                with self.assertRaisesRegex(RuntimeError, "empty secret scan"):
                    secret_scan.resolve_log_opts(root, env, {"main_history_floor": newer})
            with self.subTest(case="floor has zero commits reachable to older head"):
                env = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_SHA": older}
                with self.assertRaisesRegex(RuntimeError, "no commits"):
                    secret_scan.resolve_log_opts(root, env, {"main_history_floor": newer})

    def test_main_fails_closed_without_configured_floor_and_runs_no_scanner(self):
        archive = _archive()
        real_run = subprocess.run
        scanner_calls: list[list[str]] = []

        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            self._init_repo(root)
            head = self._commit_file(root, "main.txt", "main\n", "Synthetic main")
            env = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_SHA": head}

            def fake_run(command, **kwargs):
                if command[0] == "git":
                    return real_run(command, **kwargs)
                scanner_calls.append(command)
                return subprocess.CompletedProcess(command, 0)

            with patch.object(secret_scan, "ROOT", root), patch.object(
                    secret_scan.platform, "system", return_value="Linux"), patch.object(
                    secret_scan.platform, "machine", return_value="x86_64"), patch.object(
                    secret_scan, "urlopen", return_value=_Response(archive)), patch.object(
                    secret_scan.subprocess, "run", side_effect=fake_run):
                with self.assertRaisesRegex(RuntimeError, "floor"):
                    secret_scan.main(env)
            self.assertEqual(scanner_calls, [])

    def test_scanner_source_and_workflow_never_request_all_refs(self):
        source = (ROOT / "tools/ci/secret_scan.py").read_text(encoding="utf-8")
        workflow = (ROOT / ".github/workflows/secret-scan.yml").read_text(encoding="utf-8")
        self.assertNotIn("--log-opts=--all", source)
        self.assertNotRegex(source, r"--log-opts\s*=\s*--all\b")
        workflow_doc = yaml.load(workflow, Loader=yaml.BaseLoader)
        for job in workflow_doc.get("jobs", {}).values():
            for step in job.get("steps", []):
                script = str(step.get("run", ""))
                self.assertNotIn("--log-opts=--all", script)
                self.assertNotRegex(script, r"(?<![\w-])--all(?![\w-])")
        checkout = next(
            step for step in workflow_doc["jobs"]["scan"]["steps"]
            if str(step.get("uses", "")).startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["fetch-depth"], "0")
        self.assertEqual(checkout["with"]["persist-credentials"], "false")
        self.assertNotIn("DEFAULT_MAIN_HISTORY_FLOOR", source)
        self.assertNotIn("SECRET_SCAN_MAIN_FLOOR", source)

    def test_repository_scanner_config_pins_reviewed_floor_with_reason(self):
        config = json.loads((ROOT / ".github/secret-scanner.json").read_text("utf-8"))
        self.assertEqual(
            config["main_history_floor"],
            "4bc80a7600faf60d9aab90f812771c865cce4144",
        )
        self.assertIn("PR #1775", config["main_history_floor_reason"])
        self.assertTrue(config["main_history_floor_reason"].strip())

    def test_checksum_mismatch_stops_before_archive_or_execution(self):
        archive = _archive()
        response = _Response(archive + b"tampered")
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            with patch.object(secret_scan, "ROOT", root), patch.object(
                    secret_scan.platform, "system", return_value="Linux"), patch.object(
                    secret_scan.platform, "machine", return_value="x86_64"), patch.object(
                    secret_scan, "urlopen", return_value=response), patch.object(
                    secret_scan.tarfile, "open") as open_archive, patch.object(
                    secret_scan.subprocess, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "reviewed SHA-256"):
                    secret_scan.main({})
            open_archive.assert_not_called()
            run.assert_not_called()

    def test_unsafe_archive_member_type_stops_before_execution(self):
        archive = _archive(member_type=tarfile.SYMTYPE)
        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            with patch.object(secret_scan, "ROOT", root), patch.object(
                    secret_scan.platform, "system", return_value="Linux"), patch.object(
                    secret_scan.platform, "machine", return_value="x86_64"), patch.object(
                    secret_scan, "urlopen", return_value=_Response(archive)), patch.object(
                    secret_scan.subprocess, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "Unexpected scanner archive member"):
                    secret_scan.main({})
            run.assert_not_called()

    def test_oversized_archive_member_stops_before_execution(self):
        archive = _archive()
        member = tarfile.TarInfo("gitleaks")
        member.type = tarfile.REGTYPE
        member.size = 100 * 1024 * 1024 + 1

        class ParsedArchive:
            def __enter__(self):
                return self

            def __exit__(self, _type, _value, _traceback):
                return False

            def getmember(self, name):
                if name != "gitleaks":
                    raise KeyError(name)
                return member

        with tempfile.TemporaryDirectory() as directory:
            root = self._root(directory, archive)
            with patch.object(secret_scan, "ROOT", root), patch.object(
                    secret_scan.platform, "system", return_value="Linux"), patch.object(
                    secret_scan.platform, "machine", return_value="x86_64"), patch.object(
                    secret_scan, "urlopen", return_value=_Response(archive)), patch.object(
                    secret_scan.tarfile, "open", return_value=ParsedArchive()), patch.object(
                    secret_scan.subprocess, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "Unexpected scanner archive member"):
                    secret_scan.main({})
            run.assert_not_called()

    def test_repo_secret_fixtures_have_no_literal_secret_values(self):
        deepseek = (ROOT / "tests/unit/test_deepseek_pr_review.py").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{8,}", deepseek))
        self.assertIn('"".join(', deepseek)
        openai = (ROOT / "tests/unit/test_ai_providers.py").read_text(encoding="utf-8")
        banned_value = "".join(["sk", "-", "proj", "-", "test", "12345"])
        self.assertNotIn(banned_value, openai)
        self.assertIn('"".join(["sk", "-", "proj"', openai)

    def test_gitleaksignore_has_no_1775_fingerprints(self):
        ignore = (ROOT / ".gitleaksignore").read_text(encoding="utf-8")
        self.assertNotIn("c7fc777978b190bf6034636605a6333087575805", ignore)
        self.assertNotIn("tests/unit/test_deepseek_pr_review.py", ignore)
        self.assertNotIn("PR #1775", ignore)

    def test_workflow_yaml_parses_and_requests_scoped_base_inputs(self):
        path = ROOT / ".github/workflows/secret-scan.yml"
        doc = yaml.load(path.read_text("utf-8"), Loader=yaml.BaseLoader)
        self.assertIsInstance(doc, dict)
        triggers = doc["on"]
        for trigger in ("workflow_call", "push", "schedule", "workflow_dispatch"):
            self.assertIn(trigger, triggers)
        self.assertNotIn("pull_request", triggers)
        self.assertNotIn("merge_group", triggers)
        self.assertNotIn("pull_request_target", triggers)
        self.assertEqual(doc["permissions"], {"contents": "read"})
        steps = doc["jobs"]["scan"]["steps"]
        checkout = next(step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["fetch-depth"], "0")
        self.assertEqual(checkout["with"]["persist-credentials"], "false")
        scan = next(step for step in steps if step.get("run") == "python -m tools.ci.secret_scan")
        self.assertIn("PR_BASE_SHA", scan["env"])
        self.assertIn("PUSH_BEFORE_SHA", scan["env"])
        self.assertEqual(check_repository.check_workflows(ROOT), [])


if __name__ == "__main__":
    unittest.main()
