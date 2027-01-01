"""Issue #136: blocked preflight metadata without a fingerprint fails closed.

The prior malformed-metadata witness covers serializable rejected metadata.
This witness covers the ordinary mock adapter path when the local synthetic
ATS does not provide usable question metadata, plus every blocked preflight
reason with a null metadata fingerprint. No browser, live provider, or
external network is used.
"""
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from sqlalchemy import select
import uvicorn

from apps.api.dynamic_application_fields import _BLOCKED_PREFLIGHT_REASONS
from apps.api.main import create_app
from fixtures.mock_server import create_mock_app, fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


SENTINEL = "SYNTHETIC_ANSWER_VALUE_MUST_NOT_BE_ECHOED"


class _UnavailableMetadataApp:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope.get("type") == "http"
                and scope.get("method") == "GET"
                and scope.get("path") == "/ats/questions/B"):
            body = b'{"detail":"unavailable"}'
            await send({
                "type": "http.response.start",
                "status": 404,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


@contextmanager
def _unavailable_metadata_server():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    app = _UnavailableMetadataApp(create_mock_app())
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True,
    )
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("Unavailable metadata fixture server failed to start")
            time.sleep(0.02)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        if thread.is_alive():
            raise RuntimeError("Unavailable metadata fixture server did not stop")


def _mapping():
    return [{
        "question_id": "country",
        "kind": "select",
        "label": "Country",
        "required": True,
        "visible": True,
        "dependent_on": None,
        "choices": ["United States", "Canada"],
        "repeatable": False,
        "type_explicit": True,
        "sensitivity": "STANDARD",
        "ambiguous": False,
        "supported": True,
        "manual_review_required": False,
        "current_value": SENTINEL,
    }]


class DynamicApplicationFieldsPreflightUnavailable136Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-dynamic-preflight-unavailable-136-",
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

    def test_unavailable_metadata_through_ordinary_mock_adapter_fails_closed(self):
        root = self.root
        store = self.store
        with _unavailable_metadata_server() as origin:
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
            self.assertEqual(
                httpx.get(
                    origin + "/_test/request-counts", trust_env=False,
                ).json(),
                {"review": 0, "submit": 0},
            )
            self.assertEqual(
                httpx.get(
                    origin + "/ats/receipts/" + application_id,
                    trust_env=False,
                ).json(),
                {"status": "not_found"},
            )
            with store.engine.connect() as connection:
                persisted = [row["payload"] for row in connection.execute(
                    select(m.audit).where(
                        m.audit.c.entity_id == application_id,
                        m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
                    ).order_by(m.audit.c.timestamp, m.audit.c.id)
                ).mappings()]
            self.assertEqual(len(persisted), 1)
            self.assertEqual(persisted[0]["result"], "UNKNOWN")
            self.assertEqual(
                persisted[0]["reason"], "QUESTION_METADATA_UNAVAILABLE",
            )
            self.assertIsNone(persisted[0]["metadata_fingerprint"])
            self.assertNotIn(SENTINEL, str(persisted[0]))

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
            self.assertEqual(
                preflight["reason"], "QUESTION_METADATA_UNAVAILABLE",
            )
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
            self.assertNotIn("Country", fields.text)
            self.assertNotIn(SENTINEL, fields.text)

    def test_every_blocked_reason_with_null_fingerprint_refuses_readback(self):
        with fixture_server() as origin:
            root = self.root
            store = self.store
            discover(store, origin, "fixture")
            job_id = store.jobs("fixture")[0]["id"]
            application_id = prepare(store, job_id, "fixture", root)
            application = store.application(application_id)
            client = TestClient(create_app(
                store, origin, root, operation_mode="FIXTURE",
            ))
            self.addCleanup(client.close)
            url = f"/profiles/fixture/applications/{application_id}/dynamic-fields"

            for reason in _BLOCKED_PREFLIGHT_REASONS:
                with self.subTest(reason=reason):
                    report = {
                        "result": "UNKNOWN",
                        "reason": reason,
                        "observed_at": "2026-12-27T00:00:00Z",
                        "profile_version": application["profile_version"],
                        "document_version": application["document_version"],
                        "route_id": application["route_id"],
                        "provider": "mock-ats",
                        "tenant": "example",
                        "requisition": "A",
                        "metadata_fingerprint": None,
                        "optional_sections": [],
                        "mappings": _mapping(),
                    }
                    with store.engine.begin() as connection:
                        store._audit(
                            connection, application_id,
                            "APPLICATION_QUESTION_PREFLIGHT", report,
                        )
                    response = client.get(url)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json(), {
                        "profile_id": "fixture",
                        "application_id": application_id,
                        "fingerprint": None,
                        "status": "REVIEW_REQUIRED",
                        "fields": [],
                    })
                    self.assertNotIn("Country", response.text)
                    self.assertNotIn(SENTINEL, response.text)

    def test_nonblocked_review_required_reason_preserves_safe_fields(self):
        with fixture_server() as origin:
            root = self.root
            store = self.store
            discover(store, origin, "fixture")
            job_id = store.jobs("fixture")[0]["id"]
            application_id = prepare(store, job_id, "fixture", root)
            application = store.application(application_id)
            report = {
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
                "mappings": _mapping(),
            }
            with store.engine.begin() as connection:
                store._audit(
                    connection, application_id,
                    "APPLICATION_QUESTION_PREFLIGHT", report,
                )
            client = TestClient(create_app(
                store, origin, root, operation_mode="FIXTURE",
            ))
            self.addCleanup(client.close)

            response = client.get(
                f"/profiles/fixture/applications/{application_id}/dynamic-fields",
            )
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["status"], "REVIEW_REQUIRED")
            self.assertRegex(body["fingerprint"], r"^[0-9a-f]{64}$")
            self.assertEqual([field["id"] for field in body["fields"]], ["country"])
            self.assertNotIn(SENTINEL, response.text)


if __name__ == "__main__":
    unittest.main()
