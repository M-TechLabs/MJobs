"""Connected API contract for the explicit Dice discovery preview."""
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from apps.api.main import create_app
from apps.api import dice_preview as dice_api
from packages.persistence.store import Store
from services.discovery.dice_preview import (
    DICE_MCP_ENDPOINT, MCP_PROTOCOL_VERSION, DicePreviewError, search_dice_jobs,
)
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

        self.provider_patch = patch.object(dice_api, "search_dice_jobs", side_effect=search)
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
        before = self._counts()

        def fail(*args, **kwargs):
            raise DicePreviewError("DICE_NETWORK_ERROR", "private query and provider response")

        self.provider_patch.stop()
        self.provider_patch = patch.object(dice_api, "search_dice_jobs", side_effect=fail)
        self.provider_patch.start()
        response = self.client.post(
            "/profiles/fixture/source-previews/dice", json={"keyword": "Engineer"})

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": {"code": "DICE_PREVIEW_UNAVAILABLE"}})
        self.assertNotIn("private", response.text)
        self.assertEqual(self._counts(), before)

    def test_composed_client_uses_synthetic_transport_through_mounted_api(self):
        methods = []
        call_arguments = []

        def handler(request):
            self.assertEqual(str(request.url), DICE_MCP_ENDPOINT)
            self.assertEqual(request.method, "POST")
            body = json.loads(request.content)
            methods.append(body["method"])
            if body["method"] == "initialize":
                return httpx.Response(200, headers={"content-type": "application/json"}, json={
                    "jsonrpc": "2.0", "id": body["id"], "result": {
                        "protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {},
                        "serverInfo": {"name": "synthetic", "version": "1"}}})
            if body["method"] == "notifications/initialized":
                return httpx.Response(202)
            if body["method"] == "tools/call":
                call_arguments.append(body["params"]["arguments"])
                return httpx.Response(200, headers={"content-type": "application/json"}, json={
                    "jsonrpc": "2.0", "id": body["id"], "result": {
                        "structuredContent": {"data": [{"title": "Platform Engineer",
                            "companyName": "Synthetic Co",
                            "detailsPageUrl": "https://www.dice.com/job-detail/synthetic"}]}}})
            self.fail(f"Unexpected MCP method: {body['method']}")

        transport = httpx.MockTransport(handler)
        def composed_search(keyword, location=None):
            return search_dice_jobs(keyword, location, transport=transport)

        self.provider_patch.stop()
        self.provider_patch = patch.object(dice_api, "search_dice_jobs", side_effect=composed_search)
        self.provider_patch.start()
        response = self.client.post(
            "/profiles/fixture/source-previews/dice",
            json={"keyword": "Platform Engineer", "location": "Remote"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"provider": "dice", "jobs": [{
            "title": "Platform Engineer", "company": "Synthetic Co",
            "url": "https://www.dice.com/job-detail/synthetic"}]})
        self.assertEqual(methods, ["initialize", "notifications/initialized", "tools/call"])
        self.assertEqual(call_arguments, [{"keyword": "Platform Engineer",
                                          "jobs_per_page": 10, "location": "Remote"}])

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
