"""The #294 completion gate must refuse incomplete local verification."""

from copy import deepcopy
from datetime import datetime, timezone
import sys

import pytest

from cli.verification_checks import checks_for, exit_status, new_report, validate_report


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
