"""Connected form-review API, durable worker, and safe audit readback."""
from pathlib import Path
import gc
import json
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
from tests.integration.verified_company_fixture import verify_job_company
from workers.tasks import execute_operation


class ApplicationFormReviewFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-form-review-")
        self.root = Path(self.temp.name)
        self.store = self._new_store()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        # Keep discovery bootstrap independent of pooled socket idle timing.
        with fixture_server(close_connections=True) as origin:
            discover(self.store, origin, "fixture")
            job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
            # The review flow expects a generated cover letter, which requires
            # verified company identity.
            verify_job_company(self.store, job)
            self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        application = self.store.application(self.application_id)
        self.route_url = "https://boards.greenhouse.io/example/jobs/12345"
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(provider="greenhouse", tenant="example", requisition="12345", url=self.route_url))
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))

    def _new_store(self):
        self.database_url = f"sqlite:///{(self.root / 'form-review.db').as_posix()}"
        store = Store(self.database_url)
        store.migrate()
        return store

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def _complete_review(self, request_id, field_name="review_field", *, html=None, expected_url=None):
        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        queued = self.client.post(path, json={"request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        if html is None:
            html = (f"<form><input id='{field_name}' name='{field_name}' type='text'></form>").encode()

        class FakeResponse:
            headers = {"content-type": "text/html; charset=utf-8"}
            content = html

        class FakePublicClient:
            def __init__(self, website, check=None, total_timeout=None):
                self.website = website
                self.check = check

            def get(self, url):
                self.check()
                if url != self.website or (expected_url is not None and url != expected_url):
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
        }), patch("workers.tasks.PublicCompanyClient", FakePublicClient):
            result = execute_operation(operation_id)
        self.assertEqual(result["status"], "COMPLETED")
        return path

    def test_icims_required_question_review_is_value_free_and_survives_reopen(self):
        route_url = "https://careers-example.icims.com/jobs/6534/hr-it-project-manager/job"
        application = self.store.application(self.application_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(provider="icims", tenant="example", requisition="6534", url=route_url))

        self.store.save_profile({**PROFILE, "id": "other"})
        request_id = "icims-durable-review"
        path = self._complete_review(
            request_id,
            html=(
                b"<form><label for='email'>Email address</label>"
                b"<input id='email' name='email' type='email' required value='SYNTHETIC_ICIMS_VALUE'>"
                b"</form>"
            ),
            expected_url=route_url,
        )
        expected = {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": "email", "name": "email", "type": "email",
                "required": True, "review_reason": "REQUIRED_FIELD_REVIEW",
            }],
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
                self.assertEqual(response.json()["analysis"], expected)
                self.assertEqual(client.get(f"{path}/latest").json(), response.json())
                self.assertNotIn("SYNTHETIC_ICIMS_VALUE", response.text)
                self.assertNotIn("Email address", response.text)
                foreign_path = f"/profiles/other/applications/{self.application_id}/form-reviews"
                foreign = client.get(f"{foreign_path}/{request_id}")
                self.assertEqual(foreign.status_code, 404)

            with reopened.engine.connect() as connection:
                receipt = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action == "APPLICATION_FORM_REVIEW",
                )).scalar_one()
                attempts = connection.execute(select(m.attempts.c.id).where(
                    m.attempts.c.application_id == self.application_id,
                )).all()
            self.assertEqual(receipt["analysis"], expected)
            self.assertNotIn("SYNTHETIC_ICIMS_VALUE", str(receipt))
            self.assertEqual(attempts, [])
            self.assertEqual(reopened.application(self.application_id)["state"], application["state"])
        finally:
            reopened.engine.dispose()

    def test_latest_hides_old_analysis_after_profile_version_changes_but_request_id_is_historical(self):
        request_id = "freshness-profile-version"
        path = self._complete_review(request_id, "old_profile_field")
        exact_path = f"{path}/{request_id}"
        original = self.client.get(exact_path)
        self.assertEqual(original.status_code, 200, original.text)
        self.assertEqual(original.json()["analysis"]["fields"][0]["name"], "old_profile_field")

        profile = self.store.profile("fixture")
        previous_version = profile["version"]
        profile["name"] = "Updated Fixture Profile"
        current_version = self.store.save_profile(profile, expected_version=previous_version)
        self.assertNotEqual(current_version, previous_version)

        latest = self.client.get(path + "/latest")

        self.assertEqual(latest.status_code, 200, latest.text)
        self.assertEqual(latest.json()["state"], "UNKNOWN")
        self.assertIsNone(latest.json()["request_id"])
        self.assertIsNone(latest.json()["analysis"])
        self.assertIsNone(latest.json()["error_code"])
        self.assertNotIn("old_profile_field", latest.text)
        historical = self.client.get(exact_path)
        self.assertEqual(historical.status_code, 200, historical.text)
        self.assertEqual(historical.json()["state"], "COMPLETED")
        self.assertEqual(historical.json()["analysis"]["fields"][0]["name"], "old_profile_field")

        self._complete_review("freshness-profile-updated", "current_profile_field")
        current = self.client.get(path + "/latest")
        self.assertEqual(current.status_code, 200, current.text)
        self.assertEqual(current.json()["state"], "COMPLETED")
        self.assertEqual(current.json()["analysis"]["fields"][0]["name"], "current_profile_field")

    def test_request_id_reuse_cannot_replace_completed_profile_snapshot(self):
        request_id = "immutable-profile-review"
        path = self._complete_review(request_id, "original_review_field")
        original = self.client.get(path + "/" + request_id).json()
        with self.store.engine.connect() as connection:
            before = [dict(row) for row in connection.execute(select(m.operations)).mappings()]
        profile = self.store.profile("fixture")
        profile["name"] = "Changed Synthetic Applicant"
        self.store.save_profile(profile)

        retry = self.client.post(path, json={"request_id": request_id})

        self.assertEqual(retry.status_code, 409, retry.text)
        self.assertEqual(retry.json()["detail"]["code"], "FORM_REVIEW_IDEMPOTENCY_CONFLICT")
        self.assertEqual(self.client.get(path + "/" + request_id).json(), original)
        with self.store.engine.connect() as connection:
            self.assertEqual([dict(row) for row in connection.execute(select(m.operations)).mappings()], before)
        self.client.close()
        self.client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root,
                                           operation_mode="FIXTURE"))
        self.assertEqual(self.client.get(path + "/" + request_id).json(), original)
        self._complete_review("new-profile-review", "new_review_field")
        self.assertEqual(self.client.get(path + "/latest").json()["analysis"]["fields"][0]["name"],
                         "new_review_field")
        self.assertEqual(self.client.get(path + "/" + request_id).json(), original)

        # Reopened TestClients can retain closed sqlite cursor cycles on Windows.
        # Dispose this test's pool and collect them before removing its temp DB.
        self.store.engine.dispose()
        gc.collect()

    def test_latest_hides_old_analysis_after_route_id_changes(self):
        path = self._complete_review("freshness-route-id", "old_route_field")
        application = self.store.application(self.application_id)
        with self.store.engine.connect() as connection:
            old_route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"],
            )).mappings().one())
        new_route_id = "form-review-replacement-route"
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == old_route["id"],
            ).values(tenant="retired", requisition="retired-12345"))
            connection.execute(m.routes.insert().values(
                id=new_route_id,
                job_id=old_route["job_id"],
                company_id=old_route["company_id"],
                provider=old_route["provider"],
                tenant=old_route["tenant"],
                requisition=old_route["requisition"],
                url=old_route["url"],
            ))
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(route_id=new_route_id))

        latest = self.client.get(path + "/latest")

        self.assertEqual(latest.status_code, 200, latest.text)
        self.assertEqual(latest.json()["state"], "UNKNOWN")
        self.assertIsNone(latest.json()["analysis"])
        self.assertNotIn("old_route_field", latest.text)

    def test_latest_hides_old_analysis_after_provider_and_canonical_url_change(self):
        path = self._complete_review("freshness-provider-url", "old_provider_field")
        route_id = self.store.application(self.application_id)["route_id"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == route_id,
            ).values(
                provider="lever",
                tenant="example",
                requisition="123e4567-e89b-12d3-a456-426614174000",
                url="https://jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000",
            ))

        latest = self.client.get(path + "/latest")

        self.assertEqual(latest.status_code, 200, latest.text)
        self.assertEqual(latest.json()["state"], "UNKNOWN")
        self.assertIsNone(latest.json()["analysis"])
        self.assertNotIn("old_provider_field", latest.text)

    def test_latest_hides_old_analysis_after_canonical_url_changes_with_same_provider(self):
        path = self._complete_review("freshness-canonical-url", "old_canonical_field")
        route_id = self.store.application(self.application_id)["route_id"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == route_id,
            ).values(
                requisition="54321",
                url="https://boards.greenhouse.io/example/jobs/54321",
            ))

        latest = self.client.get(path + "/latest")

        self.assertEqual(latest.status_code, 200, latest.text)
        self.assertEqual(latest.json()["state"], "UNKNOWN")
        self.assertIsNone(latest.json()["analysis"])
        self.assertNotIn("old_canonical_field", latest.text)

    def test_alias_only_route_change_keeps_normalized_latest_analysis_current(self):
        path = self._complete_review("freshness-route-alias", "current_alias_field")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.store.application(self.application_id)["route_id"],
            ).values(url="https://job-boards.greenhouse.io/example/jobs/12345?source=fixture"))

        latest = self.client.get(path + "/latest")

        self.assertEqual(latest.status_code, 200, latest.text)
        self.assertEqual(latest.json()["state"], "COMPLETED")
        self.assertEqual(latest.json()["analysis"]["fields"][0]["name"], "current_alias_field")

    def test_explicit_request_runs_read_only_review_and_persists_only_safe_result(self):
        request_id = "review-request-001"
        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        queued = self.client.post(path, json={"request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]

        class FakeResponse:
            url = self.route_url
            headers = {"content-type": "text/html; charset=utf-8"}
            content = b"<form><label for='email'>Email</label><input id='email' name='email' type='email' required value='PRIVATE_VALUE'><input id='ssn' name='ssn' type='text'></form>"

        class FakePublicClient:
            def __init__(self, website, check=None, total_timeout=None):
                self.website = website
                self.check = check
                self.total_timeout = total_timeout
            def get(self, url):
                self.check()
                if url != self.website:
                    raise AssertionError("Worker requested a different URL")
                return FakeResponse()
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
        }), patch("workers.tasks.PublicCompanyClient", FakePublicClient):
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "COMPLETED")
        read = self.client.get(path + "/" + request_id)
        self.assertEqual(read.status_code, 200, read.text)
        payload = read.json()
        self.assertEqual(payload["state"], "COMPLETED")
        self.assertEqual(payload["analysis"]["status"], "REVIEW_REQUIRED")
        self.assertTrue(any(field["review_reason"] == "SENSITIVE_FIELD" for field in payload["analysis"]["fields"]))
        self.assertNotIn("PRIVATE_VALUE", read.text)
        self.assertNotIn("value", read.text.casefold())
        self.assertEqual(self.client.get(
            f"/profiles/other-profile/applications/{self.application_id}/form-reviews/{request_id}"
        ).status_code, 404)

    def test_durable_review_classifies_static_context_sources_without_echo(self):
        request_id = "static-context-review-001"
        html = (
            b"<form><section><h2>Social Security number</h2>"
            b"<fieldset><legend>Work authorization</legend>"
            b"<p>Candidate password</p>"
            b"<input id='contact_field' name='contact_field' type='text' "
            b"value='PRIVATE_STATIC_VALUE'></fieldset></section></form>"
        )
        path = self._complete_review(request_id, html=html)

        response = self.client.get(f"{path}/{request_id}")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["state"], "COMPLETED")
        self.assertEqual(payload["analysis"], {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": "contact_field", "name": "contact_field", "type": "text",
                "required": False, "review_reason": "CREDENTIAL_FIELD",
            }],
        })
        serialized = json.dumps(payload)
        for private_text in (
            "Social Security number", "Work authorization", "Candidate password",
            "PRIVATE_STATIC_VALUE",
        ):
            self.assertNotIn(private_text, serialized)
        with self.store.engine.connect() as connection:
            attempts = connection.execute(select(m.attempts.c.id).where(
                m.attempts.c.application_id == self.application_id,
            )).all()
        self.assertEqual(attempts, [])

    def test_ashby_request_rejects_mismatched_route_identity(self):
        route_url = "https://jobs.ashbyhq.com/fixture/engineering-123"
        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        for field, value in (("tenant", "other-tenant"),
                             ("requisition", "other-requisition")):
            with self.subTest(field=field):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.routes).where(
                        m.routes.c.id == self.store.application(self.application_id)["route_id"],
                    ).values(
                        provider="ashby", tenant="fixture", requisition="engineering-123",
                        url=route_url,
                    ))
                    connection.execute(update(m.routes).where(
                        m.routes.c.id == self.store.application(self.application_id)["route_id"],
                    ).values({field: value}))

                response = self.client.post(path, json={"request_id": f"mismatch-{field}"})

                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()["detail"]["code"],
                                 "FORM_REVIEW_ROUTE_UNSUPPORTED")
                with self.store.engine.connect() as connection:
                    queued = connection.execute(select(m.operations.c.id).where(
                        m.operations.c.kind == "APPLICATION_FORM_REVIEW",
                        m.operations.c.entity_id == self.application_id,
                    )).all()
                    audits = connection.execute(select(m.audit.c.payload).where(
                        m.audit.c.entity_id == self.application_id,
                        m.audit.c.action == "APPLICATION_FORM_REVIEW",
                    )).all()
                self.assertEqual(queued, [])
                self.assertEqual(audits, [])

    def test_ashby_worker_rejects_route_identity_changed_after_queue(self):
        route_url = "https://jobs.ashbyhq.com/fixture/engineering-123"
        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        for field, value in (("tenant", "other-tenant"),
                             ("requisition", "other-requisition")):
            with self.subTest(field=field):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.routes).where(
                        m.routes.c.id == self.store.application(self.application_id)["route_id"],
                    ).values(
                        provider="ashby", tenant="fixture", requisition="engineering-123",
                        url=route_url,
                    ))
                request_id = f"worker-mismatch-{field}"
                queued = self.client.post(path, json={"request_id": request_id})
                self.assertEqual(queued.status_code, 202, queued.text)
                operation_id = queued.json()["operation_id"]
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.routes).where(
                        m.routes.c.id == self.store.application(self.application_id)["route_id"],
                    ).values({field: value}))

                fetched = []

                class FakePublicClient:
                    def __init__(self, website, check=None, total_timeout=None):
                        self.website = website

                    def get(self, url):
                        fetched.append(url)
                        raise AssertionError("Mismatched route must not be fetched")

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

                self.assertEqual(result["status"], "DEAD_LETTERED")
                self.assertEqual(fetched, [])
                with self.store.engine.connect() as connection:
                    operation = connection.execute(select(m.operations).where(
                        m.operations.c.id == operation_id,
                    )).mappings().one()
                    audits = connection.execute(select(m.audit.c.payload).where(
                        m.audit.c.entity_id == self.application_id,
                        m.audit.c.action == "APPLICATION_FORM_REVIEW",
                    )).all()
                self.assertEqual(operation["state"], "DEAD_LETTERED")
                self.assertEqual(audits, [])

    def test_ashby_public_route_queues_worker_and_reads_value_free_review(self):
        route_url = "https://jobs.ashbyhq.com/fixture/engineering-123"
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.store.application(self.application_id)["route_id"],
            ).values(
                provider="ashby", tenant="fixture", requisition="engineering-123",
                url=route_url,
            ))

        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        request_id = "ashby-durable-review"
        queued = self.client.post(path, json={"request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        html = (
            "<form>"
            "<label for='email'>Email address</label>"
            "<input id='email' name='email' type='email' required "
            "value='PRIVATE_ASHBY_EMAIL'>"
            "<label for='custom'>Describe your work authorization details</label>"
            "<input id='custom' name='custom' type='text' "
            "value='PRIVATE_ASHBY_ANSWER'>"
            "</form>"
        ).encode()
        fetched = []

        class FakeResponse:
            headers = {"content-type": "text/html; charset=utf-8"}
            content = html
            url = route_url

        class FakePublicClient:
            def __init__(self, website, check=None, total_timeout=None):
                self.website = website
                self.check = check

            def get(self, url):
                self.check()
                fetched.append(url)
                if url != route_url:
                    raise AssertionError("Worker requested a different URL")
                return FakeResponse()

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
        self.assertEqual(fetched, [route_url])
        exact = self.client.get(path + "/" + request_id)
        latest = self.client.get(path + "/latest")
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(latest.status_code, 200, latest.text)
        expected_analysis = {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [
                {"id": "email", "name": "email", "type": "email", "required": True,
                 "review_reason": None},
                {"id": "custom", "name": "custom", "type": "text", "required": False,
                 "review_reason": "SENSITIVE_FIELD"},
            ],
        }
        self.assertEqual(exact.json()["state"], "COMPLETED")
        self.assertEqual(exact.json()["request_id"], request_id)
        self.assertEqual(exact.json()["analysis"], expected_analysis)
        self.assertEqual(latest.json()["state"], "COMPLETED")
        self.assertEqual(latest.json()["request_id"], request_id)
        self.assertEqual(latest.json()["analysis"], expected_analysis)

        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
            audits = list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_FORM_REVIEW",
            )).mappings())
        self.assertEqual(operation["state"], "COMPLETED")
        self.assertEqual(operation["params"]["provider"], "ashby")
        self.assertEqual(operation["params"]["route_url"], route_url)
        audit = next(row["payload"] for row in audits
                     if row["payload"].get("operation_id") == operation_id)
        self.assertEqual(audit["analysis"], expected_analysis)
        for private_value in ("PRIVATE_ASHBY_EMAIL", "PRIVATE_ASHBY_ANSWER"):
            self.assertNotIn(private_value, exact.text)
            self.assertNotIn(private_value, latest.text)
            self.assertNotIn(private_value, str(operation["params"]))
            self.assertNotIn(private_value, str(audit))

    def test_workday_public_route_queues_worker_and_reads_value_free_review(self):
        route_url = (
            "https://fixture.wd5.myworkdayjobs.com/en-US/Careers/job/"
            "Software_Engineer_R123"
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.store.application(self.application_id)["route_id"],
            ).values(
                provider="workday", tenant="fixture", requisition="R123", url=route_url,
            ))

        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        request_id = "workday-public-review"
        queued = self.client.post(path, json={"request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        html = (
            "<form>"
            "<label for='email'>Email</label>"
            "<input id='email' name='email' type='email' required "
            "value='PRIVATE_WORKDAY_EMAIL'>"
            "<label for='ssn'>Social Security Number</label>"
            "<input id='ssn' name='ssn' type='text' "
            "data-workday-conditional='false' data-workday-repeatable='false' "
            "value='PRIVATE_WORKDAY_SSN'>"
            "</form>"
        ).encode()
        fetched = []

        class FakeResponse:
            headers = {"content-type": "text/html; charset=utf-8"}
            content = html
            url = route_url

        class FakePublicClient:
            def __init__(self, website, check=None, total_timeout=None):
                self.website = website
                self.check = check

            def get(self, url):
                self.check()
                fetched.append(url)
                if url != route_url:
                    raise AssertionError("Worker requested a different URL")
                return FakeResponse()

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
        self.assertEqual(fetched, [route_url])
        exact = self.client.get(path + "/" + request_id)
        latest = self.client.get(path + "/latest")
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(latest.status_code, 200, latest.text)
        expected_analysis = {
            "status": "REVIEW_REQUIRED",
            "reason": "WORKDAY_DYNAMIC_SEMANTICS_UNOBSERVED",
            "fields": [
                {"id": "email", "name": "email", "type": "email", "required": True,
                 "review_reason": "UNKNOWN_QUESTION"},
                {"id": "ssn", "name": "ssn", "type": "text", "required": False,
                 "review_reason": "SENSITIVE_FIELD"},
            ],
        }
        self.assertEqual(exact.json()["state"], "COMPLETED")
        actual_analysis = exact.json()["analysis"]
        self.assertEqual(set(actual_analysis), {"status", "reason", "fields", "dynamic_review"})
        self.assertEqual({key: actual_analysis[key] for key in ("status", "reason", "fields")},
                         expected_analysis)
        from services.applications.workday_dynamic_review import validate_workday_dynamic_review
        envelope = validate_workday_dynamic_review(actual_analysis["dynamic_review"])
        self.assertIsNotNone(envelope)
        self.assertEqual(envelope, actual_analysis["dynamic_review"])
        expected_analysis["dynamic_review"] = envelope
        self.assertEqual(exact.json()["analysis"], expected_analysis)
        self.assertEqual(latest.json()["analysis"], expected_analysis)

        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
            audits = list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_FORM_REVIEW",
            )).mappings())
        audit = next(row["payload"] for row in audits
                     if row["payload"].get("operation_id") == operation_id)
        self.assertEqual(audit["analysis"], expected_analysis)
        for private_value in ("PRIVATE_WORKDAY_EMAIL", "PRIVATE_WORKDAY_SSN"):
            self.assertNotIn(private_value, exact.text)
            self.assertNotIn(private_value, latest.text)
            self.assertNotIn(private_value, str(operation["params"]))
            self.assertNotIn(private_value, str(audit))

    def test_workday_identifier_spelling_in_name_reads_back_as_field_review(self):
        route_url = (
            "https://fixture.wd5.myworkdayjobs.com/en-US/Careers/job/"
            "Software_Engineer_R131"
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.store.application(self.application_id)["route_id"],
            ).values(
                provider="workday", tenant="fixture", requisition="R131", url=route_url,
            ))

        request_id = "workday-identifier-spelling"
        html = (
            "<form>"
            "<label for='q1'>Question</label>"
            "<input id='q1' name='workAuthorization' type='text' "
            "value='PRIVATE_WORKDAY_AUTH' "
            "data-workday-conditional='false' data-workday-repeatable='false'>"
            "<label for='q2'>Question</label>"
            "<input id='q2' name='passwordConfirmation' type='text' "
            "value='PRIVATE_WORKDAY_CONFIRMATION' "
            "data-workday-conditional='false' data-workday-repeatable='false'>"
            "<label for='q3'>Question</label>"
            "<input id='q3' name='homepage' type='text' "
            "data-workday-conditional='false' data-workday-repeatable='false'>"
            "</form>"
        ).encode()
        path = self._complete_review(request_id, html=html, expected_url=route_url)

        exact = self.client.get(f"{path}/{request_id}")
        latest = self.client.get(path + "/latest")
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(latest.status_code, 200, latest.text)
        payload = exact.json()
        self.assertEqual(set(payload["analysis"]),
                         {"status", "reason", "fields", "dynamic_review"})
        self.assertEqual(payload["state"], "COMPLETED")
        self.assertEqual(payload["analysis"]["status"], "REVIEW_REQUIRED")
        self.assertEqual(payload["analysis"]["reason"], "MANUAL_REVIEW_REQUIRED")
        self.assertEqual(payload["analysis"]["fields"], [
            {"id": "q1", "name": "workAuthorization", "type": "text",
             "required": False, "review_reason": "SENSITIVE_FIELD"},
            {"id": "q2", "name": "passwordConfirmation", "type": "text",
             "required": False, "review_reason": "CREDENTIAL_FIELD"},
            {"id": "q3", "name": "homepage", "type": "text",
             "required": False, "review_reason": None},
        ])
        self.assertEqual(latest.json(), payload)
        from services.applications.workday_dynamic_review import (
            validate_workday_dynamic_review,
        )
        self.assertIsNotNone(
            validate_workday_dynamic_review(payload["analysis"]["dynamic_review"]),
        )

        rehearsal = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/rehearsal")
        self.assertEqual(rehearsal.status_code, 200, rehearsal.text)
        preview = rehearsal.json()
        self.assertFalse(preview["ready"])
        self.assertFalse(preview["submission_enabled"])
        self.assertIn("MANUAL_REVIEW_REQUIRED", preview["blockers"])
        self.assertIn("FORM_FIELD_REVIEW_REQUIRED", preview["blockers"])

        dynamic = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/dynamic-fields")
        self.assertEqual(dynamic.status_code, 200, dynamic.text)
        self.assertEqual(dynamic.json()["status"], "REVIEW_REQUIRED")
        self.assertEqual([field["id"] for field in dynamic.json()["fields"]],
                         ["q1", "q2", "q3"])

        for private_value in ("PRIVATE_WORKDAY_AUTH", "PRIVATE_WORKDAY_CONFIRMATION"):
            for response in (exact, latest, rehearsal, dynamic):
                self.assertNotIn(private_value, response.text)
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_greenhouse_identifier_spelling_through_worker_reads_review_flags(self):
        request_id = "greenhouse-identifier-spelling"
        html = (
            "<form>"
            "<input id='workAuthorization' name='workAuthorization' type='text' "
            "value='PRIVATE_GREENHOUSE_AUTH'>"
            "<input id='passwordConfirmation' name='passwordConfirmation' type='text' "
            "value='PRIVATE_GREENHOUSE_PASSWORD'>"
            "<input id='contact_email' name='contact_email' type='email'>"
            "</form>"
        ).encode()
        path = self._complete_review(request_id, html=html)

        exact = self.client.get(f"{path}/{request_id}")
        latest = self.client.get(path + "/latest")
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(latest.status_code, 200, latest.text)
        payload = exact.json()
        self.assertEqual(payload["state"], "COMPLETED")
        self.assertEqual(payload["analysis"], {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [
                {"id": "workAuthorization", "name": "workAuthorization", "type": "text",
                 "required": False, "review_reason": "SENSITIVE_FIELD"},
                {"id": "passwordConfirmation", "name": "passwordConfirmation",
                 "type": "text", "required": False, "review_reason": "CREDENTIAL_FIELD"},
                {"id": "contact_email", "name": "contact_email", "type": "email",
                 "required": False, "review_reason": None},
            ],
        })
        self.assertEqual(latest.json()["analysis"], payload["analysis"])
        for private_value in ("PRIVATE_GREENHOUSE_AUTH", "PRIVATE_GREENHOUSE_PASSWORD"):
            self.assertNotIn(private_value, exact.text)
            self.assertNotIn(private_value, latest.text)
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_workday_unlabeled_required_field_reads_back_as_review_state(self):
        route_url = (
            "https://fixture.wd5.myworkdayjobs.com/en-US/Careers/job/"
            "Software_Engineer_R129"
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.store.application(self.application_id)["route_id"],
            ).values(
                provider="workday", tenant="fixture", requisition="R129", url=route_url,
            ))

        request_id = "workday-unlabeled-required"
        html = (
            "<form>"
            "<input id='custom-question-1' name='custom_question' type='text' "
            "required aria-label='' value='PRIVATE_WORKDAY_UNLABELED_VALUE' "
            "data-workday-conditional='false' data-workday-repeatable='false'>"
            "</form>"
        ).encode()
        path = self._complete_review(request_id, html=html, expected_url=route_url)

        exact = self.client.get(f"{path}/{request_id}")
        latest = self.client.get(path + "/latest")
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(latest.status_code, 200, latest.text)
        payload = exact.json()
        self.assertEqual(payload["state"], "COMPLETED")
        self.assertEqual(payload["analysis"]["status"], "REVIEW_REQUIRED")
        self.assertEqual(payload["analysis"]["reason"], "MANUAL_REVIEW_REQUIRED")
        self.assertEqual(payload["analysis"]["fields"], [{
            "id": "custom-question-1", "name": "custom_question",
            "type": "text", "required": True,
            "review_reason": "UNLABELED_REQUIRED_FIELD",
        }])
        self.assertEqual(latest.json(), payload)
        self.assertNotIn("PRIVATE_WORKDAY_UNLABELED_VALUE", exact.text)
        self.assertNotIn("PRIVATE_WORKDAY_UNLABELED_VALUE", latest.text)

        reopened = Store(self.database_url)
        try:
            with TestClient(create_app(
                reopened, "http://127.0.0.1:1", self.root,
                "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
            )) as client:
                historical = client.get(f"{path}/{request_id}")
                current = client.get(path + "/latest")
                self.assertEqual(historical.status_code, 200, historical.text)
                self.assertEqual(current.status_code, 200, current.text)
                self.assertEqual(historical.json(), payload)
                self.assertEqual(current.json(), payload)
                self.assertNotIn("PRIVATE_WORKDAY_UNLABELED_VALUE", historical.text)

                rehearsal = client.get(
                    f"/profiles/fixture/applications/{self.application_id}/rehearsal")
                self.assertEqual(rehearsal.status_code, 200, rehearsal.text)
                preview = rehearsal.json()
                self.assertFalse(preview["ready"])
                self.assertFalse(preview["submission_enabled"])
                self.assertEqual(preview["fields"], [{
                    "key": "custom_question", "label": "custom_question",
                    "type": "text", "required": True, "value": None,
                    "source": "UNRESOLVED",
                    "reason_code": "FORM_FIELD_REVIEW_REQUIRED",
                }])
                for blocker in ("MANUAL_REVIEW_REQUIRED",
                                "FORM_FIELD_REVIEW_REQUIRED",
                                "REQUIRED_FIELD_UNRESOLVED"):
                    self.assertIn(blocker, preview["blockers"])

                dynamic = client.get(
                    f"/profiles/fixture/applications/{self.application_id}/dynamic-fields")
                self.assertEqual(dynamic.status_code, 200, dynamic.text)
                self.assertEqual(dynamic.json()["status"], "REVIEW_REQUIRED")
                self.assertEqual(
                    [field["id"] for field in dynamic.json()["fields"]],
                    ["custom-question-1"],
                )
        finally:
            reopened.engine.dispose()

    def test_workday_dynamic_review_change_invalidates_rehearsal_acknowledgement(self):
        route_url = (
            "https://fixture.wd5.myworkdayjobs.com/en-US/Careers/job/"
            "Software_Engineer_R130"
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.store.application(self.application_id)["route_id"],
            ).values(
                provider="workday", tenant="fixture", requisition="R130", url=route_url,
            ))

        def page(label):
            return (
                f"<form><label for='email'>{label}</label>"
                "<input id='email' name='email' type='email' "
                "data-workday-conditional='false' "
                "data-workday-repeatable='false'></form>"
            ).encode()

        path = self._complete_review(
            "workday-dynamic-review-a", html=page("Email address A"),
            expected_url=route_url,
        )
        first_analysis = self.client.get(path + "/latest").json()["analysis"]
        self.assertEqual(first_analysis["status"], "REVIEW_REQUIRED")
        self.assertIn("dynamic_review", first_analysis)

        rehearsal_path = f"/profiles/fixture/applications/{self.application_id}/rehearsal"
        first = self.client.get(rehearsal_path)
        self.assertEqual(first.status_code, 200, first.text)
        first_preview = first.json()
        self.assertFalse(first_preview["ready"])
        self.assertIn("MANUAL_REVIEW_REQUIRED", first_preview["blockers"])
        acknowledged = self.client.post(
            rehearsal_path + "/reviews",
            json={"request_id": "rehearsal-dynamic-a",
                  "fingerprint": first_preview["fingerprint"],
                  "acknowledged": True},
        )
        self.assertEqual(acknowledged.status_code, 200, acknowledged.text)
        self.assertEqual(
            self.client.get(rehearsal_path).json()["latest_review"]["fingerprint"],
            first_preview["fingerprint"],
        )

        self._complete_review(
            "workday-dynamic-review-b", html=page("Email address B"),
            expected_url=route_url,
        )
        second_analysis = self.client.get(path + "/latest").json()["analysis"]
        self.assertEqual(
            {key: second_analysis[key] for key in ("status", "reason", "fields")},
            {key: first_analysis[key] for key in ("status", "reason", "fields")},
        )
        self.assertNotEqual(
            second_analysis["dynamic_review"]["fingerprint"],
            first_analysis["dynamic_review"]["fingerprint"],
        )
        second = self.client.get(rehearsal_path)
        self.assertEqual(second.status_code, 200, second.text)
        second_preview = second.json()
        self.assertNotEqual(
            second_preview["fingerprint"], first_preview["fingerprint"],
        )
        self.assertEqual(second_preview["fields"], first_preview["fields"])
        self.assertIsNone(second_preview["latest_review"])
        stale = self.client.post(
            rehearsal_path + "/reviews",
            json={"request_id": "rehearsal-dynamic-stale",
                  "fingerprint": first_preview["fingerprint"],
                  "acknowledged": True},
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(
            stale.json()["detail"]["code"], "APPLICATION_REHEARSAL_STALE",
        )
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_unsupported_or_malformed_requests_never_queue_a_fetch(self):
        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        malformed = self.client.post(path, json={"request_id": "bad id", "submit": True})
        self.assertEqual(malformed.status_code, 422)
        wrong_profile = self.client.post(
            f"/profiles/missing/applications/{self.application_id}/form-reviews",
            json={"request_id": "review-request-002"},
        )
        self.assertEqual(wrong_profile.status_code, 404)

    def test_connected_review_persists_source_precedence_with_zero_ocr_calls(self):
        from services.applications.form_source_precedence import SOURCE_DATA_AVAILABLE

        request_id = "source-precedence-structured"
        forbidden = AssertionError("OCR must not run when structured fields exist")
        with (
            patch("services.career_profile.ocr.ocr_pdf_pages", side_effect=forbidden),
            patch("subprocess.Popen", side_effect=forbidden),
            patch("subprocess.run", side_effect=forbidden),
        ):
            path = self._complete_review(request_id, "email")

        exact = self.client.get(f"{path}/{request_id}")
        latest = self.client.get(path + "/latest")
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(latest.status_code, 200, latest.text)
        self.assertEqual(exact.json()["source_precedence"], SOURCE_DATA_AVAILABLE)
        self.assertEqual(latest.json()["source_precedence"], SOURCE_DATA_AVAILABLE)
        self.assertIsNone(exact.json()["ocr"])
        self.assertIsNone(latest.json()["ocr"])
        self.assertEqual(latest.json()["analysis"]["status"], "ANALYZED")
        self.assertEqual(latest.json()["analysis"]["fields"][0]["name"], "email")
        with self.store.engine.connect() as connection:
            audit = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_FORM_REVIEW",
            )).mappings().one()["payload"]
            attempts = connection.execute(select(m.attempts.c.id).where(
                m.attempts.c.application_id == self.application_id,
            )).all()
        self.assertEqual(audit["source_precedence"], SOURCE_DATA_AVAILABLE)
        self.assertEqual(audit["analysis"], latest.json()["analysis"])
        self.assertEqual(attempts, [])

    def test_connected_review_ocr_eligible_empty_form_remains_manual_review_only(self):
        from services.applications.form_source_precedence import OCR_FALLBACK_ELIGIBLE

        request_id = "source-precedence-ocr-eligible"
        forbidden = AssertionError("OCR execution is not configured and must not run")
        html = b"<form><canvas>PRIVATE_CUSTOM_TEXT</canvas></form>"
        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        with (
            patch("workers.application_form_review.analyze_application_form",
                  return_value=empty_analysis),
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
            patch("services.career_profile.ocr.ocr_pdf_pages", side_effect=forbidden),
            patch("subprocess.Popen", side_effect=forbidden),
            patch("subprocess.run", side_effect=forbidden),
        ):
            path = self._complete_review(request_id, html=html)

        exact = self.client.get(f"{path}/{request_id}")
        latest = self.client.get(path + "/latest")
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(exact.json()["state"], "COMPLETED")
        self.assertEqual(exact.json()["source_precedence"], OCR_FALLBACK_ELIGIBLE)
        self.assertEqual(exact.json()["analysis"], {
            "status": "REVIEW_REQUIRED",
            "reason": "OCR_FALLBACK_NOT_INVOKED",
            "fields": [],
        })
        self.assertEqual(latest.json(), exact.json())
        self.assertNotIn("PRIVATE_CUSTOM_TEXT", exact.text)
        with self.store.engine.connect() as connection:
            audit = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_FORM_REVIEW",
            )).mappings().one()["payload"]
            attempts = connection.execute(select(m.attempts.c.id).where(
                m.attempts.c.application_id == self.application_id,
            )).all()
        self.assertEqual(audit["source_precedence"], OCR_FALLBACK_ELIGIBLE)
        self.assertNotIn("PRIVATE_CUSTOM_TEXT", str(audit))
        self.assertEqual(attempts, [])

    def test_connected_review_challenge_protected_never_becomes_ocr_eligible(self):
        from services.applications.form_source_precedence import MANUAL_REVIEW_REQUIRED

        request_id = "source-precedence-challenge"
        html = (
            b"<form><div class='cf-turnstile'>PRIVATE_CHALLENGE</div>"
            b"<input id='email' name='email' type='email'></form>"
        )
        with (
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            path = self._complete_review(request_id, html=html)

        exact = self.client.get(f"{path}/{request_id}")
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(exact.json()["analysis"]["reason"], "CHALLENGE_PROTECTED")
        self.assertEqual(exact.json()["source_precedence"], MANUAL_REVIEW_REQUIRED)
        self.assertNotIn("PRIVATE_CHALLENGE", exact.text)
        with self.store.engine.connect() as connection:
            attempts = connection.execute(select(m.attempts.c.id).where(
                m.attempts.c.application_id == self.application_id,
            )).all()
        self.assertEqual(attempts, [])

    def test_source_precedence_is_null_when_idle_or_stale_and_manual_for_legacy_receipt(self):
        from services.applications.form_source_precedence import MANUAL_REVIEW_REQUIRED

        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        idle = self.client.get(path + "/latest")
        self.assertEqual(idle.status_code, 200, idle.text)
        self.assertIsNone(idle.json()["source_precedence"])
        self.assertIsNone(idle.json()["ocr"])

        request_id = "source-precedence-legacy"
        self._complete_review(request_id, "legacy_field")
        with self.store.engine.begin() as connection:
            event = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_FORM_REVIEW",
            )).mappings().one()
            payload = dict(event["payload"])
            payload.pop("source_precedence", None)
            connection.execute(update(m.audit).where(
                m.audit.c.id == event["id"],
            ).values(payload=payload))

        historical = self.client.get(f"{path}/{request_id}")
        self.assertEqual(historical.status_code, 200, historical.text)
        self.assertEqual(historical.json()["source_precedence"], MANUAL_REVIEW_REQUIRED)
        self.assertIsNone(historical.json()["ocr"])
        self.assertEqual(historical.json()["analysis"]["fields"][0]["name"], "legacy_field")

        route_id = self.store.application(self.application_id)["route_id"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == route_id,
            ).values(requisition="54321",
                     url="https://boards.greenhouse.io/example/jobs/54321"))
        stale = self.client.get(path + "/latest")
        self.assertEqual(stale.status_code, 200, stale.text)
        self.assertEqual(stale.json()["state"], "UNKNOWN")
        self.assertIsNone(stale.json()["source_precedence"])
        self.assertIsNone(stale.json()["ocr"])

    def test_connected_review_persists_safe_ocr_fallback_record_and_readback(self):
        from fixtures.form_scans import custom_rendered_form
        from services.applications import form_ocr
        from services.applications.form_source_precedence import OCR_FALLBACK_ELIGIBLE
        from workers.application_form_review import handle_form_review as original_handle

        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        request_id = "ocr-fallback-connected"
        queued = self.client.post(path, json={"request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        html = b"<form><canvas>PRIVATE_CUSTOM_TEXT</canvas></form>"
        header = "\t".join(form_ocr._TSV_HEADER)
        tsv = (
            header + "\n"
            "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t96\tEmail\n"
            "5\t1\t1\t1\t1\t2\t0\t0\t1\t1\t95\taddress\n"
        )
        image = custom_rendered_form()
        tool_calls = []

        def tool(executable, args, timeout, check=None):
            tool_calls.append(args)
            Path(args[1] + ".tsv").write_text(tsv, encoding="utf-8")

        def handle_with_image(store, operation, **kwargs):
            return original_handle(store, operation, ocr_image=image, **kwargs)

        class FakeResponse:
            headers = {"content-type": "text/html; charset=utf-8"}
            content = html

        class FakePublicClient:
            def __init__(self, website, check=None, total_timeout=None):
                self.website = website
                self.check = check

            def get(self, url):
                self.check()
                if url != self.website:
                    raise AssertionError("Worker requested a different URL")
                response = FakeResponse()
                response.url = url
                return response

            def allowed(self, url):
                return url == self.website

            def close(self):
                pass

        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "documents"),
        }), (
            patch("workers.tasks.PublicCompanyClient", FakePublicClient)
        ), (
            patch("workers.tasks.handle_form_review", side_effect=handle_with_image)
        ), (
            patch("workers.application_form_review.analyze_application_form",
                  return_value=empty_analysis)
        ), (
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT")
        ), (
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT")
        ), (
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True)
        ), (
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True)
        ), (
            patch("services.applications.form_ocr.shutil.which",
                  side_effect=lambda name: "/fake/" + name)
        ), (
            patch("services.applications.form_ocr._run_tool", side_effect=tool)
        ):
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(len(tool_calls), 1)
        exact = self.client.get(f"{path}/{request_id}")
        latest = self.client.get(path + "/latest")
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(latest.status_code, 200, latest.text)
        payload = exact.json()
        self.assertEqual(payload["state"], "COMPLETED")
        self.assertEqual(payload["source_precedence"], OCR_FALLBACK_ELIGIBLE)
        self.assertEqual(payload["analysis"], {
            "status": "REVIEW_REQUIRED",
            "reason": "OCR_FALLBACK_REVIEW_REQUIRED",
            "fields": [],
        })
        self.assertEqual(payload["ocr"]["reason"], "OCR_TEXT_REVIEW_REQUIRED")
        self.assertTrue(payload["ocr"]["invoked"])
        self.assertEqual(
            payload["ocr"]["lines"],
            [{"text": "Email address", "confidence": 95}],
        )
        self.assertEqual(latest.json(), payload)
        for text in (exact.text, latest.text):
            self.assertNotIn("PRIVATE_CUSTOM_TEXT", text)
            self.assertNotIn("mjobs-form-ocr-", text)
        with self.store.engine.connect() as connection:
            receipt = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_FORM_REVIEW",
            )).scalar_one()
            attempts = connection.execute(select(m.attempts.c.id).where(
                m.attempts.c.application_id == self.application_id,
            )).all()
        self.assertEqual(receipt["ocr"], payload["ocr"])
        self.assertEqual(receipt["analysis"], payload["analysis"])
        self.assertEqual(attempts, [])

    def test_connected_worker_wires_rendered_observer_screenshot_into_ocr(self):
        from fixtures.form_scans import custom_rendered_form
        from services.applications import form_ocr
        from services.applications.form_rendered_observer import (
            AVAILABLE_ABSENT,
            STATUS_OBSERVED,
            RenderedFormObservation,
        )
        from services.applications.form_source_precedence import OCR_FALLBACK_ELIGIBLE

        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        request_id = "ocr-observer-wired"
        queued = self.client.post(path, json={"request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        image = custom_rendered_form(width=320, height=180)
        header = "\t".join(form_ocr._TSV_HEADER)
        tsv = (
            header + "\n"
            "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t96\tEmail\n"
            "5\t1\t1\t1\t1\t2\t0\t0\t1\t1\t95\taddress\n"
        )
        observed_calls = []
        tool_calls = []

        def fake_observer(html, *, capture_screenshot=False, check=None):
            observed_calls.append(capture_screenshot)
            return RenderedFormObservation(
                dom_available=AVAILABLE_ABSENT,
                accessibility_available=AVAILABLE_ABSENT,
                screenshot_png=image if capture_screenshot else None,
                status=STATUS_OBSERVED,
                reason="OBSERVED_STRUCTURED_SOURCES_ABSENT",
            )

        def tool(executable, args, timeout, check=None):
            tool_calls.append(args)
            Path(args[1] + ".tsv").write_text(tsv, encoding="utf-8")

        class FakeResponse:
            headers = {"content-type": "text/html; charset=utf-8"}
            content = b"<form></form>"

        class FakePublicClient:
            def __init__(self, website, check=None, total_timeout=None):
                self.website = website
                self.check = check

            def get(self, url):
                self.check()
                response = FakeResponse()
                response.url = url
                return response

            def allowed(self, url):
                return url == self.website

            def close(self):
                pass

        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "documents"),
        }), (
            patch("workers.tasks.PublicCompanyClient", FakePublicClient)
        ), (
            patch("workers.tasks.observe_rendered_form", side_effect=fake_observer)
        ), (
            patch("workers.application_form_review.analyze_application_form",
                  return_value=empty_analysis)
        ), (
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True)
        ), (
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True)
        ), (
            patch("services.applications.form_ocr.shutil.which",
                  side_effect=lambda name: "/fake/" + name)
        ), (
            patch("services.applications.form_ocr._run_tool", side_effect=tool)
        ):
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(observed_calls, [True])
        self.assertEqual(len(tool_calls), 1)
        exact = self.client.get(f"{path}/{request_id}")
        self.assertEqual(exact.status_code, 200, exact.text)
        payload = exact.json()
        self.assertEqual(payload["source_precedence"], OCR_FALLBACK_ELIGIBLE)
        self.assertEqual(payload["analysis"], {
            "status": "REVIEW_REQUIRED",
            "reason": "OCR_FALLBACK_REVIEW_REQUIRED",
            "fields": [],
        })
        self.assertTrue(payload["ocr"]["invoked"])
        with self.store.engine.connect() as connection:
            attempts = connection.execute(select(m.attempts.c.id).where(
                m.attempts.c.application_id == self.application_id,
            )).all()
        self.assertEqual(attempts, [])


if __name__ == "__main__":
    unittest.main()
