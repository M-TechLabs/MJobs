import unittest

from services.applications.mock_answer_bindings import (
    MOCK_ANSWER_SLOTS,
    bind_mock_answer_slots,
    preflight_profile_answers,
    same_mock_question,
)
from services.documents.answer_approvals import question_key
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


def reviews_for(rows):
    """Explicit application-scoped review records for these fixture rows."""
    reviews = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        for slot_id, label in MOCK_ANSWER_SLOTS.items():
            question = row.get("question")
            matches = (
                same_mock_question(question, label)
                if isinstance(question, str) and question.strip()
                else row.get("id") == slot_id
            )
            if not matches:
                continue
            reviews.append({
                "version": 1,
                "profile_id": "fixture",
                "application_id": "application",
                "question_id": slot_id,
                "answer_id": row.get("id"),
                "answer_sha256": "0" * 64,
                "question_key": question_key(label),
                "text": (row.get("text") or "").strip(),
            })
    return reviews


class MockAnswerBindingTests(unittest.TestCase):
    def test_random_id_binds_only_to_one_exact_known_question(self):
        rows = [answer("ui-random-country-id")]
        result = bind_mock_answer_slots(rows, reviews_for(rows))

        self.assertEqual(set(result), {"country"})
        self.assertEqual(result["country"].id, "ui-random-country-id")

    def test_legacy_fixed_id_without_question_remains_eligible(self):
        rows = [answer("country", question=None)]
        result = bind_mock_answer_slots(rows, reviews_for(rows))

        self.assertEqual(set(result), {"country"})
        self.assertEqual(result["country"].text, "United States")

    def test_legacy_fixed_id_with_wrong_question_is_not_a_fallback(self):
        candidate = answer("country", question="What is your preferred shift?")
        result = bind_mock_answer_slots([candidate], reviews_for([candidate]))

        self.assertNotIn("country", result)
        preflight = preflight_profile_answers({"answers": [candidate]}, result)
        self.assertEqual(preflight["answers"], [])

    def test_duplicate_exact_candidates_are_ambiguous(self):
        rows = [
            answer("country", question=None), answer("ui-country-2"),
        ]
        result = bind_mock_answer_slots(rows, reviews_for(rows))

        self.assertNotIn("country", result)

    def test_ids_reused_across_different_slots_are_rejected(self):
        rows = [
            answer("remote", question="Country"),
            answer("remote", question=None, text="yes"),
        ]
        result = bind_mock_answer_slots(rows, reviews_for(rows))

        self.assertEqual(result, {})

    def test_unapproved_unverified_missing_provenance_or_answer_is_rejected(self):
        cases = (
            {"user_approved": False},
            {"verified": False},
            {"source": ""},
            {"text": "  "},
        )
        for change in cases:
            with self.subTest(change=change):
                rows = [answer("random", **change)]
                self.assertNotIn(
                    "country", bind_mock_answer_slots(rows, reviews_for(rows)))

    def test_confidence_below_80_and_nonfinite_confidence_are_rejected(self):
        for confidence in (79, float("nan"), float("inf")):
            with self.subTest(confidence=confidence):
                rows = [answer("random", confidence=confidence)]
                self.assertNotIn(
                    "country", bind_mock_answer_slots(rows, reviews_for(rows)))

    def test_confidence_at_80_is_eligible(self):
        rows = [answer("random", confidence=80)]
        self.assertIn("country", bind_mock_answer_slots(rows, reviews_for(rows)))

    def test_answer_id_must_fit_preflight_identifier_contract(self):
        rows = [answer("bad answer id")]
        self.assertNotIn("country", bind_mock_answer_slots(rows, reviews_for(rows)))

    def test_exact_normalization_is_allowed_but_near_match_is_not_fuzzy(self):
        exact_rows = [answer("exact", question=" COUNTRY! ")]
        near_rows = [answer("near", question="Country preference")]
        exact = bind_mock_answer_slots(exact_rows, reviews_for(exact_rows))
        near = bind_mock_answer_slots(near_rows, reviews_for(near_rows))

        self.assertIn("country", exact)
        self.assertNotIn("country", near)

    def test_profile_level_approvals_never_bind_saved_answers(self):
        rows = [answer("ui-random-country-id")]
        self.assertEqual(
            bind_mock_answer_slots(rows, approvals_for(rows, "Country")), {})
        self.assertEqual(bind_mock_answer_slots(rows), {})

    def test_sensitive_and_legal_questions_do_not_bind_to_any_mock_slot(self):
        for question in (
            "What is your gender?",
            "Are you eligible to work?",
            "Do you have a disability?",
        ):
            with self.subTest(question=question):
                rows = [answer("random-sensitive", question=question)]
                self.assertEqual(
                    bind_mock_answer_slots(rows, reviews_for(rows)), {})


if __name__ == "__main__":
    unittest.main()
