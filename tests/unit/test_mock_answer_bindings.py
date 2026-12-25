import unittest

from services.applications.mock_answer_bindings import (
    MOCK_ANSWER_SLOTS,
    bind_mock_answer_slots,
    preflight_profile_answers,
)
from tests.answer_approval_fixtures import approvals_for


def answer(answer_id, question="Country", **overrides):
    return {
        "id": answer_id,
        "question": question,
        "text": "United States",
        "source": "Reviewed local fixture",
        "verified": True,
        "user_approved": True,
        "confidence": 90,
        **overrides,
    }


class MockAnswerBindingTests(unittest.TestCase):
    def test_no_saved_answer_binds_automatically_even_when_approved(self):
        """Always ask for review: mock slots never auto-fill from the bank."""
        cases = (
            [answer("ui-random-country-id")],
            [answer("country", question=None)],
            [answer("exact", question=" COUNTRY! ")],
            [answer("random", confidence=80)],
            [answer("remote", question="Remote role", text="yes")],
            [answer("fixture_question", question="Approved fixture answer",
                    text="Controlled fictional test application.")],
            [answer("safe", question="How did you hear about this job?",
                    text="LinkedIn")],
        )
        for rows in cases:
            with self.subTest(rows=rows):
                self.assertEqual(bind_mock_answer_slots(rows), {})
                self.assertEqual(bind_mock_answer_slots(rows, approvals_for(rows)), {})

    def test_legacy_fixed_ids_and_supported_slot_labels_stay_unresolved(self):
        for slot in MOCK_ANSWER_SLOTS:
            with self.subTest(slot=slot):
                self.assertNotIn(slot, bind_mock_answer_slots([
                    answer(slot, question=None),
                ]))
                self.assertNotIn(slot, bind_mock_answer_slots(
                    [answer("random", question=MOCK_ANSWER_SLOTS[slot])],
                    approvals_for([{"question": MOCK_ANSWER_SLOTS[slot],
                                    "text": "United States"}], MOCK_ANSWER_SLOTS[slot]),
                ))

    def test_sensitive_and_legal_questions_do_not_bind_to_any_mock_slot(self):
        for question in (
            "What is your gender?",
            "Are you eligible to work?",
            "Do you have a disability?",
        ):
            with self.subTest(question=question):
                self.assertEqual(bind_mock_answer_slots([
                    answer("random-sensitive", question=question),
                ]), {})

    def test_preflight_profile_answers_does_not_inject_bound_values(self):
        candidate = answer("country", question="What is your preferred shift?")
        preflight = preflight_profile_answers({"answers": [candidate]}, {})
        self.assertEqual(preflight["answers"], [])


if __name__ == "__main__":
    unittest.main()
