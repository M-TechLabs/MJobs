"""The normal #294 command must not succeed when owned cleanup is unproven."""

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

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
