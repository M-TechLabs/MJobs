"""Durable, read-only Greenhouse form review worker behavior."""
import copy
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import select, update

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now
from services.applications import form_ocr
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from workers.operations import OperationCancelled
from workers.application_form_review import FormReviewError, handle_form_review


SAFE_ANALYSIS = {
    "status": "REVIEW_REQUIRED",
    "reason": "FORM_REQUIRES_HUMAN_REVIEW",
    "fields": [{
        "id": "email", "name": "email", "type": "email",
        "required": True, "review_reason": None,
    }],
}


class ApplicationFormReviewWorkerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'form-review.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            job = next(row for row in self.store.jobs("fixture")
                       if row["requisition"] == "B")
            self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        self.application = self.store.application(self.application_id)
        self.route_url = "https://boards.greenhouse.io/example/jobs/12345"
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.application["route_id"],
            ).values(provider="greenhouse", tenant="example", requisition="12345",
                     url=self.route_url))
        self.application = self.store.application(self.application_id)

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def make_operation(self, **overrides):
        params = {
            "profile_id": "fixture",
            "application_id": self.application_id,
            "route_id": self.application["route_id"],
            "route_url": self.route_url,
            "provider": "greenhouse",
            "request_id": "review-request-001",
            "input_fingerprint": "a" * 64,
        }
        params.update(overrides)
        operation_id = identity("APPLICATION_FORM_REVIEW", self.application_id, params)
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=operation_id, kind="APPLICATION_FORM_REVIEW",
                entity_id=self.application_id, params=params, state="RUNNING",
                error=None, updated_at=now(), attempt_count=1,
                cancel_requested=False,
                lease_expires_at=(datetime.now(timezone.utc)
                                  + timedelta(minutes=2)).isoformat(),
                last_attempt_at=now(),
            ))
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())

    def with_analysis_service(self, report=SAFE_ANALYSIS):
        parser = Mock(return_value=copy.deepcopy(report))
        # Patch the import actually used by the worker; the legacy parser
        # module was replaced by the provider-aware analysis interface.
        return patch("workers.application_form_review.analyze_application_form", parser), parser

    def audit_events(self, operation_id):
        with self.store.engine.connect() as connection:
            rows = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_FORM_REVIEW",
            )).mappings()
            return [dict(row) for row in rows
                    if row["payload"].get("operation_id") == operation_id]

    def configure_provider_route(self, provider, url, tenant, requisition):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.application["route_id"],
            ).values(provider=provider, tenant=tenant, requisition=requisition, url=url))
        self.application = self.store.application(self.application_id)

    def test_workday_durable_dispatch_is_synthetic_value_free_and_manual_review_only(self):
        route_url = (
            "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/"
            "San-Francisco/Software_Engineer_R12345"
        )
        self.configure_provider_route("workday", route_url, "acme", "R12345")
        forms = (
            ('<form><label for="email">Email address</label>'
             '<input id="email" name="email" type="email" required '
             'value="PRIVATE_VALUE"></form>',
            "WORKDAY_DYNAMIC_SEMANTICS_UNOBSERVED", "UNKNOWN_QUESTION"),
            ('<form><label for="question">What do you enjoy learning?</label>'
             '<textarea id="question" name="question">PRIVATE_ANSWER</textarea></form>',
             "WORKDAY_DYNAMIC_SEMANTICS_UNOBSERVED", "UNKNOWN_QUESTION"),
            ('<form><input id="ssn" name="ssn" value="PRIVATE_SSN"></form>',
             "WORKDAY_DYNAMIC_SEMANTICS_UNOBSERVED", "SENSITIVE_FIELD"),
            ('<form><div class="cf-turnstile">PRIVATE_CHALLENGE</div>'
             '<input id="email" name="email" type="email"></form>',
             "CHALLENGE_PROTECTED", None),
        )

        for index, (html, reason, field_reason) in enumerate(forms):
            with self.subTest(reason=reason, index=index):
                operation = self.make_operation(
                    route_url=route_url, provider="workday",
                    request_id=f"workday-review-{index}",
                    input_fingerprint=str(index + 1) * 64,
                )
                fetch_html = Mock(return_value=html)
                result = handle_form_review(
                    self.store, operation, fetch_html=fetch_html, check=lambda: None,
                )
                self.assertEqual(result["status"], "REVIEW_REQUIRED")
                self.assertEqual(result["analysis"]["reason"], reason)
                if field_reason:
                    self.assertIn(field_reason, [
                        field["review_reason"] for field in result["analysis"]["fields"]
                    ])
                fetch_html.assert_called_once_with(route_url)
                serialized = json.dumps(self.audit_events(operation["id"])[0]["payload"])
                for private in ("PRIVATE_VALUE", "PRIVATE_ANSWER", "PRIVATE_SSN",
                                "PRIVATE_CHALLENGE", "What do you enjoy learning?"):
                    self.assertNotIn(private, serialized)
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_workday_unlabeled_required_field_persists_review_and_replays(self):
        route_url = (
            "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/"
            "San-Francisco/Software_Engineer_R12345"
        )
        self.configure_provider_route("workday", route_url, "acme", "R12345")
        operation = self.make_operation(
            route_url=route_url, provider="workday",
            request_id="workday-unlabeled-required",
            input_fingerprint="e" * 64,
        )
        html = (
            '<form><input id="custom-question-1" name="custom_question" '
            'type="text" required aria-label="" value="PRIVATE_UNLABELED_VALUE" '
            'data-workday-conditional="false" '
            'data-workday-repeatable="false"></form>'
        )
        fetch_html = Mock(return_value=html)

        result = handle_form_review(
            self.store, operation, fetch_html=fetch_html, check=lambda: None,
        )

        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["analysis"]["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["analysis"]["reason"], "MANUAL_REVIEW_REQUIRED")
        self.assertEqual(result["analysis"]["fields"], [{
            "id": "custom-question-1", "name": "custom_question",
            "type": "text", "required": True,
            "review_reason": "UNLABELED_REQUIRED_FIELD",
        }])
        self.assertIsNotNone(result["analysis"]["dynamic_review"])
        replay_fetch = Mock(side_effect=AssertionError("replay refetched"))
        replay = handle_form_review(
            self.store, operation, fetch_html=replay_fetch, check=lambda: None,
        )
        self.assertEqual(replay, result)
        replay_fetch.assert_not_called()
        fetch_html.assert_called_once_with(route_url)
        from workers.application_form_review import form_review_saved
        with self.store.engine.connect() as connection:
            self.assertTrue(form_review_saved(connection, operation))
        events = self.audit_events(operation["id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["analysis"], result["analysis"])
        serialized = json.dumps(events[0]["payload"])
        self.assertNotIn("PRIVATE_UNLABELED_VALUE", serialized)
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_icims_required_contact_review_persists_and_replays_without_actions(self):
        route_url = "https://careers-example.icims.com/jobs/6534/hr-it--project-manager/job"
        self.configure_provider_route("icims", route_url, "example", "6534")
        operation = self.make_operation(provider="icims", route_url=route_url)
        html = (
            '<form><label for="email">Email address</label>'
            '<input id="email" name="email" type="email" required '
            'value="PRIVATE_ICIMS_VALUE"></form>'
        )
        fetch_html = Mock(return_value=html)

        result = handle_form_review(
            self.store, operation, fetch_html=fetch_html, check=lambda: None,
        )
        replay_fetch = Mock(side_effect=AssertionError("replay refetched"))
        replay = handle_form_review(
            self.store, operation, fetch_html=replay_fetch, check=lambda: None,
        )

        expected = {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": "email", "name": "email", "type": "email",
                "required": True, "review_reason": "REQUIRED_FIELD_REVIEW",
            }],
        }
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["analysis"], expected)
        self.assertEqual(replay, result)
        fetch_html.assert_called_once_with(route_url)
        replay_fetch.assert_not_called()
        events = self.audit_events(operation["id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["analysis"], expected)
        serialized = json.dumps(events[0]["payload"])
        self.assertNotIn("PRIVATE_ICIMS_VALUE", serialized)
        self.assertNotIn("Email address", serialized)
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_icims_undeclared_field_review_reason_is_not_persisted(self):
        route_url = "https://careers-example.icims.com/jobs/6534/hr-it--project-manager/job"
        self.configure_provider_route("icims", route_url, "example", "6534")
        operation = self.make_operation(provider="icims", route_url=route_url)
        report = copy.deepcopy(SAFE_ANALYSIS)
        report["fields"][0]["review_reason"] = "UNDECLARED_REVIEW_REASON"
        service_patch, parser = self.with_analysis_service(report)
        html = '<form><input id="email" name="email" type="email" required></form>'
        fetch_html = Mock(return_value=html)

        with service_patch:
            with self.assertRaises(FormReviewError) as raised:
                handle_form_review(
                    self.store, operation, fetch_html=fetch_html, check=lambda: None,
                )

        self.assertEqual(raised.exception.code, "FORM_REVIEW_ANALYSIS_INVALID")
        fetch_html.assert_called_once_with(route_url)
        parser.assert_called_once_with("icims", html, route_url=route_url)
        self.assertEqual(self.audit_events(operation["id"]), [])
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_greenhouse_and_lever_durable_dispatch_reports_remain_unchanged(self):
        providers = (
            ("greenhouse", "https://boards.greenhouse.io/example/jobs/12345",
             "example", "12345",
             '<form><label for="email">Email address</label>'
             '<input id="email" name="email" type="email" required></form>',
             {"id": "email", "name": "email", "type": "email",
              "required": True, "review_reason": None}),
            ("lever", "https://jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000",
             "example", "123e4567-e89b-12d3-a456-426614174000",
             '<form><label for="name">Full name</label>'
             '<input id="name" name="full_name" type="text"></form>',
             {"id": "name", "name": "full_name", "type": "text",
              "required": False, "review_reason": None}),
        )
        for index, (provider, route_url, tenant, requisition, html, field) in enumerate(providers):
            with self.subTest(provider=provider):
                self.configure_provider_route(provider, route_url, tenant, requisition)
                operation = self.make_operation(
                    provider=provider, route_url=route_url,
                    request_id=f"unchanged-{provider}",
                    input_fingerprint=str(index + 5) * 64,
                )
                result = handle_form_review(
                    self.store, operation, fetch_html=Mock(return_value=html),
                    check=lambda: None,
                )
                self.assertEqual(result["status"], "ANALYZED")
                self.assertIsNone(result["analysis"]["reason"])
                self.assertEqual(result["analysis"]["fields"], [field])
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_workday_tenant_or_requisition_mismatch_fails_before_fetch(self):
        route_url = (
            "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/"
            "San-Francisco/Software_Engineer_R12345"
        )
        invalid_metadata = (("other", "R12345"), ("acme", "R999"))
        for index, (tenant, requisition) in enumerate(invalid_metadata):
            with self.subTest(tenant=tenant, requisition=requisition):
                self.configure_provider_route("workday", route_url, tenant, requisition)
                operation = self.make_operation(
                    route_url=route_url, provider="workday",
                    request_id=f"mismatch-{index}",
                    input_fingerprint=str(index + 7) * 64,
                )
                fetch_html = Mock(
                    side_effect=AssertionError("mismatched metadata must not fetch")
                )
                with self.assertRaises(FormReviewError) as raised:
                    handle_form_review(
                        self.store, operation, fetch_html=fetch_html, check=lambda: None,
                    )
                self.assertEqual(raised.exception.code, "FORM_REVIEW_ROUTE_UNSUPPORTED")
                fetch_html.assert_not_called()
                self.assertEqual(self.audit_events(operation["id"]), [])

    def test_workday_metadata_case_is_canonicalized_like_adapter(self):
        route_url = (
            "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/"
            "San-Francisco/Software_Engineer_R12345"
        )
        self.configure_provider_route("workday", route_url, "ACME", "r12345")
        operation = self.make_operation(route_url=route_url, provider="workday")
        fetch_html = Mock(return_value=(
            '<form><label for="email">Email address</label>'
            '<input id="email" name="email" type="email"></form>'
        ))

        result = handle_form_review(
            self.store, operation, fetch_html=fetch_html, check=lambda: None,
        )

        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["analysis"]["reason"], "WORKDAY_DYNAMIC_SEMANTICS_UNOBSERVED")
        fetch_html.assert_called_once_with(route_url)

    def test_review_persists_only_safe_report_and_replay_does_not_fetch_again(self):
        operation = self.make_operation()
        html = "<form>PRIVATE_CURRENT_ANSWER raw page body</form>"
        fetch_html = Mock(return_value=html)
        service_patch, parser = self.with_analysis_service()
        with service_patch:
            result = handle_form_review(
                self.store, operation, fetch_html=fetch_html, check=lambda: None,
            )
            replay = handle_form_review(
                self.store, operation,
                fetch_html=Mock(side_effect=AssertionError("replay refetched")),
                check=lambda: None,
            )

        self.assertEqual(result["operation_id"], operation["id"])
        self.assertEqual(result["analysis"], SAFE_ANALYSIS)
        self.assertEqual(replay, result)
        fetch_html.assert_called_once_with(self.route_url)
        parser.assert_called_once_with(
            "greenhouse", html, route_url=self.route_url,
        )
        events = self.audit_events(operation["id"])
        self.assertEqual(len(events), 1)
        serialized = json.dumps(events[0]["payload"])
        self.assertNotIn("PRIVATE_CURRENT_ANSWER", serialized)
        self.assertNotIn("raw page body", serialized)
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_unsupported_or_stale_route_fails_before_any_fetch(self):
        operation = self.make_operation(route_url="https://evil.example/jobs/12345")
        fetch_html = Mock(side_effect=AssertionError("must not fetch unsupported route"))
        with self.assertRaises(FormReviewError) as raised:
            handle_form_review(
                self.store, operation, fetch_html=fetch_html, check=lambda: None,
            )
        self.assertEqual(raised.exception.code, "FORM_REVIEW_INPUT_STALE")
        fetch_html.assert_not_called()
        self.assertEqual(self.audit_events(operation["id"]), [])

    def test_cancellation_after_fetch_prevents_analysis_persistence(self):
        operation = self.make_operation()
        checks = 0

        def check():
            nonlocal checks
            checks += 1
            if checks == 2:
                raise OperationCancelled("internal-only cancellation detail")

        service_patch, parser = self.with_analysis_service()
        with service_patch:
            with self.assertRaises(OperationCancelled):
                handle_form_review(
                    self.store, operation,
                    fetch_html=lambda _url: "<form>PRIVATE_CURRENT_ANSWER</form>",
                    check=check,
                )
        parser.assert_not_called()
        self.assertEqual(self.audit_events(operation["id"]), [])

    def test_fetch_exception_becomes_fixed_code_without_remote_detail(self):
        operation = self.make_operation()
        service_patch, parser = self.with_analysis_service()
        with service_patch:
            with self.assertRaises(FormReviewError) as raised:
                handle_form_review(
                    self.store, operation,
                    fetch_html=lambda _url: (_ for _ in ()).throw(
                        RuntimeError("private provider response and page contents")
                    ),
                    check=lambda: None,
                )
        self.assertEqual(raised.exception.code, "FORM_REVIEW_FETCH_FAILED")
        self.assertNotIn("private provider response", str(raised.exception))
        parser.assert_not_called()
        self.assertEqual(self.audit_events(operation["id"]), [])

    def test_structured_fields_record_source_data_available_with_zero_ocr_calls(self):
        from services.applications.form_source_precedence import SOURCE_DATA_AVAILABLE

        operation = self.make_operation()
        html = (
            "<form><label for='email'>Email address</label>"
            "<input id='email' name='email' type='email'></form>"
        )
        fetch_html = Mock(return_value=html)
        forbidden = AssertionError("OCR must not run when structured sources exist")
        with (
            patch("services.career_profile.ocr.ocr_pdf_pages", side_effect=forbidden),
            patch("subprocess.Popen", side_effect=forbidden),
            patch("subprocess.run", side_effect=forbidden),
        ):
            result = handle_form_review(
                self.store, operation, fetch_html=fetch_html, check=lambda: None,
            )
            replay = handle_form_review(
                self.store, operation,
                fetch_html=Mock(side_effect=AssertionError("replay refetched")),
                check=lambda: None,
            )

        self.assertEqual(result["status"], "ANALYZED")
        self.assertEqual(result["source_precedence"], SOURCE_DATA_AVAILABLE)
        self.assertEqual(result["analysis"]["fields"][0]["name"], "email")
        self.assertEqual(replay, result)
        fetch_html.assert_called_once_with(self.route_url)
        events = self.audit_events(operation["id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["source_precedence"], SOURCE_DATA_AVAILABLE)
        self.assertEqual(events[0]["payload"]["analysis"], result["analysis"])
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_empty_custom_rendered_form_requires_review_without_ocr_backend(self):
        from services.applications.form_source_precedence import MANUAL_REVIEW_REQUIRED

        operation = self.make_operation()
        html = (
            "<form><canvas data-private='PRIVATE_CANVAS'>"
            "PRIVATE_CUSTOM_TEXT</canvas></form>"
        )
        forbidden = AssertionError("OCR must not run without a trusted backend")
        with (
            patch("services.career_profile.ocr.ocr_pdf_pages", side_effect=forbidden),
            patch("subprocess.Popen", side_effect=forbidden),
            patch("subprocess.run", side_effect=forbidden),
        ):
            result = handle_form_review(
                self.store, operation, fetch_html=Mock(return_value=html),
                check=lambda: None,
            )

        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["source_precedence"], MANUAL_REVIEW_REQUIRED)
        self.assertEqual(result["analysis"], {
            "status": "REVIEW_REQUIRED",
            "reason": "NO_FORM_CONTROLS",
            "fields": [],
        })
        serialized = json.dumps(result) + json.dumps(self.audit_events(operation["id"]))
        self.assertNotIn("PRIVATE_CANVAS", serialized)
        self.assertNotIn("PRIVATE_CUSTOM_TEXT", serialized)
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_empty_analyzed_observation_is_never_persisted_as_analyzed_without_ocr(self):
        from services.applications.form_source_precedence import MANUAL_REVIEW_REQUIRED

        operation = self.make_operation()
        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        service_patch, parser = self.with_analysis_service(empty_analysis)
        with service_patch:
            result = handle_form_review(
                self.store, operation, fetch_html=Mock(return_value="<form></form>"),
                check=lambda: None,
            )

        parser.assert_called_once()
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["source_precedence"], MANUAL_REVIEW_REQUIRED)
        self.assertEqual(result["analysis"], {
            "status": "REVIEW_REQUIRED",
            "reason": "NO_STRUCTURED_FORM_FIELDS",
            "fields": [],
        })
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_ocr_eligible_empty_form_stays_review_only_when_no_executor_runs(self):
        from services.applications.form_source_precedence import OCR_FALLBACK_ELIGIBLE

        operation = self.make_operation()
        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        service_patch, _parser = self.with_analysis_service(empty_analysis)
        forbidden = AssertionError("OCR execution is not configured and must not run")
        with (
            service_patch,
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
            patch("services.career_profile.ocr.ocr_pdf_pages", side_effect=forbidden),
            patch("subprocess.Popen", side_effect=forbidden),
            patch("subprocess.run", side_effect=forbidden),
        ):
            result = handle_form_review(
                self.store, operation, fetch_html=Mock(return_value="<form></form>"),
                check=lambda: None,
            )
            replay = handle_form_review(
                self.store, operation,
                fetch_html=Mock(side_effect=AssertionError("replay refetched")),
                check=lambda: None,
            )

        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["source_precedence"], OCR_FALLBACK_ELIGIBLE)
        self.assertEqual(result["analysis"], {
            "status": "REVIEW_REQUIRED",
            "reason": "OCR_FALLBACK_NOT_INVOKED",
            "fields": [],
        })
        self.assertEqual(replay, result)
        self.assertEqual(
            self.audit_events(operation["id"])[0]["payload"]["source_precedence"],
            OCR_FALLBACK_ELIGIBLE,
        )
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_challenge_protected_form_never_becomes_ocr_eligible(self):
        from services.applications.form_source_precedence import MANUAL_REVIEW_REQUIRED

        operation = self.make_operation()
        html = (
            "<form><div class='cf-turnstile'>PRIVATE_CHALLENGE</div>"
            "<input id='email' name='email' type='email'></form>"
        )
        with (
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            result = handle_form_review(
                self.store, operation, fetch_html=Mock(return_value=html),
                check=lambda: None,
            )

        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["analysis"]["reason"], "CHALLENGE_PROTECTED")
        self.assertEqual(result["source_precedence"], MANUAL_REVIEW_REQUIRED)
        serialized = json.dumps(self.audit_events(operation["id"]))
        self.assertNotIn("PRIVATE_CHALLENGE", serialized)

    def test_contradictory_source_observation_is_recorded_as_manual_review(self):
        from services.applications.form_source_precedence import MANUAL_REVIEW_REQUIRED

        operation = self.make_operation()
        html = "<form><input id='email' name='email' type='email'></form>"
        with patch(
            "workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE",
            {"contradictory": True},
        ):
            result = handle_form_review(
                self.store, operation, fetch_html=Mock(return_value=html),
                check=lambda: None,
            )

        self.assertEqual(result["source_precedence"], MANUAL_REVIEW_REQUIRED)
        self.assertEqual(result["status"], "ANALYZED")
        self.assertEqual(result["analysis"]["fields"][0]["name"], "email")

    def test_legacy_receipt_without_source_precedence_replays_as_manual_review(self):
        from services.applications.form_source_precedence import MANUAL_REVIEW_REQUIRED

        operation = self.make_operation()
        service_patch, _parser = self.with_analysis_service()
        with service_patch:
            handle_form_review(
                self.store, operation,
                fetch_html=Mock(return_value="<form>PRIVATE_CURRENT_ANSWER</form>"),
                check=lambda: None,
            )
        event = self.audit_events(operation["id"])[0]
        payload = event["payload"]
        payload.pop("source_precedence")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == event["id"],
            ).values(payload=payload))
        fetch_html = Mock(side_effect=AssertionError("replay refetched"))

        replay = handle_form_review(
            self.store, operation, fetch_html=fetch_html, check=lambda: None,
        )

        self.assertEqual(replay["source_precedence"], MANUAL_REVIEW_REQUIRED)
        self.assertEqual(replay["analysis"], SAFE_ANALYSIS)
        fetch_html.assert_not_called()

    def test_corrupt_persisted_source_precedence_rejects_replay(self):
        operation = self.make_operation()
        service_patch, _parser = self.with_analysis_service()
        with service_patch:
            handle_form_review(
                self.store, operation,
                fetch_html=Mock(return_value="<form>PRIVATE_CURRENT_ANSWER</form>"),
                check=lambda: None,
            )
        event = self.audit_events(operation["id"])[0]
        for corrupt in ("SYNTHETIC_INVALID_CODE", None, ["MANUAL_REVIEW_REQUIRED"]):
            with self.subTest(corrupt=corrupt):
                payload = dict(event["payload"])
                payload["source_precedence"] = corrupt
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.audit).where(
                        m.audit.c.id == event["id"],
                    ).values(payload=payload))
                fetch_html = Mock(
                    side_effect=AssertionError("corrupt receipt must not refetch"),
                )

                with self.assertRaises(FormReviewError) as raised:
                    handle_form_review(
                        self.store, operation, fetch_html=fetch_html, check=lambda: None,
                    )

                self.assertEqual(raised.exception.code, "FORM_REVIEW_ANALYSIS_INVALID")
                fetch_html.assert_not_called()

    def test_ocr_fallback_runs_only_when_eligible_and_persists_safe_review_only_record(self):
        from fixtures.form_scans import custom_rendered_form
        from services.applications import form_ocr
        from services.applications.form_source_precedence import OCR_FALLBACK_ELIGIBLE

        operation = self.make_operation(
            request_id="ocr-eligible", input_fingerprint="1" * 64,
        )
        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        service_patch, _parser = self.with_analysis_service(empty_analysis)
        image = custom_rendered_form()
        calls = []
        header = "\t".join(form_ocr._TSV_HEADER)
        tsv = (
            header + "\n"
            "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t96\tEmail\n"
            "5\t1\t1\t1\t1\t2\t0\t0\t1\t1\t95\taddress\n"
            "5\t1\t1\t1\t2\t1\t0\t0\t1\t1\t94\tapplicant@example.invalid\n"
        )

        def tool(executable, args, timeout, check=None):
            calls.append(args)
            Path(args[1] + ".tsv").write_text(tsv, encoding="utf-8")

        with (
            service_patch,
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch(
                "services.applications.form_ocr.shutil.which",
                side_effect=lambda name: "/fake/" + name,
            ),
            patch("services.applications.form_ocr._run_tool", side_effect=tool),
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            result = handle_form_review(
                self.store, operation,
                fetch_html=Mock(return_value="<form></form>"),
                check=lambda: None, ocr_image=image,
            )
            replay = handle_form_review(
                self.store, operation,
                fetch_html=Mock(side_effect=AssertionError("replay refetched")),
                check=lambda: None, ocr_image=image,
            )

        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["analysis"]["reason"], "OCR_FALLBACK_REVIEW_REQUIRED")
        self.assertEqual(result["source_precedence"], OCR_FALLBACK_ELIGIBLE)
        self.assertEqual(result["ocr"]["reason"], "OCR_TEXT_REVIEW_REQUIRED")
        self.assertTrue(result["ocr"]["invoked"])
        self.assertEqual(result["ocr"]["line_count"], 2)
        self.assertEqual(
            result["ocr"]["lines"][0],
            {"text": "Email address", "confidence": 95},
        )
        self.assertNotIn("applicant@example.invalid", json.dumps(result))
        self.assertEqual(replay, result)
        self.assertEqual(len(calls), 1)
        events = self.audit_events(operation["id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["ocr"], result["ocr"])
        serialized = json.dumps(events[0]["payload"])
        self.assertNotIn("applicant@example.invalid", serialized)
        self.assertNotIn("mjobs-form-ocr-", serialized)
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_structured_or_challenge_protected_forms_never_invoke_ocr_with_image(self):
        from fixtures.form_scans import custom_rendered_form
        from services.applications.form_source_precedence import (
            MANUAL_REVIEW_REQUIRED,
            SOURCE_DATA_AVAILABLE,
        )

        image = custom_rendered_form()
        forbidden = AssertionError("OCR must not run when structured sources exist")
        operation = self.make_operation(
            request_id="structured-with-image", input_fingerprint="2" * 64,
        )
        html = (
            "<form><label for='email'>Email</label>"
            "<input id='email' name='email' type='email'></form>"
        )
        with (
            patch("services.applications.form_ocr._run_tool", side_effect=forbidden),
            patch("subprocess.Popen", side_effect=forbidden),
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            result = handle_form_review(
                self.store, operation,
                fetch_html=Mock(return_value=html),
                check=lambda: None, ocr_image=image,
            )
        self.assertEqual(result["status"], "ANALYZED")
        self.assertEqual(result["source_precedence"], SOURCE_DATA_AVAILABLE)
        self.assertIsNone(result["ocr"])

        challenge_operation = self.make_operation(
            request_id="challenge-with-image", input_fingerprint="3" * 64,
        )
        challenge_html = (
            "<form><div class='cf-turnstile'>PRIVATE_CHALLENGE</div>"
            "<input id='email' name='email' type='email'></form>"
        )
        with (
            patch("services.applications.form_ocr._run_tool", side_effect=forbidden),
            patch("subprocess.Popen", side_effect=forbidden),
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            challenge = handle_form_review(
                self.store, challenge_operation,
                fetch_html=Mock(return_value=challenge_html),
                check=lambda: None, ocr_image=image,
            )
        self.assertEqual(challenge["status"], "REVIEW_REQUIRED")
        self.assertEqual(challenge["analysis"]["reason"], "CHALLENGE_PROTECTED")
        self.assertEqual(challenge["source_precedence"], MANUAL_REVIEW_REQUIRED)
        self.assertIsNone(challenge["ocr"])
        serialized = json.dumps(self.audit_events(challenge_operation["id"]))
        self.assertNotIn("PRIVATE_CHALLENGE", serialized)
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_unattested_ocr_capability_keeps_empty_form_in_manual_review(self):
        from fixtures.form_scans import custom_rendered_form
        from services.applications.form_source_precedence import MANUAL_REVIEW_REQUIRED

        operation = self.make_operation(
            request_id="capability-unavailable", input_fingerprint="9" * 64,
        )
        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        service_patch, _parser = self.with_analysis_service(empty_analysis)
        forbidden = AssertionError("OCR must not run without an attested capability")
        with (
            service_patch,
            patch("services.applications.form_ocr._run_tool", side_effect=forbidden),
            patch("services.applications.form_ocr.subprocess.Popen",
                  side_effect=forbidden),
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", False),
        ):
            result = handle_form_review(
                self.store, operation,
                fetch_html=Mock(return_value="<form></form>"),
                check=lambda: None, ocr_image=custom_rendered_form(),
            )
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["source_precedence"], MANUAL_REVIEW_REQUIRED)
        self.assertEqual(result["analysis"], {
            "status": "REVIEW_REQUIRED",
            "reason": "NO_STRUCTURED_FORM_FIELDS",
            "fields": [],
        })
        self.assertIsNone(result["ocr"])
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_ocr_missing_backend_and_tool_timeout_stay_review_only_and_replay(self):
        from fixtures.form_scans import custom_rendered_form
        from services.applications.form_source_precedence import OCR_FALLBACK_ELIGIBLE

        image = custom_rendered_form()
        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        missing_operation = self.make_operation(
            request_id="backend-missing", input_fingerprint="4" * 64,
        )
        missing_patch, _parser = self.with_analysis_service(empty_analysis)
        with (
            missing_patch,
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch("services.applications.form_ocr.shutil.which", return_value=None),
            patch(
                "services.applications.form_ocr.subprocess.Popen",
                side_effect=AssertionError("missing backend must not launch"),
            ),
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            missing = handle_form_review(
                self.store, missing_operation,
                fetch_html=Mock(return_value="<form></form>"),
                check=lambda: None, ocr_image=image,
            )
            missing_replay = handle_form_review(
                self.store, missing_operation,
                fetch_html=Mock(side_effect=AssertionError("replay refetched")),
                check=lambda: None,
            )
        self.assertEqual(missing["status"], "REVIEW_REQUIRED")
        self.assertEqual(missing["analysis"]["reason"], "OCR_FALLBACK_REVIEW_REQUIRED")
        self.assertEqual(missing["source_precedence"], OCR_FALLBACK_ELIGIBLE)
        self.assertEqual(missing["ocr"]["reason"], "OCR_BACKEND_UNAVAILABLE")
        self.assertFalse(missing["ocr"]["invoked"])
        self.assertEqual(missing_replay, missing)

        timeout_operation = self.make_operation(
            request_id="ocr-timeout", input_fingerprint="5" * 64,
        )
        timeout_patch, _parser = self.with_analysis_service(empty_analysis)
        with (
            timeout_patch,
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch(
                "services.applications.form_ocr.shutil.which",
                side_effect=lambda name: "/fake/" + name,
            ),
            patch(
                "services.applications.form_ocr._run_tool",
                side_effect=subprocess.TimeoutExpired("tesseract", 1),
            ),
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            timed = handle_form_review(
                self.store, timeout_operation,
                fetch_html=Mock(return_value="<form></form>"),
                check=lambda: None, ocr_image=image,
            )
            timed_replay = handle_form_review(
                self.store, timeout_operation,
                fetch_html=Mock(side_effect=AssertionError("replay refetched")),
                check=lambda: None,
            )
        self.assertEqual(timed["status"], "REVIEW_REQUIRED")
        self.assertEqual(timed["analysis"]["reason"], "OCR_FALLBACK_REVIEW_REQUIRED")
        self.assertEqual(timed["ocr"]["reason"], "OCR_TOOL_TIMEOUT")
        self.assertTrue(timed["ocr"]["invoked"])
        self.assertEqual(timed_replay, timed)
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_legacy_ocr_receipt_replays_none_and_corrupt_ocr_is_rejected(self):
        operation = self.make_operation(
            request_id="legacy-ocr", input_fingerprint="6" * 64,
        )
        service_patch, _parser = self.with_analysis_service()
        with service_patch:
            handle_form_review(
                self.store, operation,
                fetch_html=Mock(return_value="<form>PRIVATE_CURRENT_ANSWER</form>"),
                check=lambda: None,
            )
        event = self.audit_events(operation["id"])[0]
        original = event["payload"]
        payload = dict(original)
        payload.pop("ocr", None)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == event["id"],
            ).values(payload=payload))
        fetch_html = Mock(side_effect=AssertionError("legacy replay refetched"))
        replay = handle_form_review(
            self.store, operation, fetch_html=fetch_html, check=lambda: None,
        )
        self.assertIsNone(replay["ocr"])
        fetch_html.assert_not_called()

        for corrupt in ("SYNTHETIC_INVALID", 7, {"status": "REVIEW_REQUIRED"}):
            with self.subTest(corrupt=corrupt):
                corrupt_payload = dict(original)
                corrupt_payload["ocr"] = corrupt
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.audit).where(
                        m.audit.c.id == event["id"],
                    ).values(payload=corrupt_payload))
                corrupt_fetch = Mock(
                    side_effect=AssertionError("corrupt receipt must not refetch"),
                )
                with self.assertRaises(FormReviewError) as raised:
                    handle_form_review(
                        self.store, operation,
                        fetch_html=corrupt_fetch, check=lambda: None,
                    )
                self.assertEqual(
                    raised.exception.code, "FORM_REVIEW_ANALYSIS_INVALID",
                )
                corrupt_fetch.assert_not_called()

    def test_worker_ocr_cleanup_unproved_fails_closed_without_audit(self):
        from fixtures.form_scans import custom_rendered_form
        from services.applications import form_ocr

        operation = self.make_operation(
            request_id="ocr-cleanup", input_fingerprint="7" * 64,
        )
        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        service_patch, _parser = self.with_analysis_service(empty_analysis)
        with (
            service_patch,
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch(
                "services.applications.form_ocr.shutil.which",
                side_effect=lambda name: "/fake/" + name,
            ),
            patch(
                "services.applications.form_ocr._run_tool",
                side_effect=form_ocr.FormOcrProcessCleanupUnproved(),
            ),
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            with self.assertRaises(FormReviewError) as raised:
                handle_form_review(
                    self.store, operation,
                    fetch_html=Mock(return_value="<form></form>"),
                    check=lambda: None, ocr_image=custom_rendered_form(),
                )
        self.assertEqual(
            raised.exception.code, "FORM_REVIEW_PROCESS_CLEANUP_UNPROVED",
        )
        self.assertEqual(self.audit_events(operation["id"]), [])
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_worker_cancellation_after_ocr_prevents_audit_persistence(self):
        from fixtures.form_scans import custom_rendered_form
        from services.applications import form_ocr
        from workers.operations import OperationCancelled

        operation = self.make_operation(
            request_id="ocr-cancelled", input_fingerprint="8" * 64,
        )
        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        service_patch, _parser = self.with_analysis_service(empty_analysis)
        header = "\t".join(form_ocr._TSV_HEADER)
        tsv = header + "\n5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t96\tEmail\n"
        tool_calls = []
        checks = []

        def tool(executable, args, timeout, check=None):
            tool_calls.append(args)
            Path(args[1] + ".tsv").write_text(tsv, encoding="utf-8")
            if check is not None:
                check()

        def check():
            checks.append(True)
            if len(checks) == 6:
                raise OperationCancelled("synthetic cancellation")

        with (
            service_patch,
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch(
                "services.applications.form_ocr.shutil.which",
                side_effect=lambda name: "/fake/" + name,
            ),
            patch("services.applications.form_ocr._run_tool", side_effect=tool),
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            with self.assertRaises(OperationCancelled):
                handle_form_review(
                    self.store, operation,
                    fetch_html=Mock(return_value="<form></form>"),
                    check=check, ocr_image=custom_rendered_form(),
                )
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(self.audit_events(operation["id"]), [])
        self.assertEqual(self.store.count("application_attempts"), 0)
        self.assertTrue(form_ocr._SLOT.acquire(blocking=False))
        form_ocr._SLOT.release()

    def test_worker_persists_control_character_ocr_text_cleanly_and_replays_saved_receipt(self):
        from fixtures.form_scans import custom_rendered_form
        from services.applications.form_source_precedence import OCR_FALLBACK_ELIGIBLE
        from workers.application_form_review import form_review_saved

        operation = self.make_operation(
            request_id="ocr-control-chars", input_fingerprint="cd" * 32,
        )
        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        service_patch, _parser = self.with_analysis_service(empty_analysis)
        header = "\t".join(form_ocr._TSV_HEADER)
        tsv = (
            header + "\n"
            "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t96\tEmail\x01\n"
            "5\t1\t1\t1\t1\t2\t0\t0\t1\t1\t95\taddress\x7f\n"
        )

        def tool(executable, args, timeout, check=None):
            Path(args[1] + ".tsv").write_text(tsv, encoding="utf-8")

        with (
            service_patch,
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch(
                "services.applications.form_ocr.shutil.which",
                side_effect=lambda name: "/fake/" + name,
            ),
            patch("services.applications.form_ocr._run_tool", side_effect=tool),
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            result = handle_form_review(
                self.store, operation,
                fetch_html=Mock(return_value="<form></form>"),
                check=lambda: None, ocr_image=custom_rendered_form(),
            )
            replay = handle_form_review(
                self.store, operation,
                fetch_html=Mock(side_effect=AssertionError("replay refetched")),
                check=lambda: None,
            )
            with self.store.engine.connect() as connection:
                saved = form_review_saved(connection, operation)

        self.assertEqual(result["source_precedence"], OCR_FALLBACK_ELIGIBLE)
        self.assertEqual(
            result["ocr"]["lines"],
            [{"text": "Email address", "confidence": 95}],
        )
        self.assertEqual(form_ocr.validate_form_ocr_result(result["ocr"]), result["ocr"])
        self.assertEqual(replay, result)
        self.assertTrue(saved)
        self.assertEqual(
            self.audit_events(operation["id"])[0]["payload"]["ocr"],
            result["ocr"],
        )
        self.assertNotIn("\x01", json.dumps(result))
        self.assertNotIn("\x7f", json.dumps(result))
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_worker_validates_ocr_record_before_persisting(self):
        from fixtures.form_scans import custom_rendered_form

        operation = self.make_operation(
            request_id="ocr-invalid-before-persist",
            input_fingerprint="ef" * 32,
        )
        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        service_patch, _parser = self.with_analysis_service(empty_analysis)
        corrupt = form_ocr._result(
            reason="OCR_TEXT_REVIEW_REQUIRED",
            source_precedence="OCR_FALLBACK_ELIGIBLE",
            invoked=True,
            input_sha256="a" * 64,
            image_width=120,
            image_height=80,
            lines=[{"text": " Email", "confidence": 95}],
            word_count=1,
            confidence_min=95,
            confidence_mean=95,
        )
        with (
            service_patch,
            patch(
                "workers.application_form_review.execute_form_ocr",
                return_value=corrupt,
            ),
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            with self.assertRaises(FormReviewError) as raised:
                handle_form_review(
                    self.store, operation,
                    fetch_html=Mock(return_value="<form></form>"),
                    check=lambda: None, ocr_image=custom_rendered_form(),
                )
        self.assertEqual(raised.exception.code, "FORM_REVIEW_ANALYSIS_INVALID")
        self.assertEqual(self.audit_events(operation["id"]), [])
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_worker_propagates_ocr_control_timeouts_and_dry_run_errors_without_audit(self):
        from fixtures.form_scans import custom_rendered_form
        from services.applications.controlled_dry_run import ControlledDryRunError
        from workers.operations import OperationTimedOut

        for index, error in enumerate((
            OperationTimedOut("OPERATION_TIMEOUT"),
            ControlledDryRunError("APPLICATION_AUTOMATION_PAUSED"),
        )):
            with self.subTest(error=type(error).__name__):
                operation = self.make_operation(
                    request_id=f"ocr-control-{index}",
                    input_fingerprint=str(index + 1) * 64,
                )
                empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
                service_patch, _parser = self.with_analysis_service(empty_analysis)
                with (
                    service_patch,
                    patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
                    patch(
                        "services.applications.form_ocr.shutil.which",
                        side_effect=lambda name: "/fake/" + name,
                    ),
                    patch(
                        "services.applications.form_ocr._run_tool",
                        side_effect=error,
                    ),
                    patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
                    patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
                    patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
                ):
                    with self.assertRaises(type(error)) as raised:
                        handle_form_review(
                            self.store, operation,
                            fetch_html=Mock(return_value="<form></form>"),
                            check=lambda: None,
                            ocr_image=custom_rendered_form(),
                        )
                self.assertIs(raised.exception, error)
                self.assertEqual(self.audit_events(operation["id"]), [])
                self.assertEqual(self.store.count("application_attempts"), 0)
                self.assertTrue(form_ocr._SLOT.acquire(blocking=False))
                form_ocr._SLOT.release()

    def test_rendered_observer_uses_real_dom_ax_availability_and_bounded_screenshot(self):
        from fixtures.form_scans import custom_rendered_form
        from services.applications import form_ocr
        from services.applications.form_rendered_observer import (
            AVAILABLE_ABSENT,
            AVAILABLE_USABLE,
            STATUS_OBSERVED,
            STATUS_UNCERTAIN,
            RenderedFormObservation,
        )
        from services.applications.form_source_precedence import (
            MANUAL_REVIEW_REQUIRED,
            OCR_FALLBACK_ELIGIBLE,
            SOURCE_DATA_AVAILABLE,
        )

        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        image = custom_rendered_form(width=320, height=180)
        header = "\t".join(form_ocr._TSV_HEADER)
        tsv = header + "\n5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t96\tEmail\n"

        # 1. DOM usable -> SOURCE_DATA_AVAILABLE, zero OCR, still REVIEW_REQUIRED.
        op_dom = self.make_operation(request_id="obs-dom", input_fingerprint="a1" * 32)
        dom_obs = RenderedFormObservation(
            dom_available=AVAILABLE_USABLE,
            accessibility_available=AVAILABLE_ABSENT,
            screenshot_png=None,
            status=STATUS_OBSERVED,
            reason="OBSERVED_SOURCE_DATA_AVAILABLE",
        )
        patch_dom, _ = self.with_analysis_service(empty_analysis)
        observer_dom = Mock(return_value=dom_obs)
        forbidden = AssertionError("OCR must not run when rendered DOM/AX is usable")
        with (
            patch_dom,
            patch("services.applications.form_ocr._run_tool", side_effect=forbidden),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            res_dom = handle_form_review(
                self.store, op_dom, fetch_html=Mock(return_value="<form></form>"),
                check=lambda: None, observe_rendered_form=observer_dom,
            )
        observer_dom.assert_called_once()
        self.assertTrue(observer_dom.call_args.kwargs["capture_screenshot"])
        self.assertEqual(res_dom["status"], "REVIEW_REQUIRED")
        self.assertEqual(res_dom["source_precedence"], SOURCE_DATA_AVAILABLE)
        self.assertIsNone(res_dom["ocr"])

        # 2. AX usable -> SOURCE_DATA_AVAILABLE, zero OCR, still REVIEW_REQUIRED.
        op_ax = self.make_operation(request_id="obs-ax", input_fingerprint="a2" * 32)
        ax_obs = RenderedFormObservation(
            dom_available=AVAILABLE_ABSENT,
            accessibility_available=AVAILABLE_USABLE,
            screenshot_png=None,
            status=STATUS_OBSERVED,
            reason="OBSERVED_SOURCE_DATA_AVAILABLE",
        )
        patch_ax, _ = self.with_analysis_service(empty_analysis)
        with (
            patch_ax,
            patch("services.applications.form_ocr._run_tool", side_effect=forbidden),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            res_ax = handle_form_review(
                self.store, op_ax, fetch_html=Mock(return_value="<form></form>"),
                check=lambda: None, observe_rendered_form=Mock(return_value=ax_obs),
            )
        self.assertEqual(res_ax["status"], "REVIEW_REQUIRED")
        self.assertEqual(res_ax["source_precedence"], SOURCE_DATA_AVAILABLE)
        self.assertIsNone(res_ax["ocr"])

        # 3. Both ABSENT + bounded screenshot + capability True -> OCR fallback review-only.
        op_ocr = self.make_operation(request_id="obs-ocr", input_fingerprint="a3" * 32)
        absent_obs = RenderedFormObservation(
            dom_available=AVAILABLE_ABSENT,
            accessibility_available=AVAILABLE_ABSENT,
            screenshot_png=image,
            status=STATUS_OBSERVED,
            reason="OBSERVED_STRUCTURED_SOURCES_ABSENT",
        )
        calls = []

        def tool(executable, args, timeout, check=None):
            calls.append(args)
            Path(args[1] + ".tsv").write_text(tsv, encoding="utf-8")

        patch_ocr, _ = self.with_analysis_service(empty_analysis)
        with (
            patch_ocr,
            patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True),
            patch("services.applications.form_ocr.shutil.which", side_effect=lambda name: "/fake/" + name),
            patch("services.applications.form_ocr._run_tool", side_effect=tool),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            res_ocr = handle_form_review(
                self.store, op_ocr, fetch_html=Mock(return_value="<form></form>"),
                check=lambda: None, observe_rendered_form=Mock(return_value=absent_obs),
            )
            replay_ocr = handle_form_review(
                self.store, op_ocr,
                fetch_html=Mock(side_effect=AssertionError("replay refetched")),
                check=lambda: None,
                observe_rendered_form=Mock(side_effect=AssertionError("replay re-observed")),
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(res_ocr["status"], "REVIEW_REQUIRED")
        self.assertEqual(res_ocr["analysis"]["reason"], "OCR_FALLBACK_REVIEW_REQUIRED")
        self.assertEqual(res_ocr["source_precedence"], OCR_FALLBACK_ELIGIBLE)
        self.assertTrue(res_ocr["ocr"]["invoked"])
        self.assertEqual(replay_ocr, res_ocr)

        # 4. Uncertain / invalid / crashing observer -> MANUAL_REVIEW_REQUIRED, zero OCR.
        for idx, observer_fn in enumerate((
            Mock(return_value=RenderedFormObservation(
                dom_available=None, accessibility_available=None, screenshot_png=None,
                status=STATUS_UNCERTAIN, reason="OBSERVER_SCRIPT_PRESENT",
            )),
            Mock(return_value=RenderedFormObservation(
                dom_available=AVAILABLE_USABLE, accessibility_available=AVAILABLE_ABSENT,
                screenshot_png=image, status=STATUS_OBSERVED, reason="BAD_CONTRADICTION",
            )),
            Mock(side_effect=RuntimeError("synthetic browser failure")),
        )):
            with self.subTest(case=idx):
                op_hold = self.make_operation(
                    request_id=f"obs-hold-{idx}",
                    input_fingerprint=f"b{idx}" * 32,
                )
                patch_hold, _ = self.with_analysis_service(empty_analysis)
                with (
                    patch_hold,
                    patch("services.applications.form_ocr._run_tool", side_effect=forbidden),
                    patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
                ):
                    res_hold = handle_form_review(
                        self.store, op_hold, fetch_html=Mock(return_value="<form></form>"),
                        check=lambda: None, observe_rendered_form=observer_fn,
                    )
                self.assertEqual(res_hold["status"], "REVIEW_REQUIRED")
                self.assertEqual(res_hold["source_precedence"], MANUAL_REVIEW_REQUIRED)
                self.assertIsNone(res_hold["ocr"])

        # 5. Structured metadata or challenge-blocked analysis never invokes observer.
        op_meta = self.make_operation(request_id="obs-skip-meta", input_fingerprint="c1" * 32)
        never_called = Mock(side_effect=AssertionError("observer must not run"))
        handle_form_review(
            self.store, op_meta,
            fetch_html=Mock(return_value="<form><input id='email' name='email' type='email'></form>"),
            check=lambda: None, observe_rendered_form=never_called,
        )
        never_called.assert_not_called()

        op_chal = self.make_operation(request_id="obs-skip-chal", input_fingerprint="c2" * 32)
        handle_form_review(
            self.store, op_chal,
            fetch_html=Mock(return_value="<form><div class='cf-turnstile'></div></form>"),
            check=lambda: None, observe_rendered_form=never_called,
        )
        never_called.assert_not_called()

        # 6. Disabled OCR capability disables screenshot capture.
        op_nocap = self.make_operation(request_id="obs-nocap", input_fingerprint="c3" * 32)
        observer_nocap = Mock(return_value=RenderedFormObservation(
            dom_available=AVAILABLE_ABSENT, accessibility_available=AVAILABLE_ABSENT,
            screenshot_png=None, status=STATUS_OBSERVED,
            reason="OBSERVED_STRUCTURED_SOURCES_ABSENT",
        ))
        patch_nocap, _ = self.with_analysis_service(empty_analysis)
        with (
            patch_nocap,
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", False),
        ):
            res_nocap = handle_form_review(
                self.store, op_nocap, fetch_html=Mock(return_value="<form></form>"),
                check=lambda: None, observe_rendered_form=observer_nocap,
            )
        self.assertFalse(observer_nocap.call_args.kwargs["capture_screenshot"])
        self.assertEqual(res_nocap["source_precedence"], MANUAL_REVIEW_REQUIRED)
        self.assertIsNone(res_nocap["ocr"])

        # 7. Cancellation propagates from observer with zero audit.
        op_cancel = self.make_operation(request_id="obs-cancel", input_fingerprint="c4" * 32)
        patch_cancel, _ = self.with_analysis_service(empty_analysis)
        with (
            patch_cancel,
            self.assertRaises(OperationCancelled),
        ):
            handle_form_review(
                self.store, op_cancel, fetch_html=Mock(return_value="<form></form>"),
                check=lambda: None,
                observe_rendered_form=Mock(side_effect=OperationCancelled("cancelled")),
            )
        self.assertEqual(self.audit_events(op_cancel["id"]), [])
        self.assertEqual(self.store.count("application_attempts"), 0)

    @unittest.skipUnless(
        form_ocr.local_form_ocr_capability(),
        "Local Tesseract is only available in the supported Linux image",
    )
    def test_real_local_tesseract_worker_path_persists_review_only_ocr_record(self):
        from fixtures.form_scans import custom_rendered_form
        from services.applications.form_source_precedence import OCR_FALLBACK_ELIGIBLE

        operation = self.make_operation(
            request_id="real-tesseract", input_fingerprint="ab" * 32,
        )
        empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
        service_patch, _parser = self.with_analysis_service(empty_analysis)
        image = custom_rendered_form()
        with (
            service_patch,
            patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT"),
            patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True),
        ):
            result = handle_form_review(
                self.store, operation,
                fetch_html=Mock(return_value="<form></form>"),
                check=lambda: None, ocr_image=image,
            )
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["analysis"]["reason"], "OCR_FALLBACK_REVIEW_REQUIRED")
        self.assertEqual(result["source_precedence"], OCR_FALLBACK_ELIGIBLE)
        self.assertTrue(result["ocr"]["invoked"])
        self.assertEqual(result["ocr"]["reason"], "OCR_TEXT_REVIEW_REQUIRED")
        text = " ".join(line["text"] for line in result["ocr"]["lines"]).casefold()
        for label in ("application form", "email address", "full name", "portfolio link"):
            self.assertIn(label, text)
        self.assertGreaterEqual(
            result["ocr"]["confidence_min"], form_ocr.OCR_MIN_CONFIDENCE,
        )
        self.assertEqual(
            self.audit_events(operation["id"])[0]["payload"]["ocr"],
            result["ocr"],
        )
        self.assertEqual(self.store.count("application_attempts"), 0)
        replay = handle_form_review(
            self.store, operation,
            fetch_html=Mock(side_effect=AssertionError("replay refetched")),
            check=lambda: None,
        )
        self.assertEqual(replay, result)


if __name__ == "__main__":
    unittest.main()
