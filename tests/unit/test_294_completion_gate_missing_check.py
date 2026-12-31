"""The #294 completion gate must refuse incomplete local verification."""

from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from cli.verification_checks import checks_for, exit_status, new_report, validate_report


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("mode", ["CONNECTED", "DRY_RUN"])
def test_missing_required_local_check_cannot_report_success(mode):
    report = new_report("fixture", "revision", "hash", mode=mode)
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    assert exit_status(report) == 0
    del report["checks"][checks_for(mode)[0]]
    assert exit_status(report) != 0


@pytest.mark.parametrize("mutation", [
    "empty", "extra", "unknown_status", "unknown_mode",
    "malformed_cleanup", "null_cleanup", "unknown_cleanup_status",
    "missing_cleanup_status", "list_cleanup_status", "not_run_cleanup",
    "missing_cleanup_reason", "empty_cleanup_reason", "list_cleanup_reason",
    "whitespace_cleanup_reason", "missing_check_reason", "empty_check_reason",
    "whitespace_check_reason", "list_check_reason", "non_dict_check_row",
    "missing_check_status",
])
def test_invalid_completion_evidence_is_refused(mutation):
    report = new_report("fixture", "revision", "hash")
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    if mutation == "empty":
        report["checks"] = {}
    elif mutation == "extra":
        report["checks"]["unexpected"] = {"status": "PASS"}
    elif mutation == "unknown_status":
        report["checks"][checks_for("CONNECTED")[0]]["status"] = "UNKNOWN"
    elif mutation == "unknown_mode":
        report["execution_mode"] = "UNKNOWN"
    elif mutation == "malformed_cleanup":
        report["cleanup"] = "PASS"
    elif mutation == "null_cleanup":
        report["cleanup"] = None
    elif mutation == "unknown_cleanup_status":
        report["cleanup"] = {"status": "UNKNOWN"}
    elif mutation == "missing_cleanup_status":
        report["cleanup"] = {"reason": "synthetic"}
    elif mutation == "list_cleanup_status":
        report["cleanup"] = {"status": ["PASS"]}
    elif mutation == "not_run_cleanup":
        report["cleanup"] = {"status": "NOT_RUN", "reason": "synthetic"}
    elif mutation == "missing_cleanup_reason":
        report["cleanup"] = {"status": "PASS"}
    elif mutation == "empty_cleanup_reason":
        report["cleanup"] = {"status": "PASS", "reason": ""}
    elif mutation == "list_cleanup_reason":
        report["cleanup"] = {"status": "PASS", "reason": ["synthetic"]}
    elif mutation == "whitespace_cleanup_reason":
        report["cleanup"] = {"status": "PASS", "reason": "   "}
    elif mutation == "missing_check_reason":
        del report["checks"][checks_for("CONNECTED")[0]]["reason"]
    elif mutation == "empty_check_reason":
        report["checks"][checks_for("CONNECTED")[0]]["reason"] = ""
    elif mutation == "whitespace_check_reason":
        report["checks"][checks_for("CONNECTED")[0]]["reason"] = "   "
    elif mutation == "list_check_reason":
        report["checks"][checks_for("CONNECTED")[0]]["reason"] = ["synthetic"]
    elif mutation == "non_dict_check_row":
        report["checks"][checks_for("CONNECTED")[0]] = "PASS"
    else:
        assert mutation == "missing_check_status"
        report["checks"][checks_for("CONNECTED")[0]] = {"reason": "synthetic"}
    assert exit_status(report) == 1


def test_valid_cleanup_status_is_accepted():
    report = new_report("fixture", "revision", "hash")
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    assert exit_status(report) == 0


def test_not_run_cleanup_with_incomplete_checks_remains_partial():
    report = new_report("fixture", "revision", "hash")
    report["cleanup"] = {"status": "NOT_RUN", "reason": "synthetic"}
    assert exit_status(report) == 2


def test_child_check_reason_must_be_meaningful():
    expected = new_report("current-invocation", "revision", "hash")
    received = deepcopy(expected)
    received.update(runtime={"pid": 123, "python": sys.version.split()[0]},
                    finished_at=datetime.now(timezone.utc).isoformat())
    for row in received["checks"].values():
        row.update(status="NOT_RUN", reason="synthetic")
    received["checks"][checks_for("CONNECTED")[0]]["reason"] = "   "
    with pytest.raises(ValueError, match="invalid connected check result"):
        validate_report(received, expected, pid=123)


