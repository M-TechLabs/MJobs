"""Local persisted mock-flow restart readback proof for the smoke path (Refs #301)."""
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import uvicorn
from sqlalchemy import select

from apps.api.main import create_app
from cli import mock_e2e
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import create_mock_app, fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.browser_profile_metadata import read_browser_profile_metadata
from services.applications.browser_profiles import browser_profile_path
from tools.dev import compose_smoke
from workers.tasks import execute_operation


@contextmanager
def fixture_server_at_port(receipt_file, port):
    """Restart the owned fixture mock on its prior loopback origin."""
    sock = socket.socket()
    server = None
    thread = None
    try:
        app = create_mock_app(receipt_file)
        sock.bind(("127.0.0.1", port))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True,
        )
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("Restarted fixture server failed to start")
            time.sleep(0.02)
        yield f"http://127.0.0.1:{port}"
    finally:
        if server is not None and thread is not None and thread.is_alive():
            server.should_exit = True
            thread.join(timeout=10)
        sock.close()
        if thread is not None and thread.is_alive():
            raise RuntimeError("Restarted fixture server cleanup failed")


class MockE2ERestartReadbackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(
            tempfile.TemporaryDirectory(prefix="mjobs-mock-e2e-restart-")
        ))
        self.receipt_file = self.root / "receipts.json"
        self.mock = None
        self.fixture = None
        self.start_mock()
        self.addCleanup(self.stop_mock)
        self.database_url = f"sqlite:///{(self.root / 'e2e.db').as_posix()}"
        self.store = None
        self.stack = None
        self.addCleanup(self.dispose_store)
        self.enterContext(patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.fixture,
            "MJOBS_BROWSER_PROFILE": "default",
        }))
        self.start_stack(fresh=True)
        self.addCleanup(self.stop_stack)

    def start_mock(self, port=None):
        if self.mock is not None:
            raise AssertionError("Owned fixture mock is already running")
        context = (
            fixture_server(receipt_file=self.receipt_file) if port is None
            else fixture_server_at_port(self.receipt_file, port)
        )
        self.fixture = context.__enter__()
        self.mock = context
        self.mock_port = int(self.fixture.rsplit(":", 1)[1])

    def stop_mock(self):
        context = getattr(self, "mock", None)
        self.mock = None
        if context is not None:
            context.__exit__(None, None, None)

    def dispose_store(self):
        store = getattr(self, "store", None)
        if store is not None:
            store.engine.dispose()
            self.store = None

    def work(self, stopping):
        """Stand in for the queue: run each saved operation through the real worker task."""
        while not stopping.wait(0.1):
            with self.store.engine.connect() as connection:
                queued = connection.execute(select(m.operations.c.id).where(
                    m.operations.c.state == "QUEUED")).scalars().all()
            for operation_id in queued:
                execute_operation(operation_id)

    def start_stack(self, *, fresh=False):
        if self.store is not None:
            self.store.engine.dispose()
        self.store = Store(self.database_url)
        if fresh:
            self.store.migrate()
            self.store.bind_workspace_mode("FIXTURE")
        app = create_app(self.store, self.fixture, self.root,
                         "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        socket = bound_browser_socket()
        self.port = socket.getsockname()[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        stopping = threading.Event()
        api = threading.Thread(
            target=run_owned_browser_server, args=(server,),
            kwargs={"sockets": [socket]}, daemon=True,
        )
        worker = threading.Thread(target=self.work, args=(stopping,), daemon=True)
        self.stack = {
            "server": server, "socket": socket, "api": api,
            "worker": worker, "stopping": stopping,
        }
        api.start()
        worker.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if time.monotonic() > deadline or not api.is_alive():
                self.stop_stack()
                self.fail("Owned fixture API did not start")
            time.sleep(0.02)

    def stop_stack(self):
        stack = getattr(self, "stack", None)
        if stack is None:
            return
        self.stack = None
        stack["stopping"].set()
        stack["server"].should_exit = True
        stack["worker"].join(timeout=60)
        stack["api"].join(timeout=10)
        stack["socket"].close()
        self.assertFalse(
            stack["worker"].is_alive() or stack["api"].is_alive(),
            "Owned fixture did not stop",
        )

    def test_confirmed_mock_flow_reads_back_after_fresh_runtime_restart(self):
        evidence = mock_e2e.run(self.origin)
        self.assertEqual(evidence["result"], "PASS")
        self.assertTrue(self.receipt_file.is_file())
        receipts = json.loads(self.receipt_file.read_text(encoding="utf-8"))
        self.assertEqual(
            receipts[evidence["application_id"]]["submission_count"], 1,
        )
        application_root = self.root / evidence["application_id"]
        profile = browser_profile_path(application_root, initialize=False)
        self.assertEqual(profile, application_root / "browser-profile")
        browser_metadata = read_browser_profile_metadata(
            application_root, profile, provider="mock-ats", site=self.fixture,
        )
        self.assertIsNotNone(browser_metadata)
        self.assertEqual(browser_metadata["status"], "AUTHENTICATION_UNKNOWN")
        previous_origin = self.fixture
        mock_port = self.mock_port
        self.stop_stack()
        self.stop_mock()
        # Replace the mock runtime on the same loopback origin with a fresh
        # server that can only serve the persisted receipt file; the stopped
        # pre-restart mock process cannot satisfy confirmation-check.
        self.start_mock(port=mock_port)
        self.assertEqual(self.fixture, previous_origin)
        self.start_stack()
        self.assertEqual(
            read_browser_profile_metadata(
                application_root, browser_profile_path(
                    application_root, initialize=False
                ),
                provider="mock-ats", site=self.fixture,
            ),
            browser_metadata,
        )
        with compose_smoke.fixture_http(self.port) as request:
            readback = compose_smoke.verify_restart_readback(
                request, evidence, request_id="local-restart-readback-0001",
            )
        self.assertEqual(readback["result"], "PASS")
        self.assertEqual(readback["state"], "CONFIRMED")
        self.assertEqual(readback["application_id"], evidence["application_id"])
        self.assertEqual(readback["operation_id"], evidence["operation_id"])
        self.assertEqual(readback["submission_count"], 1)
        self.assertEqual(readback["provider_receipt_verified"], True)
        self.assertEqual(
            sorted(readback["documents"], key=lambda row: row["kind"]),
            sorted(
                [{"id": row["id"], "kind": row["kind"], "sha256": row["sha256"]}
                 for row in evidence["documents"]],
                key=lambda row: row["kind"],
            ),
        )


if __name__ == "__main__":
    unittest.main()
