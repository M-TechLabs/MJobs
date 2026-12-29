"""MJ-REQ-140: failed admission checks have no submission side effects."""

from datetime import timedelta
import unittest
from unittest.mock import patch

from sqlalchemy import func, select, update

from packages.domain.safety import Policy
from packages.persistence import models as m
from packages.persistence.application_automation_modes import set_application_automation_mode
from packages.persistence.store import identity
from services.applications.adapter_confidence import REASON_VERIFIED
from services.applications.auto_submit_facts import build_auto_submit_facts, record_captcha_observation
from services.applications.submission_admission import (
    authorize_submission,
    grant_live_submission_intent,
)
from services.documents.generate import prepare
from tests.integration import test_live_submission_intent_admission as fixture_support
from tests.integration.test_source_policy_gate_consumers_126 import _RealAdmissionFixture


class SavedAutoSubmitConfidenceTests(unittest.TestCase):
    def test_provider_permission_cannot_override_the_verified_adapter_ceiling(self):
        # Synthetic admission only. The fixture rejects every route probe and
        # has no transport for submitting an application.
        for permitted in (False, True):
            with self.subTest(source_permitted=permitted):
                fixture = _RealAdmissionFixture(self, {
                    "automation_switches": {"auto_submit_enabled": True},
                    "source_submission_policy": {
                        "sources": {"greenhouse": {"autofill": True, "autosubmit": permitted}},
                        "unknown": {"autofill": False, "autosubmit": False},
                    },
                }, provider="greenhouse")
                store, app_id = fixture.store, fixture.application_id
                with patch("packages.persistence.application_automation_modes.configured_submission_policy",
                           return_value=fixture.policy):
                    set_application_automation_mode(
                        store, "fixture", app_id, mode="AUTO_SUBMIT", expected_revision=0,
                        request_id="saved-auto-submit")
                record_captcha_observation(store, "fixture", app_id, detected=False)
                with store.engine.begin() as connection:
                    connection.execute(update(m.matches).where(
                        m.matches.c.job_id == fixture.application["job_id"],
                    ).values(score=92))
                    facts, basis = build_auto_submit_facts(
                        connection, fixture.application, external_submissions_enabled=True)
                self.assertEqual(basis["application_adapter_confidence"], REASON_VERIFIED)
                self.assertEqual(facts["application_adapter_confidence"], 80)
                self.assertIs(facts["source_autosubmit_enabled"], permitted)
                with patch("services.applications.submission_admission._utc_now",
                           return_value=fixture.now):
                    decision = authorize_submission(
                        store, app_id, facts["application_adapter_confidence"], fixture.policy,
                        intent_receipt_id=fixture.receipt_id)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.reasons, (
                    "AUTO_SUBMIT_RULE_DENIED",
                    "AUTO_SUBMIT_RULE_application_adapter_confidence_RULE_FAILED",
                ) if permitted else ("SOURCE_AUTOSUBMIT_DISABLED",))
                self.assertEqual(fixture.consumption_count(), 0)
                self.assertEqual(fixture.application_state(), "READY_TO_SUBMIT")
                fixture.route_probe.assert_not_called()


