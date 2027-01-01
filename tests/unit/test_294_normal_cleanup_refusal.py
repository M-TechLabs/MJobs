"""The normal #294 command must not succeed when owned cleanup is unproven."""

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import pytest

from cli import verification_checks, verify_readiness
from cli.verification_process import CleanupError


def test_connected_command_refuses_success_when_finalization_fails(monkeypatch, capsys):
    class FinishedChild:
        pid = 123
        returncode = 0

        def __init__(self, argv, **_kwargs):
            request, output = map(Path, argv[3:5])
            report = json.loads(request.read_text(encoding="utf-8"))
            for row in report["checks"].values():
                row.update(status="PASS", reason="synthetic successful check")
            report.update(runtime={"pid": self.pid, "python": sys.version.split()[0]},
                          finished_at=datetime.now(timezone.utc).isoformat())
            output.write_text(json.dumps(report), encoding="utf-8")

        def wait(self, timeout):
            return self.returncode

        def finalize(self):
            raise CleanupError("synthetic failed ownership proof")

    monkeypatch.setattr(verification_checks, "source_identity", lambda: ("revision", "hash"))
    monkeypatch.setattr(verification_checks, "OwnedProcess", FinishedChild)
    # This test isolates the parent completion and cleanup path, not fixture corroboration.
    monkeypatch.setattr(verification_checks, "_corroborate", lambda *_args: None)
    status = verify_readiness.main(["--connected", "--fixture", "--json"])
    result = json.loads(capsys.readouterr().out)
    assert all(row["status"] == "PASS" for row in result["checks"].values())
    assert result["cleanup"]["status"] == "BLOCKED"
    assert status == 1


@pytest.mark.parametrize("cleanup", [
    {"status": "PASS", "reason": "synthetic child supplied"},
    {"status": "NOT_RUN", "reason": "synthetic child supplied"},
    {"status": "BLOCKED", "reason": "synthetic child supplied"},
    {"status": "FAIL", "reason": "synthetic child supplied"},
    "PASS",
])
def test_connected_command_refuses_child_supplied_cleanup_evidence(
        monkeypatch, capsys, cleanup):
    class CleanupClaimingChild:
        pid = 123

        def __init__(self, argv, **_kwargs):
            request, output = map(Path, argv[3:5])
            report = json.loads(request.read_text(encoding="utf-8"))
            for row in report["checks"].values():
                row.update(status="PASS", reason="synthetic successful check")
            report.update(
                runtime={"pid": self.pid, "python": sys.version.split()[0]},
                finished_at=datetime.now(timezone.utc).isoformat(),
                cleanup=cleanup,
            )
            self.returncode = verification_checks.exit_status(report)
            output.write_text(json.dumps(report), encoding="utf-8")

        def wait(self, timeout):
            return self.returncode

        def finalize(self):
            return None

    monkeypatch.setattr(verification_checks, "source_identity", lambda: ("revision", "hash"))
    monkeypatch.setattr(verification_checks, "OwnedProcess", CleanupClaimingChild)
    monkeypatch.setattr(verification_checks, "_corroborate", lambda *_args: None)
    status = verify_readiness.main(["--connected", "--fixture", "--json"])
    result = json.loads(capsys.readouterr().out)
    assert result["checks"]["adapter registry"]["status"] == "FAIL"
    assert status == 1
