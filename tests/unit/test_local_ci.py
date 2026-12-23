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
        )
        joined = " ".join(command)
        self.assertIn("--container-daemon-socket -", joined)
        self.assertIn("--container-options-policy restrict", joined)
        self.assertIn("--pull=false", joined)
        self.assertIn("--container-options --cpus=2 --memory=4g", joined)
        self.assertIn("--matrix shard:2", joined)
        self.assertIn("--no-cache-server", joined)
        self.assertIn("--rm", joined)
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
            (staged / "tracked.txt").write_text("old", encoding="utf-8")
            (staged / "deleted.txt").write_text("gone", encoding="utf-8")
            (repo / "deleted.txt").unlink(missing_ok=True)

            def fake_git(target: Path, *args: str, check: bool = True) -> str:
                self.assertEqual(target, repo)
                if args[0] == "diff":
                    return "tracked.txt\0deleted.txt\0"
                if args[0] == "ls-files":
                    return "new.txt\0"
                raise AssertionError(f"unexpected git args {args}")

            with mock.patch.object(local_ci, "_git", side_effect=fake_git):
                local_ci._overlay_worktree(repo, staged)
            self.assertEqual((staged / "tracked.txt").read_text("utf-8"), "changed")
            self.assertEqual((staged / "new.txt").read_text("utf-8"), "new")
            self.assertFalse((staged / "deleted.txt").exists())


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
