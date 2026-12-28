"""The #294 completion gate must refuse incomplete local verification."""

import pytest

from cli.verification_checks import checks_for, exit_status, new_report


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
    else:
        assert mutation == "list_cleanup_reason"
        report["cleanup"] = {"status": "PASS", "reason": ["synthetic"]}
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


@pytest.mark.parametrize("cleanup", [
    "PASS", None, {"status": "PASS"}, {"status": "NOT_RUN", "reason": "synthetic"},
    {"status": "BLOCKED", "reason": "synthetic"},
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
    runtime = {"ready": True, "checks": {}, "deployment": {
        "commit": revision, "version": "1.0.0", "operation_mode": "PERSONAL"}}
    monkeypatch.setattr(cli, "collect_readiness", lambda *_args, **_kwargs: dict(runtime))
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (revision, "inputs"))
    monkeypatch.setattr("cli.verification_checks.run_connected", lambda **kwargs: functional)
    result = cli.run_full("http://127.0.0.1:18801", fixture=True)
    assert result["status"] == "FAIL"
    assert result["exit_code"] == 1
