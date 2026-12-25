"""Read-only Mission Control monitor tests. Never launches live agents."""
from __future__ import annotations

import subprocess
import json
import io
import os
from datetime import datetime, timezone
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tools.agent_dashboard.live_monitor import (
    LiveWorkspaceMonitor, _commit_classification, _recent_commits,
)
from tools.agent_dashboard.server import create_app


class LiveMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.sessions = self.root / "synthetic-sessions"
        subprocess.run(["git", "init"], cwd=self.root, check=True, capture_output=True)
        # Detached auto gc/maintenance spawned by fixture commits can write .git
        # (maintenance.lock, logs/HEAD) while the read-only snapshot is compared.
        for key, value in (("gc.auto", "0"), ("gc.autoDetach", "false"), ("maintenance.auto", "false")):
            subprocess.run(["git", "config", key, value], cwd=self.root, check=True, capture_output=True)
        (self.root / "AGENTS.md").write_text("# Test project\n", encoding="utf-8")
        self._commit("docs: baseline")
        self.session = {
            "available": True,
            "id": "fixture-root",
            "model": "gpt-6-luna",
            "effort": "high",
            "recent_activity": True,
            "last_token_at": "2026-10-09T21:00:00Z",
            "last_token_age_seconds": 60,
            "total_tokens": 3000000,
            "cached_input_tokens": 2550000,
            "output_tokens": 12000,
            "weekly_used_percent": 75,
            "child_session_records": 7,
            "message": "Test fixture only",
        }

    def _commit(self, subject):
        subprocess.run(
            ["git", "-c", "user.email=test@example.invalid",
             "-c", "user.name=Test", "add", "-A"],
            cwd=self.root, check=True, capture_output=True,
        )
        subprocess.run(
            ["git", "-c", "user.email=test@example.invalid",
             "-c", "user.name=Test", "commit", "-m", subject],
            cwd=self.root, check=True, capture_output=True,
        )

    def _snapshot(self, monitor):
        with patch.object(monitor, "_codex_sessions", return_value=self.session), \
             patch("tools.agent_dashboard.live_monitor.windows_gpu_snapshot",
                   return_value={"available": False}):
            return monitor.snapshot()

    def test_commit_categories_prioritize_production_code(self):
        self.assertEqual(_commit_classification(["apps/web/src/main.tsx", "docs/evidence/p.json"]), "PRODUCT")
        self.assertEqual(_commit_classification(["tests/unit/test_example.py"]), "TEST")
        self.assertEqual(_commit_classification(["planning/PR_QUEUE.json"]), "BOOKKEEPING")
        self.assertEqual(_commit_classification(["tools/coordination/locks.py"]), "OPERATIONS")

    def test_readonly_snapshot_contains_real_local_git_with_no_bus_mutation(self):
        monitor = LiveWorkspaceMonitor(self.root, session_root=self.sessions)
        bus = self.root / ".git" / "mjobs-coordination"
        self.assertFalse(bus.exists())
        result = self._snapshot(monitor)
        self.assertTrue(result["monitor_only"])
        self.assertEqual(result["monitor"]["root"], str(self.root))
        self.assertEqual(result["monitor"]["codex"]["model"], "gpt-6-luna")
        self.assertTrue(result["monitor"]["codex"]["recent_activity"])
        self.assertEqual(result["git"]["commits"][0]["category"], "BOOKKEEPING")
        self.assertEqual(result["git"]["worktree_count"], 1)
        self.assertEqual(result["lanes"]["codex"]["runtime"]["status"], "RECENT_ACTIVITY")
        self.assertIsNone(result["lanes"]["codex"]["runtime"]["pid"])
        self.assertFalse(bus.exists(), "Read-only monitor must not instantiate supervisor or write runtime")
        self.assertFalse((self.root / "outputs").exists())

    def test_updates_git_activity_without_refreshing_workspace_state(self):
        monitor = LiveWorkspaceMonitor(self.root, session_root=self.sessions)
        first = self._snapshot(monitor)
        self.assertEqual(first["git"]["commits"][0]["subject"], "docs: baseline")
        path = self.root / "apps" / "web" / "src"
        path.mkdir(parents=True)
        (path / "main.tsx").write_text("export const value = 1;\n", encoding="utf-8")
        self._commit("feat: connected visible feature")
        monitor._cache.clear()  # deterministic test; real polling expires cache after 7s.
        second = self._snapshot(monitor)
        self.assertEqual(second["git"]["commits"][0]["category"], "PRODUCT")
        self.assertNotEqual(first["git"]["head"], second["git"]["head"])

    def test_api_is_readonly_and_does_not_create_supervisor(self):
        # Patch constructor: a monitor-only app must never run the write-capable supervisor.
        with patch("tools.agent_dashboard.server.AgentSupervisor", side_effect=AssertionError("write supervisor created")):
            client = TestClient(create_app(self.root, monitor_only=True, monitor_session_root=self.sessions))
        monitor = client.app.state.supervisor
        with patch.object(monitor, "_codex_sessions", return_value=self.session), \
             patch("tools.agent_dashboard.live_monitor.windows_gpu_snapshot",
                   return_value={"available": False}):
            state = client.get("/api/state")
            self.assertEqual(state.status_code, 200)
            self.assertTrue(state.json()["monitor_only"])
            self.assertEqual(client.get("/api/monitor").json()["root"], str(self.root))
            self.assertFalse(client.get("/api/local/models").json()["available"])
            for uri in [
                "/api/stop-all", "/api/lanes/codex/start",
                "/api/lanes/codex/stop", "/api/lanes/codex/restart",
                "/api/lanes/codex/terminal-window",
            ]:
                with self.subTest(uri=uri):
                    self.assertEqual(client.post(uri).status_code, 403)
            self.assertEqual(client.patch(
                "/api/lanes/codex/config", json={"auto_continue": True},
            ).status_code, 403)
            self.assertEqual(client.get("/api/lanes/codex/log").status_code, 200)
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with client.websocket_connect("/ws/lanes/codex/terminal") as ws:
                ws.receive_text()
        self.assertEqual(ctx.exception.code, 4403)

    def test_report_counts_derive_from_commit_file_changes(self):
        payload = ("__MJ__123" + "\x1f" + "2026-10-09T15:00:00-05:00" +
                   "\x1f" + "feat: implemented\n\napps/web/src/new.tsx\n\n" +
                   "__MJ__456" + "\x1f" + "2026-10-09T15:01:00-05:00" +
                   "\x1f" + "docs: checkpoint\n\ndocs/evidence/pass.json\n")
        records = _recent_commits(payload)
        self.assertEqual(len(records), 2)
        self.assertEqual([r["category"] for r in records], ["PRODUCT", "BOOKKEEPING"])


    def test_metadata_reads_existing_bus_without_running_coordination_or_leaking_extra_fields(self):
        bus = self.root / ".git" / "mjobs-coordination"
        (bus / "integration.lock").mkdir(parents=True)
        claims = bus / "claims.json"
        owner = bus / "integration.lock" / "owner.json"
        claims.write_text(json.dumps({"claims": {"codex": {"issue": 123, "status": "ACTIVE", "prompt": "private sentinel"}}}), encoding="utf8")
        owner.write_text(json.dumps({"lane": "codex", "pid": 7, "secret": "private sentinel"}), encoding="utf8")
        before = {p: p.read_bytes() for p in (claims, owner)}
        monitor = LiveWorkspaceMonitor(self.root, session_root=self.sessions)
        with patch.object(monitor, "_git", return_value=str(self.root / ".git")) as git, patch("tools.agent_dashboard.live_monitor._run", side_effect=AssertionError("No coordination command")):
            data = monitor._coordination()
        self.assertEqual(data, {"claims": {"codex": {"issue": 123, "status": "ACTIVE"}}, "lock": {"lane": "codex", "pid": 7}})
        git.assert_called_once_with("rev-parse", "--git-common-dir")
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertNotIn("private sentinel", json.dumps(data))
        claims.write_text("not json", encoding="utf8")
        owner.write_text("x" * 262145, encoding="utf8")
        with patch.object(monitor, "_git", return_value=str(self.root / ".git")):
            self.assertEqual(monitor._coordination(), {"claims": {}, "lock": None})

    def _session_file(self, name, cwd, *, child=False, token=True):
        now = datetime.now(timezone.utc)
        folder = self.sessions / now.strftime("%Y/%m/%d")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (name + ".jsonl")
        payload = {"id": name, "cwd": str(cwd), "source": {"subagent": {"thread_spawn": {"parent_thread_id": "root"}}} if child else "cli"}
        rows = [
            {"type": "session_meta", "timestamp": now.isoformat(), "payload": payload},
            {"type": "turn_context", "payload": {"model": "fixture-model", "effort": "low", "prompt": "private sentinel"}},
        ]
        if token:
            rows.extend([
                {"type": "event_msg", "timestamp": now.isoformat(), "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 120, "cached_input_tokens": 80}}, "rate_limits": {"primary": {"used_percent": 30, "window_minutes": 300}}}},
                {"type": "event_msg", "payload": []},
                {"type": "event_msg", "payload": {"type": "message", "message": "private sentinel"}},
            ])
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf8")
        return path

    def test_session_scope_metadata_privacy_and_primary_window_label(self):
        root = self._session_file("root", self.root)
        self._session_file("child", self.root / ".worktrees" / "owned", child=True)
        self._session_file("foreign", self.root.parent / "different")
        monitor = LiveWorkspaceMonitor(self.root, session_root=self.sessions)
        data = monitor._codex_sessions()
        self.assertEqual(data["id"], "root")
        self.assertEqual(data["model"], "fixture-model")
        self.assertEqual(data["effort"], "low")
        self.assertTrue(data["recent_activity"])
        self.assertEqual(data["child_session_records"], 1)
        self.assertEqual(data["root_session_count"], 1)
        self.assertEqual(data["recorded_used_percent"], 30)
        self.assertEqual(data["window_minutes"], 300)
        self.assertIsNone(data["weekly_used_percent"])
        self.assertNotIn("private sentinel", json.dumps(data))
        # Same-length metadata changes must invalidate identity cache.
        raw = root.read_text(encoding="utf8").replace("fixture-model", "updated-model")
        root.write_text(raw, encoding="utf8")
        self.assertEqual(monitor._codex_sessions()["model"], "updated-model")

    def test_tail_event_enforces_read_cap_when_rollout_grows_after_eof_measurement(self):
        from tools.agent_dashboard.live_monitor import _tail_event
        initial = json.dumps({"type": "event_msg", "payload": {"type": "token_count"}}).encode() + b"\n"
        reads = []
        class GrowingRollout(io.BytesIO):
            def seek(self, offset, whence=0):
                position = super().seek(offset, whence)
                if whence == os.SEEK_END:
                    super().write(b"x" * 1000000)
                    super().seek(position)
                return position
            def read(self, size=-1):
                reads.append(size)
                return super().read(size)
        with patch.object(Path, "open", return_value=GrowingRollout(initial)):
            event = _tail_event(self.root / "synthetic.jsonl", b"token_count", cap=128)
        self.assertEqual(event["payload"]["type"], "token_count")
        self.assertEqual(reads, [len(initial)])
        self.assertTrue(all(0 <= size <= 128 for size in reads))

    def test_malformed_session_fields_are_not_exposed_as_metadata(self):
        path = self._session_file("root", self.root)
        rows = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
        rows[1]["payload"]["model"] = {"private": "private sentinel"}
        rows[2]["timestamp"] = {"private": "private sentinel"}
        rows[2]["payload"]["info"]["total_token_usage"]["total_tokens"] = {"private": "private sentinel"}
        rows[2]["payload"]["rate_limits"]["primary"]["used_percent"] = True
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf8")
        monitor = LiveWorkspaceMonitor(self.root, session_root=self.sessions)
        result = monitor._codex_sessions()
        self.assertEqual(result["model"], "unknown")
        self.assertIsNone(result["last_token_at"])
        self.assertIsNone(result["total_tokens"])
        self.assertIsNone(result["recorded_used_percent"])
        self.assertFalse(result["recent_activity"])
        self.assertNotIn("private sentinel", json.dumps(result))

    def test_empty_metadata_does_not_fabricate_model_or_live_pid(self):
        monitor = LiveWorkspaceMonitor(self.root, session_root=self.sessions)
        with patch("tools.agent_dashboard.live_monitor.windows_gpu_snapshot", return_value={"available": False}):
            result = monitor.snapshot()
        self.assertFalse(result["monitor"]["codex"]["available"])
        self.assertEqual(result["lanes"]["codex"]["config"]["model"], "unknown")
        self.assertEqual(result["lanes"]["codex"]["config"]["reasoning"], "unknown")
        self.assertIsNone(result["lanes"]["codex"]["runtime"]["pid"])
        self.assertFalse(self.sessions.exists())

    def test_observer_factory_never_constructs_any_mutating_service_and_blocks_all_writes(self):
        targets = ("AgentSupervisor", "MissionControl", "ProgressHistory", "WorkHistory", "DeliveryLedger", "PublishedAcceptance")
        from contextlib import ExitStack
        before = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with ExitStack() as stack:
            for target in targets:
                stack.enter_context(patch("tools.agent_dashboard.server." + target, side_effect=AssertionError(target + " constructed")))
            stack.enter_context(patch("tools.agent_dashboard.fleet_proxy.install_fleet_proxy", side_effect=AssertionError("Fleet proxy installed")))
            stack.enter_context(patch("tools.agent_dashboard.live_monitor.windows_gpu_snapshot", return_value={"available": False}))
            with TestClient(create_app(self.root, monitor_only=True, monitor_session_root=self.sessions)) as client:
                self.assertEqual(client.get("/api/state").status_code, 200)
                self.assertEqual(client.get("/api/monitor").status_code, 200)
                self.assertEqual(client.get("/api/launcher/options").status_code, 404)
                self.assertEqual(client.get("/fleet/").status_code, 404)
                self.assertEqual(client.get("/", headers={"Host": "outside.invalid"}).status_code, 400)
                for verb in ("POST", "PATCH", "PUT", "DELETE"):
                    for route in ("/api/launcher/launch", "/api/progress/checkpoint", "/fleet/control"):
                        self.assertEqual(client.request(verb, route).status_code, 403)
                html = client.get("/")
                self.assertIn("Read-only observer", html.text)
                self.assertNotIn("app.js", html.text)
                self.assertEqual(html.headers["cache-control"], "no-store")
        after = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

if __name__ == "__main__":
    unittest.main()