class MJReq140SubmissionAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture_support.LiveSubmissionIntentAdmissionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def counters(self):
        with self.fixture.store.engine.connect() as connection:
            return (
                connection.execute(select(func.count()).select_from(m.attempts)).scalar_one(),
                connection.execute(select(func.count()).select_from(m.operations)).scalar_one(),
                connection.execute(select(func.count()).select_from(m.audit).where(
                    m.audit.c.action == "SUBMITTING")).scalar_one(),
                self.fixture.consumption_count(),
            )

    def test_independent_failures_leave_attempt_and_effect_counters_unchanged(self):
        fixture = self.fixture
        cases = (
            ("low_adapter_confidence", 0, True,
             "CONFIDENCE_BELOW_THRESHOLD", True),
            ("source_policy_denied", 100, False, "SOURCE_POLICY_BLOCKED", True),
            ("missing_intent", 100, True, "DURABLE_JOB_INTENT_REQUIRED", False),
        )
        initial = self.counters()

        for name, confidence, source_allowed, reason, grant in cases:
            with self.subTest(gate=name):
                receipt = f"mj-req-140-{name}"
                if grant:
                    fixture.grant(receipt_id=receipt, source_allowed=source_allowed)
                before = self.counters()
                with patch(
                    "services.applications.submission_admission._utc_now",
                    return_value=fixture.now,
                ):
                    decision = authorize_submission(
                        fixture.store, fixture.application_id, confidence=confidence,
                        policy=fixture.policy, intent_receipt_id=receipt,
                    )
                self.assertFalse(decision.allowed, decision.reasons)
                self.assertIn(reason, decision.reasons)
                self.assertEqual(self.counters(), before)
                self.assertEqual(fixture.store.application(fixture.application_id)["state"],
                                 "READY_TO_SUBMIT")

        self.assertEqual(self.counters()[:3], initial[:3])
        fixture.route_probe.assert_not_called()

    def test_configured_confidence_threshold_refuses_below_and_admits_equality(self):
        fixture = self.fixture
        fixture.grant(receipt_id="mj-req-140-configured-threshold")
        policy = Policy(
            external_submissions_enabled=True, minimum_match=0,
            minimum_confidence=96, company_limit=100,
            hourly_limit=100, daily_limit=100,
        )

        with patch(
                "services.applications.submission_admission._utc_now",
                return_value=fixture.now):
            denied = authorize_submission(
                fixture.store, fixture.application_id, confidence=95,
                policy=policy, intent_receipt_id="mj-req-140-configured-threshold",
            )
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reasons, ("CONFIDENCE_BELOW_THRESHOLD",))
        self.assertEqual(
            fixture.store.application(fixture.application_id)["state"],
            "READY_TO_SUBMIT",
        )
        self.assertEqual(fixture.consumption_count(), 0)

        with patch(
                "services.applications.submission_admission._utc_now",
                return_value=fixture.now):
            admitted = authorize_submission(
                fixture.store, fixture.application_id, confidence=96,
                policy=policy, intent_receipt_id="mj-req-140-configured-threshold",
            )
        self.assertTrue(admitted.allowed, admitted.reasons)
        self.assertEqual(
            fixture.store.application(fixture.application_id)["state"],
            "SUBMITTING",
        )
        self.assertEqual(fixture.consumption_count(), 1)
        fixture.route_probe.assert_not_called()

    def test_duplicate_canonical_job_route_identity_cannot_authorize_second_submission(self):
        fixture = self.fixture
        application = fixture.store.application(fixture.application_id)
        with fixture.store.engine.begin() as connection:
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == application["job_id"])).mappings().one())
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"])).mappings().one())
            match = dict(connection.execute(select(m.matches).where(
                m.matches.c.job_id == application["job_id"],
                m.matches.c.profile_id == application["profile_id"],
                m.matches.c.profile_version == application["profile_version"],
            )).mappings().one())
            duplicate_job_id = "mj-req-140-duplicate-job"
            duplicate_route_id = "mj-req-140-duplicate-route"
            connection.execute(m.jobs.insert().values({**job, "id": duplicate_job_id}))
            connection.execute(m.routes.insert().values({
                **route,
                "id": duplicate_route_id,
                "job_id": duplicate_job_id,
                # Different labels still canonicalize to the same employer
                # requisition route identity for this company.
                "provider": "company",
                "tenant": "duplicate-alias",
            }))
            connection.execute(m.matches.insert().values({
                **match,
                "id": identity("mj-req-140-duplicate-match", duplicate_job_id),
                "job_id": duplicate_job_id,
            }))
        duplicate_application_id = prepare(
            fixture.store, duplicate_job_id, application["profile_id"], fixture.root)
        with fixture.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == duplicate_application_id,
            ).values(target="REAL"))
            duplicate_application = dict(connection.execute(select(m.applications).where(
                m.applications.c.id == duplicate_application_id)).mappings().one())
            fixture.store._audit(
                connection, duplicate_application_id, "APPLICATION_QUESTION_PREFLIGHT", {
                    "result": "PASS",
                    "reason": None,
                    "observed_at": "2026-10-29T05:59:00+00:00",
                    "profile_version": duplicate_application["profile_version"],
                    "document_version": duplicate_application["document_version"],
                    "route_id": duplicate_application["route_id"],
                    "missing": [],
                    "answer_review": [],
                })
        fixture.store.transition(duplicate_application_id, ["PREPARED"], "FILLING")
        fixture.store.transition(duplicate_application_id, ["FILLING"], "READY_TO_SUBMIT")

        policy = Policy(
            external_submissions_enabled=True, company_limit=100,
            hourly_limit=100, daily_limit=100,
        )
        fixture.grant(receipt_id="mj-req-140-duplicate-first")
        first = fixture.authorize(receipt_id="mj-req-140-duplicate-first", policy=policy)
        self.assertTrue(first.allowed, first.reasons)
        fixture.grant(
            receipt_id="mj-req-140-duplicate-second",
            application_id=duplicate_application_id,
        )
        with patch(
                "services.applications.submission_admission._utc_now",
                return_value=fixture.now):
            second = authorize_submission(
                fixture.store, duplicate_application_id, confidence=100,
                policy=policy, intent_receipt_id="mj-req-140-duplicate-second",
            )

        self.assertFalse(second.allowed)
        self.assertEqual(second.reasons, ("DUPLICATE_APPLICATION",))
        self.assertEqual(
            fixture.store.application(duplicate_application_id)["state"],
            "READY_TO_SUBMIT",
        )
        self.assertEqual(fixture.consumption_count(), 1)
        fixture.route_probe.assert_not_called()

    def test_duplicate_verified_employer_route_aliases_cannot_authorize_second_submission(self):
        fixture = self.fixture
        application = fixture.store.application(fixture.application_id)
        with fixture.store.engine.begin() as connection:
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == application["job_id"])).mappings().one())
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"])).mappings().one())
            match = dict(connection.execute(select(m.matches).where(
                m.matches.c.job_id == application["job_id"],
                m.matches.c.profile_id == application["profile_id"],
                m.matches.c.profile_version == application["profile_version"],
            )).mappings().one())
            duplicate_job_id = "mj-req-140-employer-duplicate-job"
            duplicate_route_id = "mj-req-140-employer-duplicate-route"
            connection.execute(m.jobs.insert().values({
                **job, "id": duplicate_job_id,
            }))
            connection.execute(m.routes.insert().values({
                **route,
                "id": duplicate_route_id,
                "job_id": duplicate_job_id,
                # Different stored opaque requisition and tracking spelling
                # still resolve to the same canonical verified employer URL.
                "provider": "employer",
                "tenant": "",
                "requisition": "opaque-employer-alias-140",
                "url": route["url"].rstrip("/") + "/?utm_source=duplicate",
            }))
            connection.execute(m.matches.insert().values({
                **match,
                "id": identity(
                    "mj-req-140-employer-duplicate-match", duplicate_job_id,
                ),
                "job_id": duplicate_job_id,
            }))
        duplicate_application_id = prepare(
            fixture.store, duplicate_job_id, application["profile_id"],
            fixture.root,
        )
        with fixture.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == duplicate_application_id,
            ).values(target="REAL"))
            duplicate_application = dict(connection.execute(select(m.applications).where(
                m.applications.c.id == duplicate_application_id,
            )).mappings().one())
            fixture.store._audit(
                connection, duplicate_application_id, "APPLICATION_QUESTION_PREFLIGHT", {
                    "result": "PASS",
                    "reason": None,
                    "observed_at": "2026-10-29T05:59:00+00:00",
                    "profile_version": duplicate_application["profile_version"],
                    "document_version": duplicate_application["document_version"],
                    "route_id": duplicate_application["route_id"],
                    "missing": [],
                    "answer_review": [],
                })
        fixture.store.transition(
            duplicate_application_id, ["PREPARED"], "FILLING",
        )
        fixture.store.transition(
            duplicate_application_id, ["FILLING"], "READY_TO_SUBMIT",
        )

        policy = Policy(
            external_submissions_enabled=True, company_limit=100,
            hourly_limit=100, daily_limit=100,
        )
        fixture.grant(receipt_id="mj-req-140-employer-duplicate-first")
        first = fixture.authorize(
            receipt_id="mj-req-140-employer-duplicate-first", policy=policy,
        )
        self.assertTrue(first.allowed, first.reasons)
        fixture.grant(
            receipt_id="mj-req-140-employer-duplicate-second",
            application_id=duplicate_application_id,
        )
        with patch(
                "services.applications.submission_admission._utc_now",
                return_value=fixture.now):
            second = authorize_submission(
                fixture.store, duplicate_application_id, confidence=100,
                policy=policy,
                intent_receipt_id="mj-req-140-employer-duplicate-second",
            )

        self.assertFalse(second.allowed)
        self.assertEqual(second.reasons, ("DUPLICATE_APPLICATION",))
        self.assertEqual(
            fixture.store.application(duplicate_application_id)["state"],
            "READY_TO_SUBMIT",
        )
        self.assertEqual(fixture.consumption_count(), 1)
        fixture.route_probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
