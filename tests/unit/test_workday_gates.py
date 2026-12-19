"""Pure Workday authentication and answer gate classification tests."""
import unittest

from services.applications.adapters.workday_gates import (
    classify_workday_gate,
    evaluate_workday_gate,
)


class WorkdayGateTests(unittest.TestCase):
    def test_authentication_required_holds_without_resume(self):
        self.assertEqual(
            classify_workday_gate(authentication_required=True),
            {"status": "AUTHENTICATION_REQUIRED", "reason": "USER_AUTHENTICATION_REQUIRED"},
        )

    def test_user_completed_authentication_resumes_only_after_auth_gate_clears(self):
        resumed = classify_workday_gate(
            authentication_was_required=True,
            user_completed_authentication=True,
            answer_known=True,
        )
        still_required = classify_workday_gate(
            authentication_required=True,
            authentication_was_required=True,
            user_completed_authentication=True,
            answer_known=True,
        )
        unsolicited = classify_workday_gate(
            user_completed_authentication=True,
            answer_known=True,
        )

        self.assertEqual(resumed, {"status": "SESSION_RESUMED", "reason": "USER_AUTHENTICATION_COMPLETED"})
        self.assertEqual(still_required["status"], "AUTHENTICATION_REQUIRED")
        self.assertEqual(unsolicited["status"], "READY_FOR_REVIEW")
        self.assertEqual(
            classify_workday_gate(authentication_was_required=True, answer_known=True),
            {"status": "HUMAN_REVIEW_REQUIRED", "reason": "USER_RESUME_UNCONFIRMED"},
        )

    def test_unknown_or_sensitive_answers_require_human_review(self):
        for args, reason in (
            ({"answer_known": False}, "UNKNOWN_ANSWER"),
            ({"answer_known": True, "sensitive": True}, "SENSITIVE_ANSWER"),
            ({"sensitive": True}, "SENSITIVE_ANSWER"),
        ):
            with self.subTest(reason=reason, args=args):
                self.assertEqual(
                    classify_workday_gate(**args),
                    {"status": "HUMAN_REVIEW_REQUIRED", "reason": reason},
                )

    def test_changed_or_unsupported_questions_require_human_review(self):
        for args, reason in (
            ({"question_changed": True}, "QUESTION_CHANGED"),
            ({"question_supported": False}, "QUESTION_UNSUPPORTED"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(
                    classify_workday_gate(**args),
                    {"status": "HUMAN_REVIEW_REQUIRED", "reason": reason},
                )

    def test_changed_question_takes_precedence_over_answer_classification(self):
        result = classify_workday_gate(
            answer_known=True,
            sensitive=True,
            question_changed=True,
        )
        self.assertEqual(result, {"status": "HUMAN_REVIEW_REQUIRED", "reason": "QUESTION_CHANGED"})

    def test_malformed_flags_fail_closed(self):
        result = classify_workday_gate(authentication_required="false")
        self.assertEqual(result, {"status": "HUMAN_REVIEW_REQUIRED", "reason": "INVALID_GATE_STATE"})

    def test_user_resume_does_not_override_unknown_or_sensitive_answers(self):
        result = classify_workday_gate(
            authentication_was_required=True,
            user_completed_authentication=True,
            answer_known=False,
        )
        self.assertEqual(result, {"status": "HUMAN_REVIEW_REQUIRED", "reason": "UNKNOWN_ANSWER"})


class WorkdayGateSignalTests(unittest.TestCase):
    URL = "https://acme.wd5.myworkdayjobs.com/en-US/AcmeCareers/job/X_R1/apply"
    CLEAR = {"authentication_required": False, "answer_known": True, "sensitive": False}

    def setUp(self):
        self.obs = {"url": self.URL, "headings": ["Review"], "field_labels": [],
                    "actions": []}

    def test_clear_signals_are_ready_for_review(self):
        self.assertEqual(
            evaluate_workday_gate(self.obs, self.CLEAR),
            {"status": "READY_FOR_REVIEW", "reason": "SUPPORTED_KNOWN_ANSWER",
             "cleared": True},
        )

    def test_malformed_authentication_was_required_fails_closed(self):
        for malformed in (1, 0, "yes", "true", "false", [], {}):
            with self.subTest(malformed=malformed):
                result = evaluate_workday_gate(
                    self.obs, dict(self.CLEAR, authentication_was_required=malformed),
                )
                self.assertEqual(result, {
                    "status": "HUMAN_REVIEW_REQUIRED",
                    "reason": "INVALID_GATE_STATE",
                    "cleared": False,
                })
                self.assertNotEqual(result["status"], "READY_FOR_REVIEW")
                self.assertNotEqual(result["status"], "SESSION_RESUMED")

    def test_malformed_user_completed_authentication_fails_closed(self):
        for malformed in (1, 0, "yes", "true", "false", [], {}):
            with self.subTest(malformed=malformed):
                result = evaluate_workday_gate(
                    self.obs,
                    dict(self.CLEAR, authentication_was_required=True,
                         user_completed_authentication=malformed),
                )
                self.assertEqual(result, {
                    "status": "HUMAN_REVIEW_REQUIRED",
                    "reason": "INVALID_GATE_STATE",
                    "cleared": False,
                })
                self.assertNotEqual(result["status"], "READY_FOR_REVIEW")
                self.assertNotEqual(result["status"], "SESSION_RESUMED")

    def test_other_present_malformed_signals_fail_closed(self):
        for key in ("authentication_required", "answer_known", "sensitive"):
            for malformed in (1, "yes", "true"):
                with self.subTest(key=key, malformed=malformed):
                    result = evaluate_workday_gate(
                        self.obs, dict(self.CLEAR, **{key: malformed}),
                    )
                    self.assertEqual(result, {
                        "status": "HUMAN_REVIEW_REQUIRED",
                        "reason": "INVALID_GATE_STATE",
                        "cleared": False,
                    })

    def test_absent_or_none_signals_keep_conservative_defaults(self):
        for signals in (self.CLEAR, dict(self.CLEAR, authentication_was_required=None,
                                         user_completed_authentication=None)):
            with self.subTest(signals=signals):
                self.assertEqual(
                    evaluate_workday_gate(self.obs, signals),
                    {"status": "READY_FOR_REVIEW", "reason": "SUPPORTED_KNOWN_ANSWER",
                     "cleared": True},
                )
        result = evaluate_workday_gate(
            self.obs, dict(self.CLEAR, authentication_was_required=True,
                           user_completed_authentication=None),
        )
        self.assertEqual((result["reason"], result["cleared"]),
                         ("USER_RESUME_UNCONFIRMED", False))
        result = evaluate_workday_gate(self.obs, {"answer_known": True, "sensitive": False})
        self.assertEqual((result["status"], result["cleared"]),
                         ("AUTHENTICATION_REQUIRED", False))


if __name__ == "__main__":
    unittest.main()