@pytest.mark.parametrize("cleanup", [
    "PASS", None, {"status": "PASS"}, {"status": "NOT_RUN", "reason": "synthetic"},
    {"status": "BLOCKED", "reason": "synthetic"}, {"status": "PASS", "reason": "   "},
])
def test_text_command_refuses_malformed_or_incomplete_cleanup_without_crashing(
        monkeypatch, capsys, cleanup):
    from cli import verify_readiness

    report = new_report("invocation", "revision", "hash")
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    report["cleanup"] = cleanup
    monkeypatch.setattr("cli.verification_checks.run_connected", lambda **kwargs: report)
    assert verify_readiness.main(["--connected", "--fixture"]) == 1
    output = capsys.readouterr().out
    assert "Isolated cleanup:" in output


@pytest.mark.parametrize("mutation", [
    "missing_reason", "empty_reason", "whitespace_reason", "list_reason",
    "non_dict_row", "missing_status",
])
def test_text_command_refuses_malformed_check_evidence_without_crashing(
        monkeypatch, capsys, mutation):
    from cli import verify_readiness

    report = new_report("invocation", "revision", "hash")
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    first = report["checks"][checks_for("CONNECTED")[0]]
    if mutation == "missing_reason":
        del first["reason"]
    elif mutation == "empty_reason":
        first["reason"] = ""
    elif mutation == "whitespace_reason":
        first["reason"] = "   "
    elif mutation == "list_reason":
        first["reason"] = ["synthetic"]
    elif mutation == "non_dict_row":
        report["checks"][checks_for("CONNECTED")[0]] = "PASS"
    else:
        assert mutation == "missing_status"
        del first["status"]
    monkeypatch.setattr("cli.verification_checks.run_connected", lambda **kwargs: report)
    assert verify_readiness.main(["--connected", "--fixture"]) == 1
    output = capsys.readouterr().out
    assert "malformed check evidence" in output
    assert "Isolated cleanup:" in output


@pytest.mark.parametrize("cleanup", [
    "PASS", None, {"status": "PASS"}, {"status": "NOT_RUN", "reason": "synthetic"},
    {"status": "BLOCKED", "reason": "synthetic"},
])
def test_full_completion_refuses_malformed_or_incomplete_cleanup(monkeypatch, cleanup):
    from cli import verify_readiness as cli

    revision = "a" * 40
    functional = new_report("current", revision, "inputs")
    for row in functional["checks"].values():
        row.update(status="PASS", reason="synthetic")
    functional["cleanup"] = cleanup
    runtime = {"ready": True, "checks": {}, "observed_at": "2026-12-14T00:00:00+00:00",
               "scope": "observed API runtime readiness", "api_origin": "http://127.0.0.1:18801",
               "deployment": {"commit": revision, "version": "1.0.0", "operation_mode": "PERSONAL"}}
    monkeypatch.setattr(cli, "collect_readiness", lambda *_args, **_kwargs: dict(runtime))
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (revision, "inputs"))
    monkeypatch.setattr("cli.verification_checks.run_connected", lambda **kwargs: functional)
    result = cli.run_full("http://127.0.0.1:18801", fixture=True)
    assert result["status"] == "FAIL"
    assert result["exit_code"] == 1


def test_full_text_completion_refuses_malformed_check_evidence_without_crashing(
        monkeypatch, capsys):
    from cli import verify_readiness as cli

    revision = "a" * 40
    functional = new_report("current", revision, "inputs")
    for row in functional["checks"].values():
        row.update(status="PASS", reason="synthetic")
    functional["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    del functional["checks"][checks_for("CONNECTED")[0]]["reason"]
    runtime = {"ready": True, "checks": {}, "observed_at": "2026-12-14T00:00:00+00:00",
               "scope": "observed API runtime readiness", "api_origin": "http://127.0.0.1:18801",
               "deployment": {"commit": revision, "version": "1.0.0", "operation_mode": "PERSONAL"}}
    monkeypatch.setattr(cli, "collect_readiness", lambda *_args, **_kwargs: dict(runtime))
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (revision, "inputs"))
    monkeypatch.setattr("cli.verification_checks.run_connected", lambda **kwargs: functional)
    assert cli.main(["--full", "--fixture"]) == 1
    output = capsys.readouterr().out
    assert "malformed check evidence" in output
    assert "Isolated cleanup:" in output


