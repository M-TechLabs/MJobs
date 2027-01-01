"""MJ-REQ-172 / issue #173: bounded public error envelopes and validation privacy.

Synthetic hosts, profile records and benign marker strings only. No deployed
host is contacted and no exploit, payload or attack reproduction is built: the
tests exercise ordinary request validation and handled error envelopes that
ordinary clients rely on, on both local and configured-public hosts.
"""
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.api.main import BROWSER_SECURITY_HEADERS, create_app
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE

PUBLIC_HOST = "mjobs.example.test"
PUBLIC_ORIGIN = f"https://{PUBLIC_HOST}"
HSTS = "max-age=31536000; includeSubDomains"
MARKER = "SYNTHETIC_BENIGN_VALIDATION_MARKER_173"


class WebErrorEnvelopePrivacy173Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-error-envelope-173-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'envelope.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))
        self.clients = []

    def tearDown(self):
        for client in self.clients:
            client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def client(self, public_host=""):
        with patch.dict(os.environ, {"MJOBS_PUBLIC_HOST": public_host}):
            app = create_app(
                self.store, "http://127.0.0.1:8090", self.root,
                "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
            )
        client = TestClient(app)
        self.clients.append(client)
        return client

    def public_headers(self, **extra):
        return {"host": PUBLIC_HOST, "origin": PUBLIC_ORIGIN, **extra}

    def assert_private_error_headers(self, response, *, public):
        self.assertEqual(response.headers.get("content-type"), "application/json")
        for name, value in BROWSER_SECURITY_HEADERS.items():
            self.assertEqual(response.headers.get(name.lower()), value, name)
        if public:
            self.assertEqual(response.headers.get("strict-transport-security"), HSTS)
        else:
            self.assertNotIn("strict-transport-security", response.headers)
        self.assertNotIn("set-cookie", response.headers)
        self.assertNotIn(MARKER, response.text)

    def assert_bounded_validation_item(self, item):
        self.assertEqual(set(item), {"loc", "msg", "type"})
        self.assertIsInstance(item["loc"], list)
        self.assertLessEqual(len(item["loc"]), 6)
        self.assertIn(item["loc"][0], ("body", "query", "path", "header", "cookie"))
        for part in item["loc"][1:]:
            if type(part) is int:
                self.assertGreaterEqual(part, 0)
                self.assertLessEqual(part, 100_000)
            else:
                self.assertEqual(part, "[field]")
        self.assertNotIn(MARKER, item["msg"])
        self.assertNotIn(MARKER, item["type"])

    def test_public_profile_validation_errors_use_bounded_private_envelope(self):
        before_profile = self.store.profile("fixture")
        client = self.client(PUBLIC_HOST)

        body_error = client.put("/profiles", headers=self.public_headers(), json={
            "id": "fixture",
            "name": "Synthetic profile",
            "email": MARKER,
            "unexpected_" + MARKER: "synthetic-benign-value",
        })
        self.assertEqual(body_error.status_code, 422)
        self.assert_private_error_headers(body_error, public=True)
        payload = body_error.json()
        self.assertEqual(set(payload), {"detail"})
        self.assertIsInstance(payload["detail"], list)
        self.assertLessEqual(len(payload["detail"]), 32)
        for item in payload["detail"]:
            self.assert_bounded_validation_item(item)
        self.assertEqual(
            {item["msg"] for item in payload["detail"]},
            {"Invalid string format", "Unexpected field"},
        )
        self.assertEqual(
            {item["type"] for item in payload["detail"]},
            {"string_pattern_mismatch", "extra_forbidden"},
        )

        query_error = client.get(
            "/profiles/fixture/audit-history", headers=self.public_headers(),
            params={"limit": MARKER},
        )
        self.assertEqual(query_error.status_code, 422)
        self.assert_private_error_headers(query_error, public=True)
        self.assertEqual(query_error.json(), {"detail": [{
            "loc": ["query", "[field]"],
            "msg": "Expected an integer",
            "type": "int_parsing",
        }]})

        malformed_json = client.put(
            "/profiles", headers=self.public_headers(**{"content-type": "application/json"}),
            content=b'{"email": "' + MARKER.encode() + b'",',
        )
        self.assertEqual(malformed_json.status_code, 422)
        self.assert_private_error_headers(malformed_json, public=True)
        invalid_items = malformed_json.json()["detail"]
        self.assertEqual(len(invalid_items), 1)
        invalid_item = invalid_items[0]
        self.assertEqual(invalid_item["msg"], "Invalid JSON")
        self.assertEqual(invalid_item["type"], "json_invalid")
        self.assertEqual(invalid_item["loc"][0], "body")
        self.assertEqual(len(invalid_item["loc"]), 2)
        self.assertIs(type(invalid_item["loc"][1]), int)
        self.assertGreaterEqual(invalid_item["loc"][1], 0)
        self.assertLessEqual(invalid_item["loc"][1], 100_000)

        self.assertEqual(self.store.profile("fixture"), before_profile)
        self.assertEqual(self.store.count("career_profiles"), 1)

    def test_public_route_specific_fixed_envelopes_stay_stable(self):
        client = self.client(PUBLIC_HOST)

        credential = client.put(
            "/profiles/fixture/provider-credentials/openai",
            headers=self.public_headers(),
            json={"secret": "synthetic-benign-secret", MARKER: "synthetic-benign-value"},
        )
        self.assertEqual(credential.status_code, 422)
        self.assert_private_error_headers(credential, public=True)
        self.assertEqual(credential.json(), {
            "detail": {"code": "CREDENTIAL_INPUT_INVALID"},
        })
        self.assertEqual(self.store.provider_credentials("fixture"), [])

        settings = client.put(
            "/profiles/fixture/ai-task-settings",
            headers=self.public_headers(),
            json={"tasks": {}, MARKER: "synthetic-benign-value"},
        )
        self.assertEqual(settings.status_code, 422)
        self.assert_private_error_headers(settings, public=True)
        self.assertEqual(settings.json(), {
            "detail": {"code": "AI_TASK_CONFIG_INVALID"},
        })

    def test_public_handled_errors_use_json_envelopes_without_private_headers(self):
        client = self.client(PUBLIC_HOST)

        missing = client.get(
            "/profiles/fixture/not-a-route", headers=self.public_headers(),
            follow_redirects=False,
        )
        self.assertEqual(missing.status_code, 404)
        self.assert_private_error_headers(missing, public=True)
        self.assertEqual(missing.json(), {"detail": "Not Found"})

        method = client.post(
            "/health", headers=self.public_headers(), json={},
            follow_redirects=False,
        )
        self.assertEqual(method.status_code, 405)
        self.assert_private_error_headers(method, public=True)
        self.assertEqual(method.json(), {"detail": "Method Not Allowed"})

        denied = client.get(
            "/profiles", headers={"host": PUBLIC_HOST}, follow_redirects=False,
        )
        self.assertEqual(denied.status_code, 403)
        self.assert_private_error_headers(denied, public=True)
        self.assertEqual(denied.json(), {
            "detail": "Same-origin browser context required",
        })

    def test_local_validation_envelope_stays_private_without_hsts(self):
        client = self.client()
        response = client.put("/profiles", headers={
            "host": "127.0.0.1:8090",
        }, json={
            "id": "fixture",
            "name": "Synthetic profile",
            "email": MARKER,
            "unexpected_" + MARKER: "synthetic-benign-value",
        })
        self.assertEqual(response.status_code, 422)
        self.assert_private_error_headers(response, public=False)
        payload = response.json()
        self.assertEqual(set(payload), {"detail"})
        self.assertLessEqual(len(payload["detail"]), 32)
        for item in payload["detail"]:
            self.assert_bounded_validation_item(item)


if __name__ == "__main__":
    unittest.main()
