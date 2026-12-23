"""No-Docker tests for the Stage 1 local CI wrapper."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

from tools.dev import local_ci


ROOT = Path(__file__).resolve().parents[2]


class LocalCiExpressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.context = {
            "github": {"sha": "a" * 40, "event": {}},
            "matrix": {"shard": 2},
            "strategy": {"job-total": 8},
            "inputs": {"postgres_template": False},
            "steps": {"pinned": {"outputs": {"revision": "b" * 40}}},
            "env": {"HEAVY": "true", "DRAFT": "false"},
            "runner": {"os": "Linux"},
        }
        self.state = local_ci._ExprState()

    def test_render_github_and_matrix_expressions(self) -> None:
        self.assertEqual(local_ci.render("${{ matrix.shard }}", self.context, self.state), "2")
        self.assertEqual(
            local_ci.render("${{ github.event.pull_request.head.sha || github.sha }}", self.context, self.state),
            "a" * 40,
        )
        self.assertEqual(
            local_ci.render("${{ inputs.postgres_template && '1' || '0' }}", self.context, self.state),
            "0",
        )
        self.assertEqual(
            local_ci.render("${{ steps.pinned.outputs.revision }}", self.context, self.state),
            "b" * 40,
        )
        self.assertEqual(local_ci.render("prefix-${{ strategy.job-total }}-${{ matrix.shard }}",
                                         self.context, self.state),
                         "prefix-8-2")

    def test_condition_truthiness_and_helpers(self) -> None:
        self.assertTrue(local_ci.should_run(
            {"if": "env.HEAVY == 'true' && env.DRAFT != 'true'"}, self.context, self.state))
        self.assertFalse(local_ci.should_run(
            {"if": "env.HEAVY == 'false'"}, self.context, self.state))
        self.assertTrue(local_ci.should_run({"if": "always()"}, self.context,
                                            local_ci._ExprState(failed=True)))
        self.assertEqual(local_ci.render("${{ format('shard-{0}', matrix.shard) }}",
                                         self.context, self.state), "shard-2")
        self.assertFalse(local_ci.should_run(
            {"if": "contains(github.event.pull_request.labels.*.name, 'audit-go')"},
            self.context, self.state,
        ))

    def test_render_leaves_plain_text(self) -> None:
        self.assertEqual(local_ci.render("plain text", self.context, self.state), "plain text")


class LocalCiParsingTests(unittest.TestCase):
    def test_parse_env_lines_including_multiline(self) -> None:
        text = "A=1\nB=two words\nC<<EOF\nline 1\nline 2\nEOF\nD=after\n"
        self.assertEqual(
            local_ci._parse_env_lines(text),
            {"A": "1", "B": "two words", "C": "line 1\nline 2", "D": "after"},
        )

    def test_parse_env_lines_handles_bom(self) -> None:
        self.assertEqual(local_ci._parse_env_lines("\ufeffrevision=" + "c" * 40),
                         {"revision": "c" * 40})

    def test_every_registered_job_exists_in_its_workflow(self) -> None:
        for name, spec in local_ci.JOBS.items():
            with self.subTest(job=name):
                _, job = local_ci.load_workflow_job(ROOT, spec)
                self.assertIsInstance(job.get("steps"), list)
                self.assertIsNotNone(job.get("runs-on"))

    def test_aliases_and_not_reproducible_entries_are_consistent(self) -> None:
        self.assertIs(local_ci.JOBS[local_ci.ALIASES["windows"]], local_ci.JOBS["fleet"])
        self.assertIs(local_ci.JOBS[local_ci.ALIASES["repository"]], local_ci.JOBS["policy"])
        self.assertEqual(local_ci.JOBS["integration"].engine, "direct-dind")
        for name in local_ci.NOT_REPRODUCIBLE:
            self.assertNotIn(name, local_ci.ALIASES)
        for name in ("beetlejuice",):
            with self.assertRaises(local_ci.LocalCiError):
                local_ci._resolve_job(name)
        with self.assertRaises(local_ci.LocalCiError):
            local_ci._resolve_job("dependency-review")


class LocalCiSafetyTests(unittest.TestCase):
    def test_act_command_disables_docker_socket_and_restricts_options(self) -> None:
        stage = Path("C:/stage")
        spec = local_ci.JOBS["browser"]
        command = local_ci.build_act_command(
            "act.exe", stage, spec, local_ci.DEFAULT_IMAGE, 2,
            Path("C:/artifacts"), cpus="2", memory="4g", artifact_port=45678,
            io_dir=Path("C:/act-io"),
        )
        joined = " ".join(command)
        self.assertIn("--container-daemon-socket -", joined)
        self.assertIn("--container-options-policy restrict", joined)
        self.assertIn("--pull=false", joined)
        self.assertIn("--container-options --cpus=2 --memory=4g", joined)
        self.assertIn("--matrix shard:2", joined)
        self.assertIn("--no-cache-server", joined)
        self.assertIn("--rm", joined)
        for flag, name in (("--secret-file", "secrets"), ("--var-file", "vars"),
                           ("--env-file", "env"), ("--input-file", "input")):
            index = command.index(flag)
            self.assertEqual(Path(command[index + 1]).name, name)
        self.assertNotIn("docker.sock", joined)
        self.assertNotIn("/var/run/docker", joined)

    def test_act_command_has_no_matrix_for_non_matrix_job(self) -> None:
        command = local_ci.build_act_command(
            "act.exe", Path("C:/stage"), local_ci.JOBS["python"],
            local_ci.DEFAULT_IMAGE, 0, Path("C:/artifacts"), artifact_port=45678,
        )
        self.assertNotIn("--matrix", command)

    def test_busy_small_runner_detection_uses_worker_process(self) -> None:
        def fake_docker(*args: str, **kwargs: object):
            result = mock.Mock()
            result.returncode = 0
            if args[:1] == ("ps",):
                result.stdout = "id1\tzoomies-2vcpu-4gb-a\nid2\tzoomies-2vcpu-4gb-b\n"
            elif args[:1] == ("stats",):
                result.stdout = "zoomies-2vcpu-4gb-a\t0.00%\nzoomies-2vcpu-4gb-b\t1.00%\n"
            elif args[:2] == ("top", "id1"):
                result.stdout = "PID COMMAND\n1 Runner.Listener\n2 Runner.Worker\n"
            elif args[:2] == ("top", "id2"):
                result.stdout = "PID COMMAND\n1 Runner.Listener\n"
            else:
                result.stdout = ""
            return result

        with mock.patch.object(local_ci, "_docker", side_effect=fake_docker):
            self.assertEqual(local_ci.small_runner_load(), (2, ["zoomies-2vcpu-4gb-a"]))

    def test_busy_small_runner_detection_uses_cpu_threshold(self) -> None:
        def fake_docker(*args: str, **kwargs: object):
            result = mock.Mock()
            result.returncode = 0
            if args[:1] == ("ps",):
                result.stdout = "id1\tzoomies-2vcpu-4gb-a\n"
            elif args[:1] == ("stats",):
                result.stdout = "zoomies-2vcpu-4gb-a\t25.00%\n"
            elif args[:2] == ("top", "id1"):
                result.stdout = "PID COMMAND\n1 Runner.Listener\n"
            else:
                result.stdout = ""
            return result

        with mock.patch.object(local_ci, "_docker", side_effect=fake_docker):
            self.assertEqual(local_ci.small_runner_load(), (1, ["zoomies-2vcpu-4gb-a"]))

    def test_credential_steps_are_skipped(self) -> None:
        step = {"name": "online check", "run": "echo hi", "env": {"GH_TOKEN": "${{ github.token }}"}}
        self.assertTrue(local_ci._step_needs_credentials(step, {}, local_ci._ExprState()))
        self.assertFalse(local_ci._step_needs_credentials({"name": "plain", "run": "echo hi"},
                                                          {}, local_ci._ExprState()))
        compose_step = {
            "name": "Assign project",
            "run": "python -c 'import secrets; print(secrets.token_hex(6))'",
        }
        self.assertFalse(local_ci._step_needs_credentials(
            compose_step, {}, local_ci._ExprState()))
        secret_step = {"name": "review", "env": {"KEY": "${{ secrets.API_KEY }}"}}
        self.assertTrue(local_ci._step_needs_credentials(
            secret_step, {}, local_ci._ExprState()))

    def test_cleanup_verifies_token_before_removal(self) -> None:
        calls: list[tuple[str, ...]] = []

        def fake_docker(*args: str, **kwargs: object):
            calls.append(args)
            result = mock.Mock()
            result.returncode = 0
            if args[:1] == ("inspect",):
                result.stdout = "different-token\n"
            else:
                result.stdout = ""
            return result

        with mock.patch.object(local_ci, "_docker", side_effect=fake_docker):
            problems = local_ci._remove_exact(["containeraaa"], ["networkaaa"], "my-token")
        self.assertEqual(
            problems,
            ["ownership mismatch for container containeraaa",
             "ownership mismatch for network networkaaa"],
        )
        self.assertFalse(any(call[:1] == ("rm",) for call in calls))


class LocalCiStagingTests(unittest.TestCase):
    def test_overlay_copies_modified_and_untracked_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            repo = base / "repo"
            staged = base / "staged"
            repo.mkdir()
            staged.mkdir()
            (repo / "tracked.txt").write_text("changed", encoding="utf-8")
            (repo / "new.txt").write_text("new", encoding="utf-8")
            (repo / ".secrets").write_text("synthetic-secret", encoding="utf-8")
            (repo / ".vars").write_text("synthetic-var", encoding="utf-8")
            (repo / ".env").write_text("SYNTHETIC=1", encoding="utf-8")
            (repo / ".env.local").write_text("SYNTHETIC=2", encoding="utf-8")
            (staged / "tracked.txt").write_text("old", encoding="utf-8")
            (staged / "deleted.txt").write_text("gone", encoding="utf-8")
            (repo / "deleted.txt").unlink(missing_ok=True)

            def fake_git(target: Path, *args: str, check: bool = True) -> str:
                self.assertEqual(target, repo)
                if args[0] == "diff":
                    return "tracked.txt\0deleted.txt\0"
                if args[0] == "ls-files":
                    return "new.txt\0.secrets\0.vars\0.env\0.env.local\0"
                raise AssertionError(f"unexpected git args {args}")

            with mock.patch.object(local_ci, "_git", side_effect=fake_git):
                local_ci._overlay_worktree(repo, staged)
            self.assertEqual((staged / "tracked.txt").read_text("utf-8"), "changed")
            self.assertEqual((staged / "new.txt").read_text("utf-8"), "new")
            self.assertFalse((staged / "deleted.txt").exists())
            for sensitive in (".secrets", ".vars", ".env", ".env.local"):
                self.assertFalse((staged / sensitive).exists())


class LocalCiDirectReportingTests(unittest.TestCase):
    def test_windows_child_environment_is_allowlisted(self) -> None:
        merged = {"PATH": r"C:\safe\bin;c:\windows\system32", "GITHUB_SHA": "a" * 40,
                  "CI": "true"}
        host = {"SystemRoot": r"C:\Windows", "PATHEXT": ".CMD;.EXE",
                "MY_SECRET_TOKEN": "do-not-leak", "PATH": r"C:\leak\path"}
        env = local_ci._windows_child_env(merged, host)
        self.assertEqual(env["SystemRoot"], r"C:\Windows")
        self.assertEqual(env["PATHEXT"], ".CMD;.EXE")
        self.assertEqual(env["GITHUB_SHA"], "a" * 40)
        self.assertEqual(env["PATH"], r"C:\safe\bin;c:\windows\system32")
        self.assertNotIn("MY_SECRET_TOKEN", env)

    def test_direct_execute_steps_marks_skipped_steps_and_timestamps(self) -> None:
        class FakeContext(local_ci._DirectContext):
            def __init__(self, stage: Path, options: mock.Mock, report: local_ci.RunReport,
                         log_path: Path):
                super().__init__(stage, local_ci.JOBS["docs"], options, report, log_path,
                                 "a" * 40, "test", {})
                self.scripts: list[tuple[str, float | None]] = []
                self.timeout_to_return = False

            def run_step_script(self, script: str, env: dict[str, str],
                                working_dir: str | None = None,
                                timeout: int | None = None) -> int:
                if timeout is None:
                    timeout = self.current_timeout
                self.scripts.append((script, timeout))
                return 124 if self.timeout_to_return else 0

            def read_env_files(self) -> None:
                return

            def truncate_output(self) -> None:
                return

        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp)
            options = mock.Mock(event_ref="", engine=None)
            report = local_ci.RunReport(
                job="docs", workflow="pages.yml", job_id="build", engine="direct",
                head="a" * 40, branch="test", base="a" * 40, image="image", started_at="now",
            )
            ctx = FakeContext(stage, options, report, stage / "run.log")
            job = {
                "timeout-minutes": 10,
                "steps": [
                    {"uses": "actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803"},
                    {"uses": "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"},
                    {"name": "build", "run": "echo build"},
                    {"name": "skipped", "if": "false", "run": "echo no"},
                ],
            }
            rc = local_ci._execute_steps(ctx, job, report)
            self.assertEqual(rc, 0)
            by_name = {step.name: step.status for step in report.steps}
            self.assertEqual(by_name["Use actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803"], "SKIPPED")
            self.assertEqual(by_name["Use actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"], "SKIPPED")
            self.assertEqual(by_name["build"], "PASS")
            self.assertEqual(by_name["skipped"], "SKIPPED")
            self.assertEqual(ctx.scripts[0][1] is not None, True)
            # A timed-out step is never reported PASS.
            ctx.timeout_to_return = True
            report2 = local_ci.RunReport(
                job="docs", workflow="pages.yml", job_id="build", engine="direct",
                head="a" * 40, branch="test", base="a" * 40, image="image", started_at="now",
            )
            rc2 = local_ci._execute_steps(ctx, {"timeout-minutes": 10,
                                                "steps": [{"name": "slow", "run": "sleep"}]}, report2)
            self.assertEqual(rc2, 1)
            self.assertEqual(report2.steps[-1].status, "TIMEOUT")


class LocalCiArtifactTests(unittest.TestCase):
    def test_collects_junit_counts_from_act_artifact_zip(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            archive = directory / "1" / "unit-results" / "unit-results.zip"
            archive.parent.mkdir(parents=True)
            xml = (
                '<?xml version="1.0"?><testsuites><testsuite tests="3">'
                '<testcase name="a"/><testcase name="b"><skipped/></testcase>'
                '<testcase name="c"><failure/></testcase></testsuite></testsuites>'
            )
            with zipfile.ZipFile(archive, "w") as package:
                package.writestr("unit.xml", xml)
            report = local_ci.RunReport(
                job="python", workflow="ci.yml", job_id="python", engine="act",
                head="a" * 40, branch="test", base="a" * 40, image="image", started_at="now",
            )
            counts = local_ci._collect_junit_counts(directory, report)
        self.assertEqual(
            counts,
            {"1/unit-results/unit-results.zip!unit.xml":
             {"tests": 3, "failures": 1, "errors": 0, "skipped": 1}},
        )
        self.assertIn("1/unit-results/unit-results.zip", report.artifacts)


if __name__ == "__main__":
    unittest.main()
