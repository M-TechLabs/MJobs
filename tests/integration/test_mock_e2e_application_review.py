"""cli.mock_e2e reviews its saved answers for the application before it submits."""
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from cli import mock_e2e
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.answer_review_gate import ACTION
from workers.tasks import execute_operation


class MockE2EApplicationReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="mjobs-mock-e2e-")))
        fixture = self.enterContext(fixture_server(scenario="ordinary-only"))
        self.store = Store(f"sqlite:///{(self.root / 'e2e.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.enterContext(patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url, "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root), "MJOBS_MOCK_ORIGIN": fixture}))
        app = create_app(self.store, fixture, self.root, "redis://127.0.0.1:1/0",
                         operation_mode="FIXTURE")
        self.screen_actions = []

        @app.middleware("http")
        async def observe_screen_actions(request, call_next):
            if ("x-mjobs-owner-screen-action" in request.headers
                    or request.url.path.endswith("/answer-question-reviews/ordinary")):
                self.screen_actions.append(request.url.path)
            return await call_next(request)

        socket = bound_browser_socket()
        self.origin = f"http://127.0.0.1:{socket.getsockname()[1]}"
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        self.stopping = threading.Event()
        api = threading.Thread(target=run_owned_browser_server, args=(self.server,),
                               kwargs={"sockets": [socket]}, daemon=True)
        worker = threading.Thread(target=self.work, daemon=True)

        def stop():
            self.stopping.set()
            self.server.should_exit = True
            worker.join(timeout=60)
            api.join(timeout=10)
            socket.close()
            self.assertFalse(worker.is_alive() or api.is_alive(), "Owned fixture did not stop")

        self.addCleanup(stop)
        api.start()
        worker.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline:
                self.fail("Owned fixture API did not start")
            time.sleep(0.02)

    def work(self):
        """Stand in for the queue: run each saved operation through the real worker task."""
        while not self.stopping.wait(0.1):
            with self.store.engine.connect() as connection:
                queued = connection.execute(select(m.operations.c.id).where(
                    m.operations.c.state == "QUEUED")).scalars().all()
            for operation_id in queued:
                execute_operation(operation_id)

    def reviews(self):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.audit.c.payload).where(
                m.audit.c.action == ACTION)).scalars().all()

    def test_saved_answers_are_reviewed_for_this_application_before_submit(self):
        evidence = mock_e2e.run(self.origin)
        self.assertEqual(evidence["result"], "PASS")
        self.assertEqual(self.screen_actions, [])
        saved = self.store.profile(self.store.profiles()[0]["id"])
        self.assertNotIn("reviewed_ordinary_questions", saved["preferences"])
        self.assertNotIn("country", {row["id"] for row in saved["answers"]})
        reviews = self.reviews()
        self.assertEqual({row["question_id"] for row in reviews},
                         {"fixture_question", "remote"})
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


if __name__ == "__main__":
    unittest.main()