def test_full_completion_refuses_dry_run_functional_evidence(monkeypatch):
    """The FULL consumer must require CONNECTED evidence, not a DRY_RUN report."""
    from cli import verify_readiness as cli

    revision = "a" * 40
    functional = new_report("current", revision, "inputs", mode="DRY_RUN")
    for row in functional["checks"].values():
        row.update(status="PASS", reason="synthetic")
    functional["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    runtime = {"ready": True, "checks": {}, "deployment": {
        "commit": revision, "version": "1.0.0", "operation_mode": "PERSONAL"}}
    monkeypatch.setattr(cli, "collect_readiness", lambda *_args, **_kwargs: dict(runtime))
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (revision, "inputs"))
    monkeypatch.setattr("cli.verification_checks.run_connected", lambda **kwargs: functional)
    result = cli.run_full("http://127.0.0.1:18801", fixture=True)
    assert result["status"] == "FAIL"
    assert result["exit_code"] == 1


@pytest.mark.parametrize("corrupt", [
    {1, 2},
    b"bytes",
    float("nan"),
    float("inf"),
    {("tuple",): "value"},
])
def test_exit_status_refuses_non_json_corrupt_report(corrupt):
    report = new_report("fixture", "revision", "hash")
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    report["corrupt"] = corrupt
    assert exit_status(report) == 1


@pytest.mark.parametrize("mutation", [
    "external_submission", "wrong_schema_version", "bool_schema_version",
    "missing_scope", "missing_invocation", "missing_revision", "empty_digest",
])
def test_exit_status_refuses_inconsistent_report_encoding(mutation):
    report = new_report("fixture", "revision", "hash")
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    if mutation == "external_submission":
        report["external_submission_enabled"] = True
    elif mutation == "wrong_schema_version":
        report["schema_version"] = 1
    elif mutation == "bool_schema_version":
        report["schema_version"] = True
    elif mutation == "missing_scope":
        del report["scope"]
    elif mutation == "missing_invocation":
        del report["invocation_id"]
    elif mutation == "missing_revision":
        del report["revision"]
    else:
        assert mutation == "empty_digest"
        report["source_sha256"] = ""
    assert exit_status(report) == 1


@pytest.mark.parametrize("corrupt", [
    {"extra": float("nan")},
    {"extra": float("inf")},
])
def test_validate_report_refuses_non_strict_json_child_evidence(corrupt):
    expected = new_report("current-invocation", "revision", "hash")
    received = deepcopy(expected)
    received.update(runtime={"pid": 123, "python": sys.version.split()[0]},
                    finished_at=datetime.now(timezone.utc).isoformat(), **corrupt)
    for row in received["checks"].values():
        row.update(status="NOT_RUN", reason="synthetic")
    with pytest.raises(ValueError, match="invalid connected evidence"):
        validate_report(received, expected, pid=123)


def _run_packaged_cli(monkeypatch, capsys, argv, functional):
    from cli import verify_readiness as cli

    revision = "a" * 40
    digest = "b" * 64
    runtime = {"ready": True,
               "checks": {"Application worker": "PASS", "Deployment identity": "PASS"},
               "scope": "observed API runtime readiness", "api_origin": "http://127.0.0.1:18801",
               "deployment": {"commit": revision, "version": "1.0.0", "operation_mode": "PERSONAL"}}

    def observe(*_args, **_kwargs):
        observation = dict(runtime)
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    def execute(**kwargs):
        if "--full" not in argv or not isinstance(functional, dict):
            return functional
        report = deepcopy(functional)
        report["started_at"] = datetime.now(timezone.utc).isoformat()
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        return report

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (revision, digest))
    monkeypatch.setattr("cli.verification_checks.run_connected", execute)
    try:
        code = cli.main(argv)
        error = None
    except BaseException as exc:
        code = None
        error = exc
    captured = capsys.readouterr()
    return code, error, captured.out, captured.err


