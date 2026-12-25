"""Acceptance evidence for safe saved-answer question matching (MJ-REQ-219)."""
import json

import pytest

from services.answers.review import assess_answer_review as assess_with_reviews
from tests.answer_approval_fixtures import reviews_for


def assess_answer_review(question, rows, *args, **kwargs):
    """Assess after the user reviewed each listed answer for this application."""
    return assess_with_reviews(question, rows, *args,
                               application_reviews=reviews_for(rows, question), **kwargs)


def _saved(answer_id, question, text):
    return {
        "id": answer_id,
        "question": question,
        "text": text,
        "source": "Synthetic test profile",
        "confidence": 100,
        "verified": True,
        "user_approved": True,
    }


@pytest.mark.parametrize(
    ("question", "saved_question", "method", "score"),
    [
        (
            "How many years of experience?",
            "HOW MANY YEARS OF EXPERIENCE!",
            "EXACT_NORMALIZATION",
            0.99,
        ),
        (
            "How many years of experience?",
            "How many years of experience?",
            "EXACT_NORMALIZATION",
            1.0,
        ),
        (
            "How many years of professional experience have you had?",
            "How many years of professional experience have you had, please?",
            "FUZZY",
            0.9,
        ),
        (
            "What coding languages have you worked with?",
            "Which programming languages have you used?",
            "CURATED_SEMANTIC",
            0.95,
        ),
        (
            "Are you available to work weekends?",
            "Can you work on weekends?",
            "CURATED_SEMANTIC",
            0.95,
        ),
    ],
)
def test_review_exposes_bounded_match_evidence_without_saved_answer_text(
    question, saved_question, method, score
):
    private_answer = f"SAVED_ANSWER_SECRET_{method}"

    result = assess_answer_review(
        question, [_saved("answer-17", saved_question, private_answer)]
    )

    assert result["review_required"] is False
    assert result["reason"] is None
    assert result["matches"] == [
        {"answer_id": "answer-17", "method": method, "score": score}
    ]
    serialized = json.dumps(result, sort_keys=True)
    assert private_answer not in serialized
    assert '"text"' not in serialized
    if method == "FUZZY":
        assert 0.75 <= result["matches"][0]["score"] < 0.95


@pytest.mark.parametrize(
    ("question", "saved_question"),
    [
        (
            "Have you supported production systems?",
            "Have you not supported production systems?",
        ),
        (
            "Are you available to work weekends?",
            "Can you work on weekdays?",
        ),
        (
            "How many years of education?",
            "How many years of professional experience do you have?",
        ),
    ],
)
def test_polarity_and_unrelated_near_misses_remain_unknown(
    question, saved_question
):
    private_answer = "NEAR_MISS_ANSWER_SECRET"

    result = assess_answer_review(
        question, [_saved("near-miss", saved_question, private_answer)]
    )

    assert result["review_required"] is True
    assert result["reason"] == "UNKNOWN_ANSWER"
    assert result["matches"] == []
    assert private_answer not in json.dumps(result, sort_keys=True)


def test_equal_matches_are_stable_across_saved_answer_order_and_value_free():
    private_answer = "SAME_SAVED_VALUE_SECRET"
    rows = [
        _saved("answer-z", "Can you work weekends?", private_answer),
        _saved("answer-a", "Can you work weekends?", private_answer),
    ]

    first = assess_answer_review("Can you work weekends?", rows)
    reversed_readback = assess_answer_review(
        "Can you work weekends?", list(reversed(rows))
    )

    assert first == reversed_readback
    assert first["review_required"] is False
    assert first["matches"] == [
        {"answer_id": "answer-a", "method": "EXACT_NORMALIZATION", "score": 1.0},
        {"answer_id": "answer-z", "method": "EXACT_NORMALIZATION", "score": 1.0},
    ]
    serialized = json.dumps(first, sort_keys=True)
    assert private_answer not in serialized
    assert '"text"' not in serialized


def test_conflicting_matching_answers_fail_closed_without_values():
    yes = "CONFLICTING_PRIVATE_ANSWER_YES"
    no = "CONFLICTING_PRIVATE_ANSWER_NO"
    rows = [
        _saved("weekends-a", "Can you work weekends?", yes),
        _saved("weekends-b", "Are you available to work weekends?", no),
    ]

    result = assess_answer_review("Can you work weekends?", rows)
    serialized = json.dumps(result, sort_keys=True)

    assert result["review_required"] is True
    assert result["reason"] == "CONFLICTING_ANSWERS"
    assert result["matches"] == []
    assert yes not in serialized
    assert no not in serialized


def test_sensitive_question_fails_closed_without_serializing_answer():
    private_answer = "SENSITIVE_PRIVATE_ANSWER_SECRET"
    question = "What is your Social Security number?"

    result = assess_answer_review(
        question, [_saved("ssn-answer", question, private_answer)]
    )

    assert result["review_required"] is True
    assert result["reason"] == "SENSITIVE_QUESTION"
    assert result["matches"] == []
    assert private_answer not in json.dumps(result, sort_keys=True)


def test_changed_answer_snapshot_cannot_reuse_or_serialize_new_answer():
    query = "Can you work weekends?"
    old_value = "ORIGINAL_PRIVATE_ANSWER_SECRET"
    changed_value = "CHANGED_PRIVATE_ANSWER_SECRET"
    original = _saved("weekends", query, old_value)
    prior_review = assess_answer_review(query, [original])

    result = assess_answer_review(
        query,
        [_saved("weekends", query, changed_value)],
        expected_fingerprint=prior_review["fingerprint"],
    )
    serialized = json.dumps(result, sort_keys=True)

    assert result["review_required"] is True
    assert result["reason"] == "CHANGED_ANSWER"
    assert result["matches"] == []
    assert old_value not in serialized
    assert changed_value not in serialized
