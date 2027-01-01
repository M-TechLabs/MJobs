"""Issue #136: malformed persisted metadata and ordinary policy refusals.

The readback route must answer malformed persisted preflight values with the
existing scoped REVIEW_REQUIRED empty response instead of a server error, and
the ordinary mock adapter policy-unavailable and non-object-metadata paths must
fail closed before any browser or request is admitted.
"""
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import uvicorn

from apps.api.main import create_app
from fixtures.mock_server import create_mock_app, fixture_server
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


SENTINEL = "SYNTHETIC_ANSWER_VALUE_MUST_NOT_BE_ECHOED"


class _PayloadApp:
    def __init__(self, app, payload):
        self.app = app
        self.payload = payload

    async def __call__(self, scope, receive, send):
        if (scope.get("type") == "http"
                and scope.get("method") == "GET"
                and scope.get("path") == "/ats/questions/B"):
            body = json.dumps(self.payload).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


@contextmanager
def _payload_server(payload):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    app = _PayloadApp(create_mock_app(), payload)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True,
    )
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("Synthetic metadata server failed to start")
            time.sleep(0.02)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        if thread.is_alive():
            raise RuntimeError("Synthetic metadata server did not stop")


def _mapping(**overrides):
    row = {
        "field_id": "country",
        "question": "Country",
        "type": "select",
        "required": True,
        "visible": True,
        "depends_on": None,
        "options": ["United States", "Canada"],
        "repeatable": False,
        "type_explicit": True,
        "sensitivity": "STANDARD",
        "ambiguous": False,
        "supported": True,
        "manual_review_required": False,
        "current_value": SENTINEL,
    }
    row.update(overrides)
    return row


