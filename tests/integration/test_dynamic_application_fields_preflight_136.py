"""Issue #136: malformed ATS metadata must not read back as dynamic fields.

Runs the ordinary mock adapter entry point against a local loopback ATS that
returns mismatched question metadata, then reads the persisted result through
the ordinary application and dynamic-fields HTTP endpoints. No browser, live
provider, real application, or external network is used.
"""
import json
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
from sqlalchemy import select, update
import uvicorn

from apps.api.main import create_app
from fixtures.mock_server import create_mock_app, fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.applications.form_analysis import analyze_questionnaire
from services.applications.mock_adapter import _include_question_shape
from services.applications.preflight import (
    build_dynamic_form_snapshot,
    persist_preflight,
)
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


SENTINEL = "SYNTHETIC_ANSWER_VALUE_MUST_NOT_BE_ECHOED"
MALFORMED_METADATA = {
    "provider": "other-ats",
    "tenant": "example",
    "requisition": "B",
    "revision": 1,
    "questions": [{
        "id": "country",
        "label": "Country",
        "required": True,
        "requirements": {"answer_ids": ["country"]},
    }],
}


class _MalformedMetadataApp:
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
def _malformed_metadata_server(payload):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    app = _MalformedMetadataApp(create_mock_app(), payload)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True,
    )
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("Malformed metadata fixture server failed to start")
            time.sleep(0.02)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        if thread.is_alive():
            raise RuntimeError("Malformed metadata fixture server did not stop")


class DynamicApplicationFieldsPreflight136Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-dynamic-preflight-136-",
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

    def test_malformed_metadata_never_reads_back_as_dynamic_fields(self):
        store = self.store
        root = self.root
        with _malformed_metadata_server(MALFORMED_METADATA) as origin:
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
            self.assertEqual(persisted[0]["reason"], "INVALID_QUESTION_METADATA")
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
            self.assertEqual(
                httpx.get(
                    origin + "/_test/request-counts", trust_env=False,
                ).json(),
                {"review": 0, "submit": 0},
            )
            preflight = readback.json()["question_preflight"]
            self.assertEqual(preflight["result"], "UNKNOWN")
            self.assertEqual(preflight["reason"], "INVALID_QUESTION_METADATA")
            self.assertIs(preflight["is_current"], True)
            self.assertTrue(any(
                blocker["category"] == "UNKNOWN_QUESTION"
                and "INVALID_QUESTION_METADATA" in blocker["persisted_codes"]
                for blocker in readback.json()["review_blockers"]
            ))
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

    def test_legacy_preflight_without_top_level_scope_reads_back_mapped_fields(self):
        store = self.store
        root = self.root
        with fixture_server() as origin:
            discover(store, origin, "fixture")
        job = store.jobs("fixture")[0]
        application_id = prepare(store, job["id"], "fixture", root)
        application = store.application(application_id)
        questionnaire = {
            "provider": "mock-ats", "tenant": "example",
            "requisition": "A", "revision": 1,
            "questions": [{
                "id": "country", "label": "Country", "tag": "select",
                "required": True, "options": ["United States", "Canada"],
            }],
        }
        report = {
            "result": "UNKNOWN",
            "reason": "DYNAMIC_REQUIRED_FIELDS_REVIEW_REQUIRED",
            "observed_at": "2026-10-09T00:00:00Z",
            "profile_version": application["profile_version"],
            "document_version": application["document_version"],
            "route_id": application["route_id"],
            "metadata_fingerprint": "e" * 64,
            "mappings": [],
        }
        _include_question_shape(
            report, questionnaire, analyze_questionnaire(questionnaire),
        )
        self.assertIsNotNone(build_dynamic_form_snapshot(report), repr(report))
        self.assertNotIn("provider", report)
        persist_preflight(store, application_id, report)
        app = create_app(
            store, "http://127.0.0.1:1", root, operation_mode="FIXTURE",
        )
        with TestClient(app) as client:
            response = client.get(
                f"/profiles/fixture/applications/{application_id}/dynamic-fields",
            )
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["status"], "REVIEW_REQUIRED")
            self.assertRegex(body["fingerprint"], r"^[0-9a-f]{64}$")
            self.assertEqual(
                [field["id"] for field in body["fields"]], ["country"],
            )
            self.assertTrue(body["fields"][0]["supported"])

            with store.engine.begin() as connection:
                row = connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
                ).order_by(
                    m.audit.c.timestamp.desc(), m.audit.c.id.desc(),
                ).limit(1)).mappings().one()
                payload = dict(row["payload"])
                payload["provider"] = "other-ats"
                connection.execute(update(m.audit).where(
                    m.audit.c.id == row["id"],
                ).values(payload=payload))
            refused = client.get(
                f"/profiles/fixture/applications/{application_id}/dynamic-fields",
            )
            self.assertEqual(refused.status_code, 200, refused.text)
            self.assertEqual(refused.json(), {
                "profile_id": "fixture",
                "application_id": application_id,
                "fingerprint": None,
                "status": "REVIEW_REQUIRED",
                "fields": [],
            })


if __name__ == "__main__":
    unittest.main()
