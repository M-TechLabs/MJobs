"""Offline recovery when a repair itself exits before publishing its copy."""
import json
import subprocess
import sys

from tests.unit import test_progress_journal_recovery as recovery


def test_interrupted_sync_can_be_retried_without_duplicate_checkpoint():
    fixture = recovery.ProgressJournalRecoveryTests(methodName="runTest")
    fixture.setUp()
    try:
        second = fixture.interrupt_after_canonical_replace()
        before = fixture.state.read_bytes(), fixture.output.read_bytes()
        script = r'''
import os, sys
from pathlib import Path
from tools.verification import progress
replace = progress.os.replace
output = Path(sys.argv[1])
def stop_before_output(source, target):
    if Path(target) == output:
        os._exit(74)
    return replace(source, target)
progress.os.replace = stop_before_output
progress.sync_implementation_state(Path.cwd())
'''
        child = subprocess.run([sys.executable, "-B", "-c", script, str(fixture.output)],
                               cwd=fixture.root, capture_output=True, text=True, timeout=10)
        assert child.returncode == 74, child.stderr
        assert (fixture.state.read_bytes(), fixture.output.read_bytes()) == before
        assert fixture.cli("resume").returncode != 0
        repaired = fixture.cli("sync")
        assert repaired.returncode == 0, repaired.stderr
        assert fixture.state.read_bytes() == before[0]
        resumed = fixture.cli("resume")
        assert resumed.returncode == 0, resumed.stderr
        assert json.loads(resumed.stdout)["latest_milestone"] == second
        fixture.assert_current_output()
        entry = fixture.root / "docs/evidence/entry.json"
        entry.write_text(json.dumps(second), encoding="utf-8")
        duplicate = fixture.cli("record", "--entry", entry)
        assert duplicate.returncode != 0
        assert fixture.state.read_bytes() == before[0]
        assert [row["milestone_id"] for row in json.loads(before[0])["milestone_journal"]] == [
            "CHECKPOINT-1", "CHECKPOINT-2"]
        fixture.assert_current_output()
    finally:
        fixture.doCleanups()
