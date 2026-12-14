"""Two fresh CLI processes resume one persisted operation through the real mounted route.

This is the whole end-to-end operation proof: the FastAPI application is built the
way production builds it, served on an owned loopback socket with uvicorn, and the
real `python -m cli.operation_progress status` binary calls the mounted
`/profiles/{profile_id}/operations/{operation_id}/progress` route. It is kept
separate from the synthetic-handler CLI receipts and from the readiness receipts.
"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import httpx
import uvicorn

from apps.api.main import create_app
from cli import contract
from packages.persistence import models as m
from packages.persistence.store import Store

ROOT = Path(__file__).resolve().parents[2]
PROFILE = "profile-mounted"
FOREIGN_PROFILE = "profile-mounted-other"
OPERATION = "operation-mounted-1"
DOCUMENT_KEYS = {
    "schema_version", "document", "mode", "profile_id", "api_origin", "observed_at",
    "scope", "operation_id", "operation_type", "entity_id", "state", "terminal",
    "resumable", "current_step", "progress", "retry_count", "recovery_summary",
    "error_category", "provenance",
}
PRIVATE_MARKERS = ("SYNTHETIC_PRIVATE_TOKEN", "SYNTHETIC_PRIVATE_ERROR",
                   "SYNTHETIC_PRIVATE_OWNER")
NOT_FOUND_BODY = '{"detail":{"code":"OPERATION_NOT_FOUND"}}'


def _database(directory):
    store = Store(f"sqlite:///{(Path(directory) / 'mounted.db').as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    with store.engine.begin() as connection:
        connection.execute(m.profiles.insert(), [
            {"id": PROFILE, "name": "Synthetic", "email": "synthetic@example.test",
             "version": "v1"},
            {"id": FOREIGN_PROFILE, "name": "Other", "email": "other@example.test",
             "version": "v1"},
        ])
        connection.execute(m.operations.insert().values(
            id=OPERATION, kind="PREPARE", entity_id=PROFILE,
            params={"profile_ids": [PROFILE], "api_token": "SYNTHETIC_PRIVATE_TOKEN"},
            state="RUNNING", error="SYNTHETIC_PRIVATE_ERROR",
            updated_at="2026-12-14T00:00:00+00:00", attempt_count=1,
            current_step="FINALIZING", progress=40, started_at="2026-12-14T00:00:00+00:00",
            completed_at=None, retry_count=0,
            recovery_metadata={"action": "RETRY", "reason_code": "NETWORK_ERROR",
                               "manual_auth_owner": "SYNTHETIC_PRIVATE_OWNER"},
            cancel_requested=False, lease_expires_at="2099-01-01T00:00:00+00:00",
            last_attempt_at=None, dead_lettered_at=None, next_attempt_at=None,
            discarded_at=None,
        ))
    return store, Path(directory) / "mounted.db"


def _snapshot(database):
    with closing(sqlite3.connect(database, timeout=5)) as connection:
        return tuple(connection.execute(
            "SELECT state, progress, updated_at, attempt_count, retry_count, "
            "lease_expires_at, completed_at FROM worker_operations WHERE id = ?",
            (OPERATION,)).fetchone())


def _serve(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        app, log_level="error", headers=[("Connection", "close")]))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("mounted app failed to start")
        time.sleep(0.02)
    return server, thread, sock, f"http://127.0.0.1:{port}"


def _cli(origin, *arguments):
    return subprocess.run(
        [sys.executable, "-m", "cli.operation_progress", "status",
         "--api", origin, *arguments],
        cwd=ROOT, capture_output=True, text=True, timeout=120)


class MountedDetailRouteCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="mjobs-mounted-detail-")
        cls.store, cls.database = _database(cls.directory.name)
        app = create_app(cls.store, "http://127.0.0.1:1",
                         Path(cls.directory.name) / "out", operation_mode="FIXTURE")
        cls.server, cls.thread, cls.sock, cls.origin = _serve(app)

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(timeout=20)
        cls.sock.close()
        cls.store.engine.dispose()

    def _status(self, profile=PROFILE, operation=OPERATION):
        return _cli(self.origin, "--profile", profile, "--operation-id", operation)

    def _document(self, process):
        lines = process.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1, process.stdout)
        document = json.loads(lines[0])
        self.assertEqual(contract.validate_document(document), document)
        return document

    def test_two_fresh_processes_resume_through_the_mounted_route_without_mutation(self):
        before = _snapshot(self.database)
        first, second = self._status(), self._status()

        self.assertEqual(first.returncode, 3, first.stderr)
        self.assertEqual(second.returncode, 3, second.stderr)
        self.assertEqual(first.stderr, "")
        self.assertEqual(second.stderr, "")
        documents = [self._document(first), self._document(second)]
        for document in documents:
            self.assertEqual(document["operation_id"], OPERATION)
            self.assertEqual(document["state"], "RUNNING")
            self.assertFalse(document["terminal"])
            self.assertTrue(document["resumable"])
            self.assertEqual(document["profile_id"], PROFILE)
            self.assertEqual(document["api_origin"], self.origin)
            self.assertEqual(set(document), DOCUMENT_KEYS)
        for name in DOCUMENT_KEYS - {"observed_at"}:
            self.assertEqual(documents[0][name], documents[1][name], name)
        # The mounted route is read-only: the persisted row must not change.
        self.assertEqual(_snapshot(self.database), before)

    def test_scope_oracle_is_equivalent_through_the_mounted_route(self):
        responses = (
            self._status(profile=FOREIGN_PROFILE),
            self._status(profile="no-such-profile"),
            self._status(operation="operation-does-not-exist"),
        )
        messages = set()
        for process in responses:
            self.assertEqual(process.returncode, 2, process.stderr)
            self.assertEqual(process.stdout, "")
            document = json.loads(process.stderr)
            self.assertEqual(contract.validate_document(document), document)
            self.assertEqual(document["error"]["code"],
                             contract.ERROR_CODE_OPERATION_NOT_FOUND)
            messages.add(document["error"]["message"])
        self.assertEqual(len(messages), 1, "all three scopes share one refusal")

        raw = [
            httpx.get(f"{self.origin}/profiles/{FOREIGN_PROFILE}/operations/{OPERATION}/progress"),
            httpx.get(f"{self.origin}/profiles/no-such-profile/operations/{OPERATION}/progress"),
            httpx.get(f"{self.origin}/profiles/{PROFILE}/operations/operation-does-not-exist/progress"),
        ]
        self.assertEqual({response.status_code for response in raw}, {404})
        self.assertEqual({response.text for response in raw}, {NOT_FOUND_BODY})

    def test_mounted_document_keeps_the_public_allowlist(self):
        process = self._status()
        self.assertEqual(process.returncode, 3, process.stderr)
        document = self._document(process)
        for name in ("params", "error", "recovery_metadata", "lease_expires_at",
                     "attempt_count"):
            self.assertNotIn(name, document)
        for marker in PRIVATE_MARKERS:
            self.assertNotIn(marker, process.stdout)


if __name__ == "__main__":
    unittest.main()
