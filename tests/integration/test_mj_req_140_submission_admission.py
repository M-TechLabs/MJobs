"""MJ-REQ-140: failed admission checks have no submission side effects."""

from datetime import timedelta
import unittest
from unittest.mock import patch

from sqlalchemy import func, select

from packages.persistence import models as m
from services.applications.submission_admission import authorize_submission
from tests.integration import test_live_submission_intent_admission as fixture_support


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


if __name__ == "__main__":
    unittest.main()
