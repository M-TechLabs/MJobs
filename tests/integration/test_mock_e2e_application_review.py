"""cli.mock_e2e reviews its saved answers for the application before it submits."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import uvicorn
from sqlalchemy import select

from apps.api.main import create_app
from cli import mock_e2e
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.answer_review_gate import ACTION
from tools.dev import compose_smoke
from workers.tasks import execute_operation


class MockE2EApplicationReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="mjobs-mock-e2e-")))
        self.fixture = self.enterContext(fixture_server())
        self.database_url = f"sqlite:///{(self.root / 'e2e.db').as_posix()}"
        self.store = None
        self.stack = None
        self.addCleanup(self.dispose_store)
        self.enterContext(patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.fixture,
        }))
        self.start_stack(fresh=True)
        self.addCleanup(self.stop_stack)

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

    def reviews(self):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.audit.c.payload).where(
                m.audit.c.action == ACTION)).scalars().all()

    def test_saved_answers_are_reviewed_for_this_application_before_submit(self):
        evidence = mock_e2e.run(self.origin)
        self.assertEqual(evidence["result"], "PASS")
        reviews = self.reviews()
        self.assertEqual({row["question_id"] for row in reviews},
                         {"country", "fixture_question", "remote"})
        self.assertEqual(len({row["application_id"] for row in reviews}), 1)

    def test_submit_without_a_recorded_review_stays_blocked(self):
        # The review endpoint answers normally but saves nothing.
        with patch("services.applications.answer_review_gate.record_application_answer_review",
                   return_value={}), \
                self.assertRaisesRegex(RuntimeError, "Operation failed: REVIEW_REQUIRED"):
            mock_e2e.run(self.origin)
        self.assertEqual(self.reviews(), [])
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.attempts.c.id)).all(), [])

    def test_confirmed_mock_flow_reads_back_after_application_restart(self):
        evidence = mock_e2e.run(self.origin)
        self.assertEqual(evidence["result"], "PASS")
        self.stop_stack()
        self.start_stack()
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
