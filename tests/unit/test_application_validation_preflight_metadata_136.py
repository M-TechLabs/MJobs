"""Issue #136 validation gate: malformed ATS question metadata fails closed."""
import unittest

from services.applications.preflight import build_preflight_result


ROUTE = {
    "provider": "mock-ats",
    "tenant": "example",
    "requisition": "SYNTHETIC-136",
}
SENTINEL = "SYNTHETIC_ANSWER_VALUE_MUST_NOT_BE_ECHOED"
PROFILE = {
    "version": 1,
    "facts": [],
    "answers": [{
        "id": "synthetic-answer",
        "question": "Synthetic validation question",
        "text": SENTINEL,
        "source": "Synthetic unit fixture",
        "confidence": 100,
        "verified": True,
        "user_approved": True,
    }],
}


def metadata(**overrides):
    questionnaire = {
        "provider": "mock-ats",
        "tenant": "example",
        "requisition": "SYNTHETIC-136",
        "revision": 1,
        "questions": [{
            "id": "synthetic-question",
            "label": "Synthetic validation question",
            "required": True,
            "requirements": {"answer_ids": ["synthetic-answer"]},
        }],
    }
    questionnaire.update(overrides)
    return questionnaire


class ApplicationValidationPreflightMetadata136Tests(unittest.TestCase):
    def test_malformed_question_metadata_fails_closed_before_review(self):
        oversized_questions = [
            {
                "id": f"question-{index}",
                "label": f"Synthetic question {index}",
                "required": False,
                "requirements": {},
            }
            for index in range(201)
        ]
        cases = {
            "provider_mismatch": metadata(provider="other-ats"),
            "tenant_mismatch": metadata(tenant="other-tenant"),
            "requisition_mismatch": metadata(requisition="OTHER-136"),
            "zero_revision": metadata(revision=0),
            "boolean_revision": metadata(revision=True),
            "string_revision": metadata(revision="1"),
            "questions_not_a_list": metadata(questions={}),
            "question_count_over_limit": metadata(questions=oversized_questions),
            "question_not_an_object": metadata(questions=["not-an-object"]),
            "missing_question_id": metadata(questions=[{
                "label": "Synthetic validation question",
                "required": True,
                "requirements": {"answer_ids": ["synthetic-answer"]},
            }]),
            "invalid_question_id": metadata(questions=[{
                "id": "bad id!",
                "label": "Synthetic validation question",
                "required": True,
                "requirements": {"answer_ids": ["synthetic-answer"]},
            }]),
            "blank_question_label": metadata(questions=[{
                "id": "synthetic-question",
                "label": "   ",
                "required": True,
                "requirements": {"answer_ids": ["synthetic-answer"]},
            }]),
            "oversized_question_label": metadata(questions=[{
                "id": "synthetic-question",
                "label": "S" * 301,
                "required": True,
                "requirements": {"answer_ids": ["synthetic-answer"]},
            }]),
            "non_boolean_required": metadata(questions=[{
                "id": "synthetic-question",
                "label": "Synthetic validation question",
                "required": "true",
                "requirements": {"answer_ids": ["synthetic-answer"]},
            }]),
            "duplicate_question_id": metadata(questions=[
                {
                    "id": "synthetic-question",
                    "label": "Synthetic validation question",
                    "required": True,
                    "requirements": {"answer_ids": ["synthetic-answer"]},
                },
                {
                    "id": "synthetic-question",
                    "label": "Another synthetic question",
                    "required": False,
                    "requirements": {},
                },
            ]),
            "non_serializable_metadata": metadata(extra={"unserializable": set()}),
        }
        for name, questionnaire in cases.items():
            with self.subTest(name=name):
                result = build_preflight_result(
                    PROFILE, ROUTE, questionnaire, {"resume", "cover-letter"},
                )
                self.assertEqual(result["result"], "UNKNOWN")
                self.assertEqual(result["reason"], "INVALID_QUESTION_METADATA")
                self.assertEqual(result["mappings"], [])
                self.assertEqual(result["missing"], [])
                self.assertNotIn("answer_review", result)
                self.assertNotIn(SENTINEL, str(result))


if __name__ == "__main__":
    unittest.main()