class DynamicApplicationFieldsPreflightMalformed136Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-dynamic-preflight-malformed-136-",
        )
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'preflight.db').as_posix()}"
        )
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile["answers"].append({
            "id": "synthetic-answer",
            "question": "Synthetic validation question",
            "text": SENTINEL,
            "source": "Synthetic fixture",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        })
        self.store.save_profile(profile)

    def _base_report(self, application):
        return {
            "result": "UNKNOWN",
            "reason": "FORM_ANALYSIS_REQUIRES_REVIEW",
            "observed_at": "2026-12-27T00:00:00Z",
            "profile_version": application["profile_version"],
            "document_version": application["document_version"],
            "route_id": application["route_id"],
            "provider": "mock-ats",
            "tenant": "example",
            "requisition": "A",
            "metadata_fingerprint": "a" * 64,
            "optional_sections": [],
            "mappings": [_mapping()],
        }

    def _persist(self, application_id, report):
        with self.store.engine.begin() as connection:
            self.store._audit(
                connection, application_id,
                "APPLICATION_QUESTION_PREFLIGHT", report,
            )

    def test_malformed_persisted_result_and_sensitivity_fail_closed(self):
        with fixture_server() as origin:
            store = self.store
            root = self.root
            discover(store, origin, "fixture")
            job_id = store.jobs("fixture")[0]["id"]
            application_id = prepare(store, job_id, "fixture", root)
            application = store.application(application_id)
            client = TestClient(create_app(
                store, origin, root, operation_mode="FIXTURE",
            ))
            self.addCleanup(client.close)
            url = (
                f"/profiles/fixture/applications/{application_id}/dynamic-fields"
            )
            expected = {
                "profile_id": "fixture",
                "application_id": application_id,
                "fingerprint": None,
                "status": "REVIEW_REQUIRED",
                "fields": [],
            }

            cases = {
                "result_list": {"result": ["UNKNOWN"]},
                "result_object": {"result": {"value": "UNKNOWN"}},
                "mapping_sensitivity_list": {
                    "mappings": [_mapping(sensitivity=["STANDARD"])],
                },
                "mapping_sensitivity_object": {
                    "mappings": [_mapping(sensitivity={"value": "STANDARD"})],
                },
                "dynamic_sensitivity_list": {
                    "dynamic_fields": [_mapping(sensitivity=["STANDARD"])],
                },
                "blocked_reason_with_malformed_metadata": {
                    "reason": "INVALID_QUESTION_METADATA",
                    "result": ["UNKNOWN"],
                    "mappings": [
                        _mapping(sensitivity={"value": "STANDARD"}),
                    ],
                },
            }
            for name, overrides in cases.items():
                with self.subTest(name=name):
                    report = self._base_report(application)
                    report.update(overrides)
                    self._persist(application_id, report)

                    response = client.get(url)

                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json(), expected)
                    self.assertNotIn("Country", response.text)
                    self.assertNotIn(SENTINEL, response.text)

    def test_ordinary_mock_adapter_policy_unavailable_fails_closed(self):
        with fixture_server() as origin:
            store = self.store
            root = self.root
            discover(store, origin, "fixture")
            verify_discovered_jobs(store)
            job = next(
                row for row in store.jobs("fixture")
                if row["requisition"] == "B"
            )
            application_id = prepare(store, job["id"], "fixture", root)
            with patch(
                "services.applications.mock_adapter.sync_playwright",
                side_effect=AssertionError("browser must not launch"),
            ) as browser, patch(
                "services.applications.mock_adapter.get_answer_confidence_policy",
                side_effect=RuntimeError("SYNTHETIC_PRIVATE_ERROR"),
            ):
                application = mock_adapter.apply_mock(
                    store, application_id, origin, root, submit=False,
                )
            browser.assert_not_called()

            self.assertEqual(application["state"], "REVIEW_REQUIRED")
            self.assertEqual(
                application["trace"][-1], "QUESTION_PREFLIGHT_UNKNOWN",
            )
            self.assertEqual(store.count("application_attempts"), 0)

            client = TestClient(create_app(
                store, origin, root, operation_mode="FIXTURE",
            ))
            self.addCleanup(client.close)
            application_url = (
                f"/profiles/fixture/applications/{application_id}"
            )
            readback = client.get(application_url)
            self.assertEqual(readback.status_code, 200, readback.text)
            preflight = readback.json()["question_preflight"]
            self.assertEqual(preflight["result"], "UNKNOWN")
            self.assertEqual(preflight["reason"], "ANSWER_POLICY_UNAVAILABLE")
            self.assertIs(preflight["is_current"], True)
            self.assertNotIn("SYNTHETIC_PRIVATE_ERROR", readback.text)
            self.assertNotIn(SENTINEL, readback.text)

            fields = client.get(application_url + "/dynamic-fields")
            self.assertEqual(fields.status_code, 200, fields.text)
            self.assertEqual(fields.json(), {
                "profile_id": "fixture",
                "application_id": application_id,
                "fingerprint": None,
                "status": "REVIEW_REQUIRED",
                "fields": [],
            })
            self.assertNotIn("Country", fields.text)
            self.assertNotIn(SENTINEL, fields.text)

    def test_ordinary_mock_adapter_non_object_metadata_fails_closed(self):
        with _payload_server([]) as origin:
            store = self.store
            root = self.root
            discover(store, origin, "fixture")
            verify_discovered_jobs(store)
            job = next(
                row for row in store.jobs("fixture")
                if row["requisition"] == "B"
            )
            application_id = prepare(store, job["id"], "fixture", root)
            with patch(
                "services.applications.mock_adapter.sync_playwright",
                side_effect=AssertionError("browser must not launch"),
            ) as browser:
                application = mock_adapter.apply_mock(
                    store, application_id, origin, root, submit=False,
                )
            browser.assert_not_called()

            self.assertEqual(application["state"], "REVIEW_REQUIRED")
            self.assertEqual(
                application["trace"][-1], "QUESTION_PREFLIGHT_UNKNOWN",
            )
            self.assertEqual(store.count("application_attempts"), 0)

            client = TestClient(create_app(
                store, origin, root, operation_mode="FIXTURE",
            ))
            self.addCleanup(client.close)
            application_url = (
                f"/profiles/fixture/applications/{application_id}"
            )
            readback = client.get(application_url)
            self.assertEqual(readback.status_code, 200, readback.text)
            preflight = readback.json()["question_preflight"]
            self.assertEqual(preflight["result"], "UNKNOWN")
            self.assertEqual(preflight["reason"], "QUESTION_METADATA_UNAVAILABLE")
            self.assertIs(preflight["is_current"], True)
            self.assertNotIn(SENTINEL, readback.text)

            fields = client.get(application_url + "/dynamic-fields")
            self.assertEqual(fields.status_code, 200, fields.text)
            self.assertEqual(fields.json(), {
                "profile_id": "fixture",
                "application_id": application_id,
                "fingerprint": None,
                "status": "REVIEW_REQUIRED",
                "fields": [],
            })
            self.assertNotIn(SENTINEL, fields.text)


if __name__ == "__main__":
    unittest.main()
