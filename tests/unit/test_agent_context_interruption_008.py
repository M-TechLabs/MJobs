"""MJ-REQ-008 (#9): interrupted agent/Codex checkpoint staging recovers locally.

The isolated fixture uses a temporary Git repository and an owned child process.
It simulates an interrupted Codex/agent turn during handoff-checkpoint staging
without starting a provider session, changing the real planning journal, or
claiming a physical host restart or power-loss proof.
"""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from uuid import uuid4


CHILD_SCRIPT = r"""
import json, os, sys, time
from pathlib import Path
from tools import agent_context as ac

root = Path(sys.argv[1]).resolve()
task = sys.argv[2]
token = sys.argv[3]
ready = Path(sys.argv[4]).resolve()
owner = sys.argv[5]
next_action = sys.argv[6]
milestone_id = sys.argv[7]
state = json.loads(sys.argv[8])
target = ac.checkpoint_path(root, task).resolve()
handoff_dir = target.parent
ready_tmp = ready.with_name(ready.name + ".tmp")
real_dump = ac.json.dump

def signal_ready(phase, temp_path):
    payload = json.dumps({
        "pid": os.getpid(),
        "owner_pid": os.getppid(),
        "token": token,
        "phase": phase,
        "root": str(root),
        "target": str(target),
        "temp": str(temp_path),
    }).encode("utf-8")
    with ready_tmp.open("wb") as marker:
        marker.write(payload)
        marker.flush()
        os.fsync(marker.fileno())
    os.replace(ready_tmp, ready)

def hold_until_interrupted():
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        time.sleep(0.02)
    raise TimeoutError("Parent did not interrupt the owned fixture child")

def partial_dump(data, handle, **kwargs):
    if Path(handle.name).parent.resolve() == handoff_dir:
        text = json.dumps(data, **kwargs)
        split = max(1, len(text) // 2)
        handle.write(text[:split])
        handle.flush()
        signal_ready("agent-checkpoint-staging", Path(handle.name))
        hold_until_interrupted()
    return real_dump(data, handle, **kwargs)

ac.json.dump = partial_dump
ac.write_checkpoint(
    root, task, "Persist implementation milestones", owner, next_action,
    ["fixture"], ["physical host restart"], [], routing_state="RESUME",
    milestone_id=milestone_id, implementation_state=state,
)
raise AssertionError("Owned child unexpectedly completed the checkpoint write")
"""


