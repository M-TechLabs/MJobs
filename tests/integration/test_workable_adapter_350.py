"""Workable profile-scoped durable form-review contract for MJ-REQ-122.A05."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from workers.application_form_review import _safe_report, handle_form_review
from workers.tasks import execute_operation


class WorkableAdapter350IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-workable-350-")
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'workable.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        foreign_profile = dict(PROFILE)
        foreign_profile["id"] = "other-fixture"
        self.store.save_profile(foreign_profile)
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
            self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        application = self.store.application(self.application_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(provider="workable", tenant="acme", requisition="abc123",
                     url="https://apply.workable.com/acme/j/abc123"))
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))
        self.path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_custom_question_is_durably_reviewed_without_values_or_form_actions(self):
        question = "Why do you want to join this synthetic team?"
        private_value = "SYNTHETIC_PRIVATE_350"
        markup = (
            "<form><label for='custom-question'>" + question + "</label>"
            "<input id='custom-question' name='custom_question' type='text' "
            "value='" + private_value + "' required></form>"
        ).encode()
        application_before = self.store.application(self.application_id)
        before_state = application_before["state"]
        request_id = "workable-350-custom-question"
        expected = {
            "status": "REVIEW_REQUIRED", "reason": "DOM_INSPECTION_REQUIRED",
            "fields": [],
        }
        queued = self.client.post(self.path, json={"request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]

        class FakeResponse:
            headers = {"content-type": "text/html; charset=utf-8"}
            content = markup

        class FakeReadOnlyClient:
            def __init__(self, website, check=None, total_timeout=None):
                self.website = website
                self.check = check

            def get(self, url):
                self.check()
                if url != self.website:
                    raise AssertionError("Worker changed the selected Workable route")
                response = FakeResponse()
                response.url = url
                return response

            def allowed(self, url):
                return url == self.website

            def close(self):
                pass

            def post(self, *args, **kwargs):
                raise AssertionError("Form review must never submit")

        network_attempts = []

        def reject_network(*args, **kwargs):
            network_attempts.append((args, kwargs))
            raise AssertionError("Workable form review attempted network access")

        worker_reports = []

        def capture_worker_report(*args, **kwargs):
            report = handle_form_review(*args, **kwargs)
            worker_reports.append(report)
            return report

        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "documents"),
        }), patch("workers.tasks.PublicCompanyClient", FakeReadOnlyClient), \
             patch("workers.tasks.handle_form_review", side_effect=capture_worker_report), \
             patch("services.applications.owned_ats_execution.sync_playwright",
                   side_effect=AssertionError("Review must not launch a browser")), \
             patch("socket.socket.connect", side_effect=reject_network), \
             patch("socket.socket.connect_ex", side_effect=reject_network), \
             patch("socket.create_connection", side_effect=reject_network), \
             patch("socket.getaddrinfo", side_effect=reject_network), \
             patch("socket.gethostbyname", side_effect=reject_network), \
             patch("socket.gethostbyname_ex", side_effect=reject_network), \
             patch("socket.gethostbyaddr", side_effect=reject_network):
            result = execute_operation(operation_id)

        self.assertEqual(network_attempts, [])
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(len(worker_reports), 1)
        self.assertEqual(worker_reports[0]["analysis"], expected)
        self.store.engine.dispose()
        reopened = Store(self.database_url)
        reopened_client = TestClient(create_app(
            reopened, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        try:
            exact = reopened_client.get(f"{self.path}/{request_id}")
            latest = reopened_client.get(self.path + "/latest")
            operation_response = reopened_client.get(f"/operations/{operation_id}")
            application_response = reopened_client.get(
                f"/profiles/fixture/applications/{self.application_id}"
            )
            attempts_response = reopened_client.get(
                f"/profiles/fixture/applications/{self.application_id}/attempt-history"
            )
            confirmation_response = reopened_client.get(
                f"/profiles/fixture/applications/{self.application_id}/confirmation-check/latest"
            )
            foreign_review = reopened_client.get(
                f"/profiles/other-fixture/applications/{self.application_id}/form-reviews/{request_id}"
            )
            self.assertEqual(operation_response.status_code, 200, operation_response.text)
            self.assertEqual(application_response.status_code, 200, application_response.text)
            self.assertEqual(attempts_response.status_code, 200, attempts_response.text)
            self.assertEqual(confirmation_response.status_code, 200, confirmation_response.text)
            self.assertEqual(foreign_review.status_code, 404, foreign_review.text)
            self.assertEqual(operation_response.json()["state"], "COMPLETED")
            self.assertEqual(application_response.json()["state"], before_state)
            self.assertEqual(attempts_response.json()["attempts"], [])
            self.assertIsNone(confirmation_response.json()["result"])
            with reopened.engine.connect() as connection:
                operation = connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id,
                )).mappings().one()
                audit = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action == "APPLICATION_FORM_REVIEW",
                    m.audit.c.payload["operation_id"].as_string() == operation_id,
                )).mappings().one()["payload"]
            self.assertEqual(operation["params"]["provider"], "workable")
            self.assertEqual(operation["kind"], "APPLICATION_FORM_REVIEW")
            self.assertEqual(operation["entity_id"], self.application_id)
            self.assertEqual(operation["params"]["profile_id"], "fixture")
            self.assertEqual(operation["params"]["application_id"], self.application_id)
            self.assertEqual(operation["params"]["request_id"], request_id)
            validated_audit_analysis = _safe_report(audit["analysis"], provider="workable")
            self.assertEqual(validated_audit_analysis, expected)
            serialized = str((queued.json(), result, worker_reports, exact.json(), latest.json(),
                              operation_response.json(), application_response.json(),
                              attempts_response.json(), confirmation_response.json(), audit))
            self.assertNotIn(question, serialized)
            self.assertNotIn(private_value, serialized)
        finally:
            reopened_client.close()
            reopened.engine.dispose()
        self.assertEqual(exact.json()["analysis"], expected)
        self.assertEqual(latest.json()["analysis"], expected)


if __name__ == "__main__":
    unittest.main()