@pytest.mark.parametrize(("mode_args", "report_mode"), [
    (["--connected", "--fixture"], "CONNECTED"),
    (["--dry-run", "--fixture"], "DRY_RUN"),
    (["--full", "--fixture"], "CONNECTED"),
])
@pytest.mark.parametrize(("mutation", "expected"), [
    ("valid", 0),
    ("missing_check", 1),
    ("malformed_check_row", 1),
    ("missing_check_reason", 1),
    ("malformed_cleanup", 1),
    ("not_run_cleanup_all_pass", 1),
    ("partial_checks", 2),
    ("corrupt_non_json_extra", 1),
    ("corrupt_nan_extra", 1),
    ("corrupt_tuple_check_key", 1),
])
def test_text_and_json_completion_exits_are_identical(
        monkeypatch, capsys, mode_args, report_mode, mutation, expected):
    report = new_report("invocation", "a" * 40, "b" * 64, mode=report_mode)
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    first = report["checks"][checks_for(report_mode)[0]]
    if mutation == "missing_check":
        del report["checks"][checks_for(report_mode)[0]]
    elif mutation == "malformed_check_row":
        report["checks"][checks_for(report_mode)[0]] = "PASS"
    elif mutation == "missing_check_reason":
        del first["reason"]
    elif mutation == "malformed_cleanup":
        report["cleanup"] = "PASS"
    elif mutation == "not_run_cleanup_all_pass":
        report["cleanup"] = {"status": "NOT_RUN", "reason": "synthetic"}
    elif mutation == "partial_checks":
        first["status"] = "NOT_RUN"
    elif mutation == "corrupt_non_json_extra":
        report["extra"] = {1, 2}
    elif mutation == "corrupt_nan_extra":
        report["extra"] = float("nan")
    elif mutation == "corrupt_tuple_check_key":
        report["checks"][("unexpected",)] = {"status": "PASS", "reason": "synthetic"}
    text = _run_packaged_cli(monkeypatch, capsys, mode_args, report)
    json_run = _run_packaged_cli(monkeypatch, capsys, mode_args + ["--json"], report)
    assert text[1] is None and json_run[1] is None, (text[1], json_run[1])
    assert text[0] == json_run[0] == expected


@pytest.mark.parametrize(("mutation", "expected"), [
    ("valid_partial", 2),
    ("truncated_cleanup", 1),
    ("external_submission", 1),
    ("wrong_schema_version", 1),
    ("bool_schema_version", 1),
    ("missing_scope", 1),
    ("missing_invocation", 1),
    ("short_revision", 1),
    ("short_digest", 1),
])
def test_ordinary_completion_command_refuses_inconsistent_or_truncated_report(
        monkeypatch, capsys, mutation, expected):
    report = new_report("invocation", "a" * 40, "b" * 64)
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    if mutation == "valid_partial":
        next(iter(report["checks"].values()))["status"] = "NOT_RUN"
    elif mutation == "truncated_cleanup":
        report.pop("cleanup")
    elif mutation == "external_submission":
        report["external_submission_enabled"] = True
    elif mutation == "wrong_schema_version":
        report["schema_version"] = 1
    elif mutation == "bool_schema_version":
        report["schema_version"] = True
    elif mutation == "missing_scope":
        del report["scope"]
    elif mutation == "missing_invocation":
        del report["invocation_id"]
    elif mutation == "short_revision":
        report["revision"] = "short"
    else:
        assert mutation == "short_digest"
        report["source_sha256"] = "short"
    text = _run_packaged_cli(monkeypatch, capsys, ["--connected", "--fixture"], report)
    json_run = _run_packaged_cli(monkeypatch, capsys, ["--connected", "--fixture", "--json"], report)
    assert text[1] is None and json_run[1] is None, (text[1], json_run[1])
    assert text[0] == json_run[0] == expected


