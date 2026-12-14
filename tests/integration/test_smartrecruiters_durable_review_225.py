"""SmartRecruiters review-only refusal through the durable profile API."""
from pathlib import Path
import socket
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
from workers.tasks import execute_operation


class SmartRecruitersDurableReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-smartrecruiters-review-")
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'review.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        with fixture_server(close_connections=True) as origin:
            discover(self.store, origin, "fixture")
            job = next(row for row in self.store.jobs("fixture")
                       if row["requisition"] == "B")
            self.application_id = prepare(self.store, job["id"], "fixture", self.root)

        self.route_url = (
            "https://jobs.smartrecruiters.com/example/"
            "743999123456789-Software-Engineer"
        )
        application = self.store.application(self.application_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(
                provider="smartrecruiters",
                tenant="example",
                requisition="743999123456789",
                url=self.route_url,
            ))
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))

        self.store.save_profile({**PROFILE, "id": "other"})
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_synthetic_form_is_durably_refused_value_free_and_profile_scoped(self):
        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        request_id = "smartrecruiters-durable-review"
        foreign_path = f"/profiles/other/applications/{self.application_id}/form-reviews"

        foreign = self.client.post(foreign_path, json={"request_id": request_id})
        self.assertEqual(foreign.status_code, 404, foreign.text)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "APPLICATION_FORM_REVIEW",
                m.operations.c.entity_id == self.application_id,
            )).all(), [])

        owning_application_state = self.store.application(self.application_id)["state"]
        queued = self.client.post(path, json={"request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        synthetic_value = "SYNTHETIC_SMARTRECRUITERS_VALUE"
        synthetic_html = (
            "<form><label for='email'>Email address</label>"
            f"<input id='email' name='email' type='email' required value='{synthetic_value}'>"
            "</form>"
        ).encode()
        provider_requests = []
        network_attempts = []

        def deny_network(name):
            def fail_closed(*args, **kwargs):
                network_attempts.append(name)
                raise AssertionError(f"unexpected network call: {name}")
            return fail_closed

        real_socket = socket.socket

        class GuardedSocket(real_socket):
            def connect(self, *args, **kwargs):
                return deny_network("socket.connect")(*args, **kwargs)

            def connect_ex(self, *args, **kwargs):
                return deny_network("socket.connect_ex")(*args, **kwargs)

        class FakeResponse:
            headers = {"content-type": "text/html; charset=utf-8"}
            content = synthetic_html

        class SyntheticPublicClient:
            def __init__(self, website, check=None, total_timeout=None):
                self.website = website
                self.check = check

            def get(self, url):
                self.check()
                provider_requests.append(url)
                if url != self.website:
                    raise AssertionError("Worker requested a different URL")
                response = FakeResponse()
                response.url = url
                return response

            def allowed(self, url):
                return url == self.website

            def close(self):
                pass

        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "documents"),
        }), patch("workers.tasks.PublicCompanyClient", SyntheticPublicClient), \
                patch.object(socket, "socket", GuardedSocket), \
                patch.object(socket, "create_connection",
                             side_effect=deny_network("socket.create_connection")), \
                patch.object(socket, "getaddrinfo",
                             side_effect=deny_network("socket.getaddrinfo")):
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(provider_requests, [
            "https://jobs.smartrecruiters.com/example/743999123456789-Software-Engineer",
        ])
        self.assertEqual(network_attempts, [])
        expected_analysis = {
            "status": "REVIEW_REQUIRED",
            "reason": "DOM_INSPECTION_REQUIRED",
            "fields": [],
        }

        reopened = Store(self.database_url)
        try:
            with TestClient(create_app(
                reopened, "http://127.0.0.1:1", self.root,
                "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
            )) as client:
                response = client.get(f"{path}/{request_id}")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["state"], "COMPLETED")
                self.assertEqual(response.json()["analysis"], expected_analysis)
                self.assertNotIn(synthetic_value, response.text)
                self.assertNotIn("Email address", response.text)
                foreign_read = client.get(f"{foreign_path}/{request_id}")
                self.assertEqual(foreign_read.status_code, 404)

            with reopened.engine.connect() as connection:
                operation = connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id,
                )).mappings().one()
                audit = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action == "APPLICATION_FORM_REVIEW",
                    m.audit.c.payload["operation_id"].as_string() == operation_id,
                )).scalar_one()
                attempts = connection.execute(select(m.attempts.c.id).where(
                    m.attempts.c.application_id == self.application_id,
                )).all()

            self.assertEqual(operation["kind"], "APPLICATION_FORM_REVIEW")
            self.assertEqual(operation["id"], operation_id)
            self.assertEqual(operation["entity_id"], self.application_id)
            self.assertEqual(operation["params"]["profile_id"], "fixture")
            self.assertEqual(operation["params"]["application_id"], self.application_id)
            self.assertEqual(operation["params"]["request_id"], request_id)
            self.assertEqual(audit["analysis"], expected_analysis)
            self.assertEqual(audit["operation_id"], operation_id)
            self.assertEqual(audit["profile_id"], "fixture")
            self.assertEqual(audit["request_id"], request_id)
            self.assertNotIn(synthetic_value, str(audit))
            self.assertNotIn("Email address", str(audit))
            self.assertNotIn(synthetic_html.decode(), str(audit))
            self.assertEqual(attempts, [])
            self.assertEqual(reopened.application(self.application_id)["state"],
                             owning_application_state)
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
