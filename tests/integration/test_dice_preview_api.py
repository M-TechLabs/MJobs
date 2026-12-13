"""Connected API contract for the explicit Dice discovery preview."""
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import inspect

from apps.api.main import create_app
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


class DicePreviewApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-dice-preview-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'jobs.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(dict(PROFILE))
        self.calls = []

        def search(keyword, location=None):
            self.calls.append((keyword, location))
            return [{"title": "Platform Engineer", "company": "Example Co",
                     "url": "https://www.dice.com/job-detail/example"}]

        provider = types.ModuleType("services.discovery.dice_preview")
        provider.search_dice_jobs = search
        self.provider_patch = patch.dict(sys.modules, {provider.__name__: provider})
        self.provider_patch.start()
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL"))

    def tearDown(self):
        self.client.close()
        self.provider_patch.stop()
        self.store.engine.dispose()
        self.directory.cleanup()

    def _counts(self):
        with self.store.engine.connect() as connection:
            return {table: connection.exec_driver_sql(
                f'SELECT COUNT(*) FROM "{table}"').scalar_one()
                for table in inspect(connection).get_table_names()}

    def test_manual_preview_is_ephemeral_and_sends_only_query(self):
        before = self._counts()
        response = self.client.post(
            "/profiles/fixture/source-previews/dice",
            json={"keyword": "Platform Engineer", "location": "Remote"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "provider": "dice",
            "jobs": [{"title": "Platform Engineer", "company": "Example Co",
                      "url": "https://www.dice.com/job-detail/example"}],
        })
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.calls, [("Platform Engineer", "Remote")])
        self.assertEqual(self._counts(), before)

    def test_absent_profile_does_not_call_provider(self):
        response = self.client.post(
            "/profiles/missing/source-previews/dice", json={"keyword": "Engineer"})

        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.calls, [])

    def test_invalid_request_does_not_call_provider(self):
        for body in ({"keyword": ""}, {"keyword": "Engineer", "resume": "private"},
                     {"keyword": 42}):
            with self.subTest(body=body):
                response = self.client.post(
                    "/profiles/fixture/source-previews/dice", json=body)
                self.assertEqual(response.status_code, 422)
        self.assertEqual(self.calls, [])

    def test_provider_failure_is_fixed_and_does_not_reflect_error(self):
        provider = sys.modules["services.discovery.dice_preview"]
        before = self._counts()

        def fail(*args, **kwargs):
            raise RuntimeError("private query and provider response")

        provider.search_dice_jobs = fail
        response = self.client.post(
            "/profiles/fixture/source-previews/dice", json={"keyword": "Engineer"})

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": {"code": "DICE_PREVIEW_UNAVAILABLE"}})
        self.assertNotIn("private", response.text)
        self.assertEqual(self._counts(), before)

    def test_unavailable_provider_is_fixed_and_sanitized(self):
        sys.modules.pop("services.discovery.dice_preview")

        response = self.client.post(
            "/profiles/fixture/source-previews/dice", json={"keyword": "Engineer"})

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": {"code": "DICE_PREVIEW_UNAVAILABLE"}})

    def test_fixture_mode_returns_accessible_code_without_provider_call(self):
        fixture_store = Store(f"sqlite:///{(self.root / 'fixture.db').as_posix()}")
        fixture_store.migrate()
        fixture_client = TestClient(create_app(
            fixture_store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE"))
        try:
            fixture_store.save_profile(dict(PROFILE))
            response = fixture_client.post(
                "/profiles/fixture/source-previews/dice", json={"keyword": "Engineer"})
        finally:
            fixture_client.close()
            fixture_store.engine.dispose()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"detail": {"code": "DICE_PREVIEW_FIXTURE_MODE"}})
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