@pytest.mark.parametrize(("mutation", "corrupt_set"), [
    ("missing_check", False),
    ("corrupt_set", True),
])
def test_packaged_cli_text_and_json_refuse_same_corrupt_report(
        tmp_path, mutation, corrupt_set):
    report = new_report("invocation", "a" * 40, "b" * 64)
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    if mutation == "missing_check":
        del report["checks"][checks_for("CONNECTED")[0]]
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    (tmp_path / "sitecustomize.py").write_text(
        "import json, os\n"
        "from cli import verification_checks\n"
        "with open(os.environ['MJOBS_TEST_COMPLETION_REPORT'], encoding='utf-8') as handle:\n"
        "    report = json.load(handle)\n"
        "if os.environ.get('MJOBS_TEST_CORRUPT_SET') == '1':\n"
        "    report['extra'] = {1, 2}\n"
        "verification_checks.run_connected = lambda **kwargs: report\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(tmp_path), str(ROOT), os.environ.get("PYTHONPATH", "")]))
    env["MJOBS_TEST_COMPLETION_REPORT"] = str(report_path)
    if corrupt_set:
        env["MJOBS_TEST_CORRUPT_SET"] = "1"
    results = [
        subprocess.run([sys.executable, "-m", "cli.verify_readiness", "--connected",
                        "--fixture", *extra], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=60)
        for extra in ([], ["--json"])
    ]
    for result in results:
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Traceback" not in result.stdout + result.stderr
    assert results[0].returncode == results[1].returncode


def _valid_packaged_full_report(monkeypatch):
    from cli import contract
    from cli import verify_readiness as cli

    revision = "a" * 40
    digest = "b" * 64
    runtime = {"ready": True,
               "checks": {"Application worker": "PASS", "Deployment identity": "PASS"},
               "scope": "observed API runtime readiness", "api_origin": "http://127.0.0.1:18801",
               "deployment": {"commit": revision, "version": "1.0.0", "operation_mode": "PERSONAL"}}

    def observe(*_args, **_kwargs):
        observation = dict(runtime)
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    def execute(**_kwargs):
        # Timestamp the functional report when run_full actually executes it so
        # the before/functional/after evidence sequence is chronologically
        # ordered on high-resolution clocks as well as coarse Windows clocks.
        functional = new_report("current", revision, digest)
        for row in functional["checks"].values():
            row.update(status="PASS", reason="synthetic")
        functional["cleanup"] = {"status": "PASS", "reason": "synthetic"}
        functional["finished_at"] = datetime.now(timezone.utc).isoformat()
        return functional

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (revision, digest))
    monkeypatch.setattr("cli.verification_checks.run_connected", execute)
    valid = cli.run_full("http://127.0.0.1:18801", fixture=True)
    assert valid["status"] == "PASS" and valid["exit_code"] == 0
    assert contract.validate_execution_report(valid) == valid
    return cli, contract, valid


@pytest.mark.parametrize("mutation", [
    "missing_schema_version", "wrong_schema_version",
    "string_schema_version", "bool_schema_version",
])
def test_full_completion_refuses_invalid_embedded_functional_schema_version(
        monkeypatch, capsys, mutation):
    cli, contract, damaged = _valid_packaged_full_report(monkeypatch)
    if mutation == "missing_schema_version":
        del damaged["functional"]["schema_version"]
    elif mutation == "wrong_schema_version":
        damaged["functional"]["schema_version"] = 3
    elif mutation == "string_schema_version":
        damaged["functional"]["schema_version"] = "2"
    else:
        assert mutation == "bool_schema_version"
        damaged["functional"]["schema_version"] = True
    damaged["manifest"] = contract.full_report_manifest(damaged)
    monkeypatch.setattr(cli, "run_full", lambda *args, **kwargs: deepcopy(damaged))
    text_status = cli.main(["--full", "--fixture"])
    text_output = capsys.readouterr()
    json_status = cli.main(["--full", "--fixture", "--json"])
    json_output = capsys.readouterr()
    combined = (text_output.out + text_output.err
                + json_output.out + json_output.err)
    assert "Traceback" not in combined
    assert text_status == json_status == 1
    assert "[FAIL] Completion report:" in text_output.out
    document = json.loads(json_output.out)
    assert document["status"] == "FAIL" and document["exit_code"] == 1