class AgentContextInterruption008Tests(unittest.TestCase):
    TASK = "MJ-REQ-008"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mjobs-agent-context-interruption-008-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        control = tempfile.TemporaryDirectory(prefix="mjobs-agent-context-control-008-")
        self.addCleanup(control.cleanup)
        self.control = Path(control.name)
        self.repo = Path(__file__).resolve().parents[2]
        self.git("init", "-q")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "Fixture")
        (self.root / "planning").mkdir()
        (self.root / "planning/REQUIREMENT_INDEX.json").write_text(
            json.dumps({"summary": {}, "requirements": []}), encoding="utf-8",
        )
        (self.root / "planning/SESSION_HANDOFF.md").write_text(
            "Synthetic handoff for isolated interruption testing.\n", encoding="utf-8",
        )
        self.git("add", ".")
        self.git("commit", "-qm", "fixture base")
        self.state = {
            "current_phase": "CODEX_CHECKPOINT_BASELINE",
            "completed_steps": ["Recorded baseline handoff checkpoint"],
            "files_added": ["tests/unit/test_agent_context_interruption_008.py"],
            "files_modified": ["planning/agent_handoffs/MJ-REQ-008.json"],
            "tests_completed": ["Isolated baseline checkpoint fixture"],
            "tests_remaining": ["Physical host restart and power-loss durability"],
            "migrations_applied": [],
            "live_integrations_tested": [],
            "known_errors": [],
            "known_limitations": ["Synthetic isolated fixture only"],
            "last_safe_checkpoint": "baseline checkpoint before interruption",
        }
        written = self.cli(
            "checkpoint", "--root", str(self.root), "--task", self.TASK,
            "--objective", "Persist implementation milestones", "--owner", "Codex",
            "--next-action", "Baseline verified action",
            "--milestone-id", "CODEX-008-BASE",
            "--implementation-state", json.dumps(self.state),
        )
        self.assertEqual(written.returncode, 0, written.stdout + written.stderr)
        self.checkpoint = (
            self.root / "planning/agent_handoffs" / f"{self.TASK}.json"
        ).resolve()
        self.baseline_bytes = self.checkpoint.read_bytes()
        self.baseline = json.loads(self.baseline_bytes)

    def git(self, *arguments):
        result = subprocess.run(
            ["git", "-C", str(self.root), *arguments],
            capture_output=True, text=True, check=False, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout.strip()

    def cli(self, *arguments):
        return subprocess.run(
            [sys.executable, "-B", "-m", "tools.agent_context", *map(str, arguments)],
            cwd=self.repo, capture_output=True, text=True, check=False, timeout=15,
        )

    def interpreter(self):
        if os.name == "nt":
            return getattr(sys, "_base_executable", None) or sys.executable
        return sys.executable

    def test_owned_agent_turn_checkpoint_staging_interruption_resumes_in_fresh_process(self):
        successor_state = {
            **self.state,
            "current_phase": "CODEX_CHECKPOINT_INTERRUPTED",
            "completed_steps": ["Interrupted a live agent checkpoint publication"],
            "last_safe_checkpoint": "interrupted staging before atomic replace",
        }
        final_state = {
            **self.state,
            "current_phase": "CODEX_CHECKPOINT_RESUMED",
            "completed_steps": [
                "Interrupted a live agent checkpoint publication",
                "Resumed the prior checkpoint in a fresh process",
            ],
            "last_safe_checkpoint": "fresh process successor checkpoint",
        }
        ready = self.control / "agent-checkpoint.ready.json"
        token = uuid4().hex
        command = [
            self.interpreter(), "-B", "-c", CHILD_SCRIPT, str(self.root), self.TASK,
            token, str(ready), "Codex", "Interrupted successor action",
            "CODEX-008-INTERRUPTED", json.dumps(successor_state),
        ]
        child = subprocess.Popen(
            command, cwd=self.repo, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

        def cleanup():
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=10)

        self.addCleanup(cleanup)

        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            if child.poll() is not None:
                out, err = child.communicate(timeout=2)
                self.fail(f"Owned child exited before staging barrier: {out} {err}")
            time.sleep(0.02)
        self.assertTrue(ready.exists(), "Owned child did not reach checkpoint staging barrier")
        payload = json.loads(ready.read_text(encoding="utf-8"))
        staging = Path(payload["temp"]).resolve()
        self.assertEqual(payload["pid"], child.pid)
        self.assertEqual(payload["owner_pid"], os.getpid())
        self.assertEqual(payload["token"], token)
        self.assertEqual(payload["phase"], "agent-checkpoint-staging")
        self.assertEqual(payload["root"], str(self.root.resolve()))
        self.assertEqual(payload["target"], str(self.checkpoint))
        self.assertEqual(staging.parent, self.checkpoint.parent)
        self.assertRegex(staging.name, r"^\.handoff-.*\.tmp$")
        partial = staging.read_bytes()
        self.assertTrue(partial)
        with self.assertRaises(json.JSONDecodeError):
            json.loads(partial.decode("utf-8"))
        self.assertEqual(self.checkpoint.read_bytes(), self.baseline_bytes)
        self.assertIsNone(child.poll(), "Owned child must remain paused at staging barrier")
        if os.name == "nt":
            get_process_id = ctypes.WinDLL("kernel32", use_last_error=True).GetProcessId
            get_process_id.argtypes = [ctypes.c_void_p]
            get_process_id.restype = ctypes.c_ulong
            self.assertEqual(get_process_id(ctypes.c_void_p(child._handle)), child.pid)

        # Only the exact Popen-owned child handle is interrupted.
        child.kill()
        out, err = child.communicate(timeout=10)
        self.assertIsNotNone(child.poll())
        self.assertNotEqual(child.returncode, 0, f"Owned child was not interrupted: {out} {err}")
        self.assertEqual(self.checkpoint.read_bytes(), self.baseline_bytes)
        self.assertEqual(staging.read_bytes(), partial)

        boot = self.cli("bootstrap", "--root", str(self.root), "--task", self.TASK)
        self.assertEqual(boot.returncode, 0, boot.stdout + boot.stderr)
        bootstrap_body = json.loads(boot.stdout)
        self.assertEqual(bootstrap_body["checkpoint"]["owner"], "Codex")
        self.assertEqual(bootstrap_body["checkpoint"]["next_action"], "Baseline verified action")
        self.assertEqual(bootstrap_body["implementation_state"], self.state)
        self.assertEqual(bootstrap_body["checkpoint_relation"], "SAME_HEAD")
        self.assertEqual(self.checkpoint.read_bytes(), self.baseline_bytes)

        recovered = self.cli("recover", "--root", str(self.root), "--task", self.TASK)
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        recovery = json.loads(recovered.stdout)
        self.assertTrue(recovery["recovered_checkpoint"])
        self.assertEqual(recovery["owner"], "Codex")
        self.assertEqual(recovery["next_action"], "Baseline verified action")
        self.assertEqual(recovery["git_relation"], "SAME_HEAD")
        self.assertTrue(recovery["safe_to_resume_immediately"])
        self.assertEqual(recovery["uncommitted_changes"], [])
        self.assertEqual(self.checkpoint.read_bytes(), self.baseline_bytes)

        resumed = self.cli(
            "checkpoint", "--root", str(self.root), "--task", self.TASK,
            "--objective", "Persist implementation milestones", "--owner", "Codex",
            "--next-action", "Final verified successor",
            "--milestone-id", "CODEX-008-RESUMED",
            "--test-pass", "fresh process successor",
            "--test-not-run", "physical host restart",
            "--implementation-state", json.dumps(final_state),
        )
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        final = json.loads(self.checkpoint.read_text(encoding="utf-8"))
        self.assertNotEqual(self.checkpoint.read_bytes(), self.baseline_bytes)
        self.assertEqual(final["owner"], "Codex")
        self.assertEqual(final["next_action"], "Final verified successor")
        self.assertEqual(final["milestone_id"], "CODEX-008-RESUMED")
        self.assertEqual(final["implementation_state"], final_state)
        self.assertEqual(final["tests"][0]["result"], "PASS")
        self.assertEqual(final["tests"][1]["result"], "NOT_RUN")
        self.assertEqual(self.baseline["owner"], final["owner"])

        fresh = self.cli("bootstrap", "--root", str(self.root), "--task", self.TASK)
        self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
        self.assertEqual(
            json.loads(fresh.stdout)["checkpoint"]["next_action"],
            "Final verified successor",
        )
        self.assertEqual(
            json.loads(fresh.stdout)["implementation_state"], final_state,
        )


if __name__ == "__main__":
    unittest.main()
