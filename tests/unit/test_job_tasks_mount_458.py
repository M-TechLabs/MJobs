"""Job-task routes are mounted in the real app and stay local-only (Refs #458)."""
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


class JobTasksMount458Tests(unittest.TestCase):
    def test_mounted_routes_fail_closed_for_unknown_profile(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-task-mount-458-") as directory:
            store = Store(f"sqlite:///{(Path(directory) / 'mount.db').as_posix()}")
            store.migrate()
            try:
                client = TestClient(create_app(store, "http://127.0.0.1:1", directory))
                store.save_profile(dict(PROFILE))
                paths = client.get("/openapi.json").json()["paths"]
                self.assertIn("/profiles/{profile_id}/jobs/{job_id}/tasks", paths)
                self.assertIn("/profiles/{profile_id}/task-reminders/scan", paths)
                self.assertEqual(set(paths["/profiles/{profile_id}/task-reminders"]), {"get"})
                # A real profile may list reminders, but an unmatched job stays hidden.
                self.assertEqual(client.get("/profiles/fixture/task-reminders").json(), [])
                self.assertEqual(client.get("/profiles/fixture/jobs/unmatched/tasks").status_code, 404)
                self.assertEqual(client.get("/profiles/ghost/task-reminders").status_code, 404)
                self.assertEqual(client.get("/profiles/ghost/jobs/j/tasks").status_code, 404)
                self.assertEqual(client.post("/profiles/ghost/task-reminders/scan").status_code, 404)
            finally:
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
