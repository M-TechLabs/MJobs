"""Ordinary fixture caller coverage for review-only OCR fallback (Refs #132).

Exercises the supported fixture API/worker path for OCR confidence and
persisted readback, missing local OCR executable refusal, rendered/metadata
text precedence, and operation stop/refusal without audit persistence.
"""
from contextlib import ExitStack
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.form_scans import custom_rendered_form
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import form_ocr
from services.applications.form_rendered_observer import (
    AVAILABLE_ABSENT,
    AVAILABLE_USABLE,
    STATUS_OBSERVED,
    RenderedFormObservation,
)
from services.applications.rehearsal_store import set_controlled_controls
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company
from workers.operations import request_cancel
from workers.operations import recover_expired
from workers.tasks import execute_operation


ROUTE_URL = "https://boards.greenhouse.io/example/jobs/12345"
CANVAS_HTML = b"<form><canvas>PRIVATE_CUSTOM_TEXT</canvas></form>"


class OrdinaryOcrFixtureCallerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-form-ocr-fixture-")
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'form-review.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        with fixture_server(close_connections=True) as origin:
            discover(self.store, origin, "fixture")
            job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
            verify_job_company(self.store, job)
            self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        application = self.store.application(self.application_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(
                provider="greenhouse", tenant="example", requisition="12345",
                url=ROUTE_URL,
            ))
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))
        self.path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def _queue(self, request_id):
        queued = self.client.post(self.path, json={"request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        return queued.json()["operation_id"]

    def _execute(self, operation_id, *, html, observer, patches):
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

        with ExitStack() as stack:
            stack.enter_context(patch.dict("os.environ", {
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_DATABASE_URL": self.database_url,
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
                "MJOBS_OUTPUT_DIR": str(self.root / "documents"),
            }))
            stack.enter_context(patch(
                "workers.tasks.PublicCompanyClient", FakePublicClient,
            ))
            stack.enter_context(patch(
                "workers.tasks.observe_rendered_form", observer,
            ))
            for extra in patches:
                stack.enter_context(extra)
            return execute_operation(operation_id)

    def _observer(self, observation):
        return Mock(return_value=observation)

    def _absent_observation(self, image):
        return RenderedFormObservation(
            dom_available=AVAILABLE_ABSENT,
            accessibility_available=AVAILABLE_ABSENT,
            screenshot_png=image,
            status=STATUS_OBSERVED,
            reason="OBSERVED_STRUCTURED_SOURCES_ABSENT",
        )

    def _reopen(self):
        reopened = Store(self.database_url)
        client = TestClient(create_app(
            reopened, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        return reopened, client

    def _application_audit_events(self, store):
        with store.engine.connect() as connection:
            return list(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_FORM_REVIEW",
            )).mappings())

    def _crash_retained(self, operation_id):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id,
            ).values(
                state="RUNNING",
                completed_at=None,
                lease_expires_at=(
                    datetime.now(timezone.utc) - timedelta(minutes=1)
                ).isoformat(),
                current_step="RUNNING",
                progress=0,
                recovery_metadata={"action": "RESUME"},
            ))

    def test_ocr_confidence_and_contradictory_persisted_readback_fail_closed(self):
        image = custom_rendered_form(width=320, height=180)
        header = "\t".join(form_ocr._TSV_HEADER)
        tsv = (
            header + "\n"
            "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t45\tSynthetic\n"
            "5\t1\t1\t1\t1\t2\t0\t0\t1\t1\t50\tlabel\n"
        )
        tool_calls = []

        def tool(executable, args, timeout, check=None):
            tool_calls.append(args)
            Path(args[1] + ".tsv").write_text(tsv, encoding="utf-8")

        observer = self._observer(self._absent_observation(image))
        operation_id = self._queue("fixture-ocr-confidence")
        result = self._execute(operation_id, html=CANVAS_HTML, observer=observer, patches=[
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch("services.applications.form_ocr.shutil.which",
                  side_effect=lambda name: "/fake/" + name),
            patch("services.applications.form_ocr._run_tool", side_effect=tool),
        ])
        self.assertEqual(result["status"], "COMPLETED", result)
        observer.assert_called_once()
        self.assertIs(observer.call_args.kwargs["capture_screenshot"], True)
        self.assertEqual(len(tool_calls), 1)
        exact_response = self.client.get(f"{self.path}/fixture-ocr-confidence")
        latest_response = self.client.get(self.path + "/latest")
        self.assertEqual(exact_response.status_code, 200, exact_response.text)
        self.assertEqual(latest_response.status_code, 200, latest_response.text)
        payload = exact_response.json()
        self.assertEqual(payload["state"], "COMPLETED")
        self.assertEqual(payload["source_precedence"], "OCR_FALLBACK_ELIGIBLE")
        self.assertEqual(payload["analysis"], {
            "status": "REVIEW_REQUIRED",
            "reason": "OCR_FALLBACK_REVIEW_REQUIRED",
            "fields": [],
        })
        self.assertEqual(payload["ocr"]["reason"], "OCR_TEXT_UNCERTAIN")
        self.assertTrue(payload["ocr"]["invoked"])
        self.assertEqual(payload["ocr"]["confidence_min"], 45)
        self.assertEqual(payload["ocr"]["confidence_mean"], 48)
        self.assertEqual(payload["ocr"]["lines"], [
            {"text": "Synthetic label", "confidence": 45},
        ])
        self.assertEqual(latest_response.json(), payload)
        for response in (exact_response, latest_response):
            self.assertNotIn("PRIVATE_CUSTOM_TEXT", response.text)
            self.assertNotIn("mjobs-form-ocr-", response.text)
        self.assertEqual(self.store.count("application_attempts"), 0)

        reopened, client = self._reopen()
        try:
            reopened_exact = client.get(f"{self.path}/fixture-ocr-confidence")
            reopened_latest = client.get(self.path + "/latest")
            self.assertEqual(reopened_exact.status_code, 200, reopened_exact.text)
            self.assertEqual(reopened_latest.status_code, 200, reopened_latest.text)
            self.assertEqual(reopened_exact.json(), payload)
            self.assertEqual(reopened_latest.json(), payload)
            events = self._application_audit_events(reopened)
            self.assertEqual(len(events), 1)
            original = copy.deepcopy(dict(events[0]["payload"]))

            mutations = (
                ("review_reason_with_low_confidence",
                 lambda ocr: ocr.update(reason="OCR_TEXT_REVIEW_REQUIRED")),
                ("minimum_disagrees_with_lines",
                 lambda ocr: ocr.update(confidence_min=88)),
                ("mean_below_minimum",
                 lambda ocr: ocr.update(confidence_mean=40)),
            )
            for name, mutate in mutations:
                corrupt = copy.deepcopy(original)
                mutate(corrupt["ocr"])
                with reopened.engine.begin() as connection:
                    connection.execute(update(m.audit).where(
                        m.audit.c.id == events[0]["id"],
                    ).values(payload=corrupt))
                for readback in (
                    f"{self.path}/fixture-ocr-confidence",
                    self.path + "/latest",
                ):
                    response = client.get(readback)
                    self.assertEqual(response.status_code, 409, (name, readback, response.text))
                    self.assertEqual(
                        response.json()["detail"]["code"],
                        "FORM_REVIEW_ANALYSIS_INVALID", name,
                    )
                    self.assertNotIn("Synthetic label", response.text)

            with reopened.engine.begin() as connection:
                connection.execute(update(m.audit).where(
                    m.audit.c.id == events[0]["id"],
                ).values(payload=original))
            restored = client.get(self.path + "/latest")
            self.assertEqual(restored.status_code, 200, restored.text)
            self.assertEqual(restored.json()["ocr"], payload["ocr"])
        finally:
            client.close()
            reopened.engine.dispose()

    def test_missing_local_ocr_executable_persists_review_only_readback(self):
        image = custom_rendered_form(width=320, height=180)
        observer = self._observer(self._absent_observation(image))
        operation_id = self._queue("fixture-ocr-missing-backend")
        forbidden = AssertionError("missing backend must not launch")
        result = self._execute(operation_id, html=CANVAS_HTML, observer=observer, patches=[
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch("services.applications.form_ocr.shutil.which", return_value=None),
            patch("services.applications.form_ocr._run_tool", side_effect=forbidden),
            patch("services.applications.form_ocr.subprocess.Popen", side_effect=forbidden),
        ])
        self.assertEqual(result["status"], "COMPLETED", result)
        observer.assert_called_once()
        self.assertIs(observer.call_args.kwargs["capture_screenshot"], True)

        reopened, client = self._reopen()
        try:
            exact = client.get(f"{self.path}/fixture-ocr-missing-backend")
            latest = client.get(self.path + "/latest")
            self.assertEqual(exact.status_code, 200, exact.text)
            self.assertEqual(latest.status_code, 200, latest.text)
            payload = exact.json()
            self.assertEqual(payload["state"], "COMPLETED")
            self.assertEqual(payload["source_precedence"], "OCR_FALLBACK_ELIGIBLE")
            self.assertEqual(payload["analysis"], {
                "status": "REVIEW_REQUIRED",
                "reason": "OCR_FALLBACK_REVIEW_REQUIRED",
                "fields": [],
            })
            self.assertEqual(payload["ocr"]["reason"], "OCR_BACKEND_UNAVAILABLE")
            self.assertFalse(payload["ocr"]["invoked"])
            self.assertEqual(payload["ocr"]["source_precedence"], "OCR_FALLBACK_ELIGIBLE")
            self.assertEqual(
                payload["ocr"]["input_sha256"],
                hashlib.sha256(image).hexdigest(),
            )
            self.assertEqual(payload["ocr"]["engine"], None)
            self.assertEqual(payload["ocr"]["language"], None)
            self.assertEqual(payload["ocr"]["page_segmentation"], None)
            self.assertEqual(payload["ocr"]["lines"], [])
            self.assertEqual(payload["ocr"]["line_count"], 0)
            self.assertEqual(payload["ocr"]["word_count"], 0)
            self.assertIsNone(payload["ocr"]["confidence_min"])
            self.assertEqual(latest.json(), payload)
            for response in (exact, latest):
                self.assertNotIn("PRIVATE_CUSTOM_TEXT", response.text)
                self.assertNotIn("data:image", response.text)
                self.assertNotIn("mjobs-form-ocr-", response.text)
            self.assertEqual(len(self._application_audit_events(reopened)), 1)
            self.assertEqual(reopened.count("application_attempts"), 0)
        finally:
            client.close()
            reopened.engine.dispose()

    def test_retained_ocr_receipt_retry_reuses_receipt_when_extractor_unavailable(self):
        image = custom_rendered_form(width=320, height=180)
        observer = self._observer(self._absent_observation(image))
        operation_id = self._queue("fixture-ocr-retry-retained")
        result = self._execute(operation_id, html=CANVAS_HTML, observer=observer, patches=[
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch("services.applications.form_ocr.shutil.which", return_value=None),
            patch("services.applications.form_ocr._run_tool",
                  side_effect=AssertionError("missing backend must not launch")),
        ])
        self.assertEqual(result["status"], "COMPLETED", result)
        retained = self.client.get(f"{self.path}/fixture-ocr-retry-retained").json()
        self.assertEqual(retained["ocr"]["reason"], "OCR_BACKEND_UNAVAILABLE")
        self._crash_retained(operation_id)
        forbidden = AssertionError("retry must reuse the retained OCR receipt")
        with patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True), patch(
            "services.applications.form_ocr.shutil.which", side_effect=forbidden,
        ), patch("services.applications.form_ocr._run_tool", side_effect=forbidden), patch(
            "services.applications.form_ocr.subprocess.Popen", side_effect=forbidden,
        ):
            self.assertEqual(recover_expired(self.store), 1)
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
        self.assertEqual(operation["state"], "COMPLETED")
        self.assertIsNone(operation["error"])
        reread = self.client.get(f"{self.path}/fixture-ocr-retry-retained")
        self.assertEqual(reread.status_code, 200, reread.text)
        self.assertEqual(reread.json(), retained)
        self.assertEqual(len(self._application_audit_events(self.store)), 1)
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_retained_ocr_receipt_retry_refuses_contradictory_extractor_provenance(self):
        image = custom_rendered_form(width=320, height=180)
        observer = self._observer(self._absent_observation(image))
        operation_id = self._queue("fixture-ocr-retry-contradictory")
        result = self._execute(operation_id, html=CANVAS_HTML, observer=observer, patches=[
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch("services.applications.form_ocr.shutil.which", return_value=None),
            patch("services.applications.form_ocr._run_tool",
                  side_effect=AssertionError("missing backend must not launch")),
        ])
        self.assertEqual(result["status"], "COMPLETED", result)
        with self.store.engine.begin() as connection:
            event = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_FORM_REVIEW",
            )).mappings().one()
            payload = copy.deepcopy(dict(event["payload"]))
            payload["ocr"].update({
                "truncated": True,
                "redacted": True,
                "image_width": 320,
                "image_height": 180,
                "input_sha256": None,
            })
            connection.execute(update(m.audit).where(
                m.audit.c.id == event["id"],
            ).values(payload=payload))
        self._crash_retained(operation_id)
        self.assertEqual(recover_expired(self.store), 1)
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
        self.assertEqual(operation["state"], "QUEUED")
        self.assertEqual(operation["error"], "LEASE_EXPIRED")
        self.assertEqual(len(self._application_audit_events(self.store)), 1)
        readback = self.client.get(f"{self.path}/fixture-ocr-retry-contradictory")
        self.assertEqual(readback.status_code, 409, readback.text)
        self.assertEqual(
            readback.json()["detail"]["code"], "FORM_REVIEW_ANALYSIS_INVALID",
        )
        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "documents"),
        }), patch(
            "workers.tasks.PublicCompanyClient",
            side_effect=AssertionError("corrupt receipt retry must not fetch"),
        ):
            retry = execute_operation(operation_id)
        self.assertEqual(retry["status"], "DEAD_LETTERED", retry)
        self.assertEqual(retry["error_category"], "FORM_REVIEW_ANALYSIS_INVALID", retry)
        self.assertEqual(len(self._application_audit_events(self.store)), 1)
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_rendered_text_precedence_blocks_ocr_through_fixture_caller(self):
        image = custom_rendered_form(width=320, height=180)
        html = b"<form><p>Email address</p></form>"
        observer = self._observer(RenderedFormObservation(
            dom_available=AVAILABLE_USABLE,
            accessibility_available=AVAILABLE_ABSENT,
            screenshot_png=None,
            status=STATUS_OBSERVED,
            reason="OBSERVED_SOURCE_DATA_AVAILABLE",
        ))
        operation_id = self._queue("fixture-ocr-rendered-text-precedence")
        forbidden = AssertionError("OCR must not run when rendered text exists")
        result = self._execute(operation_id, html=html, observer=observer, patches=[
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch("services.applications.form_ocr.shutil.which", side_effect=forbidden),
            patch("services.applications.form_ocr._run_tool", side_effect=forbidden),
            patch("services.applications.form_ocr.subprocess.Popen", side_effect=forbidden),
        ])
        self.assertEqual(result["status"], "COMPLETED", result)
        observer.assert_called_once()
        self.assertEqual(observer.call_args.args[0], html)
        reopened, client = self._reopen()
        try:
            exact = client.get(f"{self.path}/fixture-ocr-rendered-text-precedence")
            latest = client.get(self.path + "/latest")
            self.assertEqual(exact.status_code, 200, exact.text)
            self.assertEqual(latest.status_code, 200, latest.text)
            payload = exact.json()
            self.assertEqual(payload["source_precedence"], "SOURCE_DATA_AVAILABLE")
            self.assertIsNone(payload["ocr"])
            self.assertEqual(payload["analysis"], {
                "status": "REVIEW_REQUIRED",
                "reason": "NO_STRUCTURED_FORM_FIELDS",
                "fields": [],
            })
            self.assertEqual(latest.json(), payload)
            self.assertEqual(len(self._application_audit_events(reopened)), 1)
            self.assertEqual(reopened.count("application_attempts"), 0)
        finally:
            client.close()
            reopened.engine.dispose()

    def test_structured_metadata_precedence_skips_observer_and_ocr(self):
        html = (
            b"<form><label for='email'>Email</label>"
            b"<input id='email' name='email' type='email'></form>"
        )
        observer = Mock(side_effect=AssertionError("observer must not run"))
        operation_id = self._queue("fixture-ocr-metadata-precedence")
        forbidden = AssertionError("OCR must not run when metadata fields exist")
        result = self._execute(operation_id, html=html, observer=observer, patches=[
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch("services.applications.form_ocr.shutil.which", side_effect=forbidden),
            patch("services.applications.form_ocr._run_tool", side_effect=forbidden),
            patch("services.applications.form_ocr.subprocess.Popen", side_effect=forbidden),
        ])
        self.assertEqual(result["status"], "COMPLETED", result)
        exact = self.client.get(f"{self.path}/fixture-ocr-metadata-precedence")
        self.assertEqual(exact.status_code, 200, exact.text)
        payload = exact.json()
        self.assertEqual(payload["source_precedence"], "SOURCE_DATA_AVAILABLE")
        self.assertIsNone(payload["ocr"])
        self.assertEqual(payload["analysis"]["status"], "ANALYZED")
        self.assertEqual(payload["analysis"]["fields"][0]["name"], "email")
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_reopened_retained_ocr_receipt_is_stale_when_authorized_input_changes(
            self):
        image = custom_rendered_form(width=320, height=180)
        header = "\t".join(form_ocr._TSV_HEADER)
        tsv = (
            header + "\n"
            "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t96\tSynthetic\n"
            "5\t1\t1\t1\t1\t2\t0\t0\t1\t1\t95\tapplicant@example.invalid\n"
        )

        def tool(executable, args, timeout, check=None):
            Path(args[1] + ".tsv").write_text(tsv, encoding="utf-8")

        observer = self._observer(self._absent_observation(image))
        request_id = "fixture-ocr-reopen-input"
        operation_id = self._queue(request_id)
        result = self._execute(operation_id, html=CANVAS_HTML, observer=observer, patches=[
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch("services.applications.form_ocr.shutil.which",
                  side_effect=lambda name: "/fake/" + name),
            patch("services.applications.form_ocr._run_tool", side_effect=tool),
        ])
        self.assertEqual(result["status"], "COMPLETED", result)
        exact_path = f"{self.path}/{request_id}"
        original = self.client.get(exact_path)
        self.assertEqual(original.status_code, 200, original.text)
        original_payload = original.json()
        self.assertEqual(original_payload["state"], "COMPLETED")
        self.assertEqual(original_payload["source_precedence"], "OCR_FALLBACK_ELIGIBLE")
        self.assertEqual(original_payload["ocr"]["reason"], "OCR_TEXT_REVIEW_REQUIRED")
        self.assertTrue(original_payload["ocr"]["invoked"])
        self.assertTrue(original_payload["ocr"]["redacted"])
        self.assertNotIn("applicant@example.invalid", original.text)

        reopened, client = self._reopen()
        try:
            profile = reopened.profile("fixture")
            previous_version = profile["version"]
            profile["name"] = "Changed Synthetic Applicant"
            current_version = reopened.save_profile(
                profile, expected_version=previous_version,
            )
            self.assertNotEqual(current_version, previous_version)

            latest = client.get(self.path + "/latest")
            self.assertEqual(latest.status_code, 200, latest.text)
            self.assertEqual(latest.json(), {
                "request_id": None,
                "state": "UNKNOWN",
                "error_code": None,
                "analysis": None,
                "source_precedence": None,
                "ocr": None,
            })
            for response in (latest,):
                self.assertNotIn("applicant@example.invalid", response.text)
                self.assertNotIn("Synthetic [REDACTED]", response.text)
                self.assertNotIn("OCR_TEXT_REVIEW_REQUIRED", response.text)

            historical = client.get(exact_path)
            self.assertEqual(historical.status_code, 200, historical.text)
            self.assertEqual(historical.json(), original_payload)
            self.assertNotIn("applicant@example.invalid", historical.text)
            self.assertEqual(historical.json()["ocr"]["lines"], [
                {"text": "Synthetic [REDACTED]", "confidence": 95},
            ])

            conflict = client.post(self.path, json={"request_id": request_id})
            self.assertEqual(conflict.status_code, 409, conflict.text)
            self.assertEqual(
                conflict.json()["detail"]["code"],
                "FORM_REVIEW_IDEMPOTENCY_CONFLICT",
            )
            fresh = client.post(
                self.path, json={"request_id": request_id + "-fresh"},
            )
            self.assertEqual(fresh.status_code, 202, fresh.text)
            queued = client.get(self.path + "/latest")
            self.assertEqual(queued.status_code, 200, queued.text)
            self.assertEqual(queued.json(), {
                "request_id": request_id + "-fresh",
                "state": "QUEUED",
                "error_code": None,
                "analysis": None,
                "source_precedence": None,
                "ocr": None,
            })
            self.assertNotIn("applicant@example.invalid", queued.text)
            self.assertNotIn("Synthetic [REDACTED]", queued.text)
            self.assertEqual(len(self._application_audit_events(reopened)), 1)
            self.assertEqual(reopened.count("application_attempts"), 0)
        finally:
            client.close()
            reopened.engine.dispose()

    def test_operation_cancel_during_ocr_stops_without_audit_persistence(self):
        image = custom_rendered_form(width=320, height=180)
        header = "\t".join(form_ocr._TSV_HEADER)
        tsv = header + "\n5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t96\tEmail\n"
        operation_id = self._queue("fixture-ocr-cancel")
        tool_calls = []

        def tool(executable, args, timeout, check=None):
            tool_calls.append(args)
            Path(args[1] + ".tsv").write_text(tsv, encoding="utf-8")
            request_cancel(self.store, operation_id)
            check()

        observer = self._observer(self._absent_observation(image))
        result = self._execute(operation_id, html=CANVAS_HTML, observer=observer, patches=[
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch("services.applications.form_ocr.shutil.which",
                  side_effect=lambda name: "/fake/" + name),
            patch("services.applications.form_ocr._run_tool", side_effect=tool),
        ])
        self.assertEqual(result["status"], "CANCELLED", result)
        self.assertEqual(result["error_category"], "CANCEL_REQUESTED", result)
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(self._application_audit_events(self.store), [])
        self.assertEqual(self.store.count("application_attempts"), 0)
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
        self.assertEqual(operation["state"], "CANCELLED")
        self.assertEqual(operation["error"], "CANCEL_REQUESTED")
        readback = self.client.get(f"{self.path}/fixture-ocr-cancel")
        self.assertEqual(readback.status_code, 200, readback.text)
        payload = readback.json()
        self.assertEqual(payload["state"], "CANCELLED")
        self.assertIsNone(payload["analysis"])
        self.assertIsNone(payload["source_precedence"])
        self.assertIsNone(payload["ocr"])
        self.assertNotIn("PRIVATE_CUSTOM_TEXT", readback.text)

    def test_pause_refusal_during_ocr_stops_without_audit_persistence(self):
        image = custom_rendered_form(width=320, height=180)
        header = "\t".join(form_ocr._TSV_HEADER)
        tsv = header + "\n5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t96\tEmail\n"
        operation_id = self._queue("fixture-ocr-pause")
        tool_calls = []

        def tool(executable, args, timeout, check=None):
            tool_calls.append(args)
            Path(args[1] + ".tsv").write_text(tsv, encoding="utf-8")
            set_controlled_controls(
                self.store, "fixture", self.application_id,
                request_id="pause-during-ocr", paused=True, daily_limit=10,
            )
            check()

        observer = self._observer(self._absent_observation(image))
        result = self._execute(operation_id, html=CANVAS_HTML, observer=observer, patches=[
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch("services.applications.form_ocr.shutil.which",
                  side_effect=lambda name: "/fake/" + name),
            patch("services.applications.form_ocr._run_tool", side_effect=tool),
        ])
        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error_category"], "APPLICATION_AUTOMATION_PAUSED", result)
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(self._application_audit_events(self.store), [])
        self.assertEqual(self.store.count("application_attempts"), 0)
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
        self.assertEqual(operation["state"], "QUEUED")
        self.assertEqual(operation["error"], "APPLICATION_AUTOMATION_PAUSED")
        readback = self.client.get(f"{self.path}/fixture-ocr-pause")
        self.assertEqual(readback.status_code, 200, readback.text)
        payload = readback.json()
        self.assertEqual(payload["state"], "QUEUED")
        self.assertIsNone(payload["analysis"])
        self.assertIsNone(payload["source_precedence"])
        self.assertIsNone(payload["ocr"])
        self.assertNotIn("PRIVATE_CUSTOM_TEXT", readback.text)
        self.assertNotIn("Email", json.dumps(payload))


if __name__ == "__main__":
    unittest.main()
