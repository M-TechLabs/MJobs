"""Guest-only MJ-REQ-008 synthetic fixture. Run in an empty, dedicated directory."""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

from tools.verification import progress as p

REV = "33d979f5ee0fe6f060b237edb5a994202ebeb970"
SOURCE = "877751270ae528e0e48b2e014741846ed6e2c8f726d70285e25d1fe98a1ef593"
state = Path("planning/IMPLEMENTATION_STATE.json")
output = Path(p.DEFAULT_OUTPUT_JOURNAL)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def entry(n):
    return {
        **{key: [] for key in p.LIST_FIELDS},
        "milestone_id": f"vm-{n:03}",
        "current_phase": f"fixture-{n}",
        "timestamp": f"2026-12-25T00:{n:02}:00Z",
        "last_safe_checkpoint": {"git_commit": REV, "evidence_path": f"{n}.json"},
    }


def cli(*args, expected=0):
    result = subprocess.run([sys.executable, "-m", "tools.verification.progress", *args],
                            capture_output=True, text=True, timeout=20)
    print(*args, "exit", result.returncode, result.stderr.strip(), flush=True)
    if result.returncode != expected:
        raise RuntimeError(result.stdout + result.stderr)
    return result.stdout


def record(n):
    path = Path(f"{n}.json")
    if path.exists():
        assert json.loads(path.read_bytes()) == entry(n)
    else:
        with path.open("x") as f:
            json.dump(entry(n), f)
            f.flush()
            os.fsync(f.fileno())
    cli("record", "--entry", str(path))


def hold(stage):
    print("HOLD", stage, flush=True)
    time.sleep(120)
    raise TimeoutError(stage)


def interrupt(stage, n):
    with Path(f"{n}.json").open("x") as f:
        json.dump(entry(n), f)
    os.sync()
    real_sync = os.fsync
    real_write = p.write_atomic_json

    def barrier(fd):
        mode = os.fstat(fd).st_mode
        if stage == "content" and stat.S_ISREG(mode):
            hold("before-content-fsync")
        if stage == "directory" and stat.S_ISDIR(mode):
            hold("before-directory-fsync")
        real_sync(fd)

    def write(path, data):
        real_write(path, data)
        if stage == "publication" and path.resolve() == state.resolve():
            hold("canonical-durable-before-derived")

    os.fsync = barrier
    p.write_atomic_json = write
    p.append_milestone(state.resolve(), entry(n))
    raise RuntimeError("missed boundary")


def verify(n, uncertain=False):
    before = digest(state)
    journal = json.loads(state.read_bytes())
    actual = journal["milestone_journal"]
    count = len(actual)
    assert count in ({n, n + 1} if uncertain else {n})
    assert actual == [entry(i) for i in range(1, count + 1)]
    latest = entry(count)
    assert journal["current_milestone"] == latest["milestone_id"]
    expected = p.extract_machine_readable_state(latest, journal)
    derived = json.loads(output.read_bytes())
    stale = derived != expected
    if stale:
        assert derived == p.extract_machine_readable_state(entry(count - 1), journal)
        assert "disagrees" in cli("validate", expected=1)
        cli("resume", expected=2)
    cli("sync")
    assert digest(state) == before
    assert json.loads(output.read_bytes()) == expected
    assert "PASS" in cli("validate")
    snapshot = json.loads(cli("resume"))
    assert snapshot["latest_milestone"] == latest
    assert snapshot["current_milestone"] == latest["milestone_id"]
    assert len(p.AUTHORITATIVE_FIELDS) == 11
    assert all(snapshot[k] == latest[k] for k in p.AUTHORITATIVE_FIELDS)
    print("verified", count, "stale", stale, "canonical", before, "derived", digest(output))
    return count


if __name__ == "__main__":
    if not __debug__ or p.ROOT != Path.cwd() or digest(Path(p.__file__)) != SOURCE:
        raise SystemExit("Use the pinned module in a synthetic root with assertions enabled")
    action, number = sys.argv[1:]
    n = int(number)
    if action == "init":
        state.parent.mkdir()
        state.write_text('{"schema_version": 1}')
        record(1)
        verify(1)
    elif action in {"check", "recover", "uncertain"}:
        count = verify(n, action == "uncertain")
        if action != "check":
            record(count + 1)
            verify(count + 1)
    elif action in {"content", "directory", "publication"}:
        interrupt(action, n)
    else:
        raise ValueError(action)
