"""Connected public dispatch for the merged ATS form-review providers."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.form_review_providers import normalize_application_route
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


class FleetT05ProviderDispatchTests(unittest.TestCase):
    ROUTES = (
        ("recruitee", "https://example.recruitee.com/o/software-engineer",
         "ANALYZED", None),
        ("smartrecruiters", "https://jobs.smartrecruiters.com/acme/123456789012-job",
         "REVIEW_REQUIRED", "DOM_INSPECTION_REQUIRED"),
        ("workable", "https://apply.workable.com/acme/j/ABC123/",
         "REVIEW_REQUIRED", "DOM_INSPECTION_REQUIRED"),
        ("teamtailor", "https://acme.teamtailor.com/jobs/123-job",
         "REVIEW_REQUIRED", "DOM_INSPECTION_REQUIRED"),
        ("bamboohr", "https://acme.bamboohr.com/careers/123",
         "REVIEW_REQUIRED", "FORM_SEMANTICS_UNSUPPORTED"),
        ("generic_html", "https://careers.example.test/job/123",
         "REVIEW_REQUIRED", "FORM_REQUIRES_HUMAN_REVIEW"),
    )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-t05-provider-dispatch-")
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'provider-dispatch.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
            self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_merged_routes_dispatch_and_persist_truthful_review_capabilities(self):
        markup = b"<form><input id='email' name='email' type='email'></form>"
        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"

        for provider, route_url, expected_status, expected_reason in self.ROUTES:
            with self.subTest(provider=provider):
                normalized_route = normalize_application_route(provider, route_url)
                self.assertIsNotNone(normalized_route)
                tenant = normalized_route.get("tenant") or "fixture"
                # Generic HTML has no provider requisition contract; store only a
                # harmless synthetic marker in the non-null database column.
                requisition = normalized_route.get("requisition") or "fleet-t05"
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.routes).where(
                        m.routes.c.id == self.store.application(self.application_id)["route_id"],
                    ).values(provider=provider, tenant=tenant,
                             requisition=requisition, url=route_url))
                    connection.execute(update(m.applications).where(
                        m.applications.c.id == self.application_id,
                    ).values(target="REAL"))

                request_id = f"t05-{provider}"
                queued = self.client.post(path, json={"request_id": request_id})
                self.assertEqual(queued.status_code, 202, queued.text)
                operation_id = queued.json()["operation_id"]

                class FakeResponse:
                    headers = {"content-type": "text/html; charset=utf-8"}
                    content = markup

                class FakePublicClient:
                    def __init__(self, website, check=None, total_timeout=None):
                        self.website = website
                        self.check = check

                    def get(self, url):
                        self.check()
                        if url != self.website:
                            raise AssertionError("Dispatch changed the selected route")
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
                }), patch("workers.tasks.PublicCompanyClient", FakePublicClient), \
                    patch("services.applications.owned_ats_execution.sync_playwright",
                          side_effect=AssertionError("review-only route launched browser")) as native_browser, \
                    patch("services.applications.mock_adapter.sync_playwright",
                          side_effect=AssertionError("review-only route launched mock browser")) as mock_browser, \
                    patch("playwright.sync_api.sync_playwright",
                          side_effect=AssertionError("review-only route launched controlled browser")) as controlled_browser, \
                    patch("services.applications.adapters.recruitee.RecruiteeApplicationAdapter.upload_mock_fixture_documents",
                          side_effect=AssertionError("review-only route attempted adapter upload")) as adapter_upload:
                    result = execute_operation(operation_id)

                for effect in (native_browser, mock_browser, controlled_browser, adapter_upload):
                    effect.assert_not_called()

                self.assertEqual(result["status"], "COMPLETED")
                exact = self.client.get(f"{path}/{request_id}")
                latest = self.client.get(path + "/latest")
                self.assertEqual(exact.status_code, 200, exact.text)
                self.assertEqual(latest.status_code, 200, latest.text)
                for response in (exact.json(), latest.json()):
                    self.assertEqual(response["state"], "COMPLETED")
                    self.assertEqual(response["analysis"]["status"], expected_status)
                    self.assertEqual(response["analysis"]["reason"], expected_reason)
                    self.assertNotIn("PRIVATE", str(response))

                with self.store.engine.connect() as connection:
                    operation = connection.execute(
                        m.operations.select().where(m.operations.c.id == operation_id),
                    ).mappings().one()
                self.assertEqual(operation["params"]["provider"], provider)
                self.assertEqual(operation["params"]["route_url"], normalized_route["url"])

    def test_generic_html_structural_review_is_value_free_and_survives_reopen(self):
        route_url = "https://careers.example.test/job/123"
        application = self.store.application(self.application_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(
                provider="generic_html", tenant="careers.example.test",
                requisition="fleet-t05", url=route_url,
            ))
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))

        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        capabilities = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/form-review-capabilities"
        )
        self.assertEqual(capabilities.status_code, 200, capabilities.text)
        self.assertTrue(capabilities.json()["review_supported"])
        self.assertFalse(capabilities.json()["submission_supported"])
        markup = (
            b"<form><label for='custom_q'>Why do you want this synthetic role?</label>"
            b"<input id='custom_q' name='custom_question' type='text' required "
            b"value='PRIVATE_GENERIC_VALUE'></form>"
        )
        request_id = "t05-generic-html-structural-review"
        queued = self.client.post(path, json={"request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        delivered = []

        def transport(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(str(request.url), route_url)
            delivered.append(str(request.url))
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                content=markup,
                request=request,
            )

        class MockTransportPublicClient:
            def __init__(self, website, check=None, total_timeout=None):
                self.website = website
                self.check = check
                self.client = httpx.Client(
                    transport=httpx.MockTransport(transport), follow_redirects=False,
                )

            def get(self, url):
                if self.check is not None:
                    self.check()
                return self.client.get(url)

            def allowed(self, url):
                return url == self.website

            def close(self):
                self.client.close()

        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "documents"),
        }), patch("workers.tasks.PublicCompanyClient", MockTransportPublicClient):
            with patch("playwright.sync_api.sync_playwright",
                       side_effect=AssertionError("generic structural review launched browser")):
                result = execute_operation(operation_id)

        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(delivered, [route_url])
        reopened = Store(self.database_url)
        reopened_client = None
        try:
            reopened.migrate()
            reopened_client = TestClient(create_app(
                reopened, "http://127.0.0.1:1", self.root,
                "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
            ))
            exact = reopened_client.get(f"{path}/{request_id}")
            latest = reopened_client.get(path + "/latest")
            foreign = reopened_client.get(
                f"/profiles/other/applications/{self.application_id}/form-reviews/{request_id}"
            )
        finally:
            if reopened_client is not None:
                reopened_client.close()
            reopened.engine.dispose()

        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(latest.status_code, 200, latest.text)
        self.assertEqual(foreign.status_code, 404, foreign.text)
        expected = {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": "custom_q", "name": "custom_question", "type": "text",
                "required": True, "review_reason": "UNKNOWN_QUESTION",
            }],
        }
        self.assertEqual(exact.json()["analysis"], expected)
        self.assertEqual(latest.json()["analysis"], expected)
        serialized = exact.text + latest.text
        for private in (
            "PRIVATE_GENERIC_VALUE", "Why do you want", "<form", "value=", route_url,
        ):
            self.assertNotIn(private, serialized)

    def test_provider_route_mismatch_is_rejected_before_durable_queueing(self):
        application = self.store.application(self.application_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(
                provider="recruitee",
                tenant="example",
                requisition="software-engineer",
                url="https://jobs.smartrecruiters.com/acme/123456789012-job",
            ))
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))

        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        rejected = self.client.post(path, json={"request_id": "t05-mismatched-route"})
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(rejected.json()["detail"]["code"], "FORM_REVIEW_ROUTE_UNSUPPORTED")
        with self.store.engine.connect() as connection:
            queued = connection.execute(select(m.operations).where(
                m.operations.c.kind == "APPLICATION_FORM_REVIEW",
                m.operations.c.entity_id == self.application_id,
            )).all()
        self.assertEqual(queued, [])

    def test_recruitee_custom_question_stays_review_only_and_value_free(self):
        question_text = "What is your favorite programming language and why?"
        answer_value = "PRIVATE_CUSTOM_ANSWER_7f32"
        markup = (
            "<form><label for='custom-question'>" + question_text + "</label>"
            "<input id='custom-question' name='custom_question' type='text' "
            "value='" + answer_value + "' required></form>"
        ).encode()
        application = self.store.application(self.application_id)
        route_url = "https://example.recruitee.com/o/software-engineer"
        normalized_route = normalize_application_route("recruitee", route_url)
        self.assertIsNotNone(normalized_route)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(provider="recruitee", tenant="example",
                     requisition="software-engineer", url=route_url))
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))

        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        request_id = "t05-recruitee-custom-question"
        queued = self.client.post(path, json={"request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]

        class FakeResponse:
            headers = {"content-type": "text/html; charset=utf-8"}
            content = markup

        class FakePublicClient:
            def __init__(self, website, check=None, total_timeout=None):
                self.website = website
                self.check = check

            def get(self, url):
                self.check()
                if url != route_url:
                    raise AssertionError("Dispatch changed the selected route")
                response = FakeResponse()
                response.url = url
                return response

            def allowed(self, url):
                return url == route_url

            def close(self):
                pass

        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "documents"),
        }), patch("workers.tasks.PublicCompanyClient", FakePublicClient):
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "COMPLETED")
        exact = self.client.get(f"{path}/{request_id}")
        latest = self.client.get(path + "/latest")
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(latest.status_code, 200, latest.text)
        self.assertEqual(exact.json()["analysis"]["status"], "REVIEW_REQUIRED")
        self.assertEqual(exact.json()["analysis"]["reason"],
                         "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(exact.json()["analysis"]["fields"], [{
            "id": "custom-question", "name": "custom_question", "type": "text",
            "required": True, "review_reason": "UNKNOWN_QUESTION",
        }])
        evidence = [queued.json(), result, exact.json(), latest.json()]
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
            audit = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_FORM_REVIEW",
                m.audit.c.payload["operation_id"].as_string() == operation_id,
            )).mappings().one()["payload"]
        evidence.extend((operation["params"], audit))

        self.store.engine.dispose()
        reopened = Store(self.database_url)
        try:
            with reopened.engine.connect() as connection:
                persisted = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action == "APPLICATION_FORM_REVIEW",
                    m.audit.c.payload["operation_id"].as_string() == operation_id,
                )).mappings().one()["payload"]
            self.assertEqual(persisted, audit)
            evidence.append(persisted)
        finally:
            reopened.engine.dispose()

        projected = str(evidence)
        self.assertNotIn(question_text, projected)
        self.assertNotIn(answer_value, projected)

    def test_provider_change_after_queue_fails_closed_before_public_fetch(self):
        application = self.store.application(self.application_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(
                provider="recruitee", tenant="example", requisition="software-engineer",
                url="https://example.recruitee.com/o/software-engineer",
            ))
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))

        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        request_id = "t05-route-interrupted"
        queued = self.client.post(path, json={"request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(
                provider="workable", tenant="acme", requisition="abc123",
                url="https://apply.workable.com/acme/j/abc123",
            ))

        class NoFetchClient:
            def __init__(self, website, check=None, total_timeout=None):
                pass

            def get(self, url):
                raise AssertionError("Stale provider identity must be rejected before fetch")

            def allowed(self, url):
                return True

            def close(self):
                pass

        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "documents"),
        }), patch("workers.tasks.PublicCompanyClient", NoFetchClient):
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "DEAD_LETTERED")
        exact = self.client.get(f"{path}/{request_id}")
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(exact.json()["state"], "DEAD_LETTERED")
        self.assertEqual(exact.json()["error_code"], "FORM_REVIEW_INPUT_STALE")


if __name__ == "__main__":
    unittest.main()
