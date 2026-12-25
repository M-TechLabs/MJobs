"""Explicit approvals for the synthetic fixture applicant used by local checks.

The fictional applicant approves each exact fixture answer through the same
public endpoint a user would. Never call this with real profile data.
"""
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS


def approve_synthetic_answers(send, profile):
    """``send(path, payload)`` performs one API POST for the fixture profile."""
    for answer in profile["answers"]:
        question = answer.get("question") or MOCK_ANSWER_SLOTS.get(answer["id"])
        if question:
            send(f"/profiles/{profile['id']}/answer-approvals",
                 {"question": question, "text": answer["text"]})


def record_synthetic_application_reviews(store, profile_id, application_id, questionnaire):
    """Record explicit per-application review for every fixture questionnaire answer."""
    from services.applications.answer_review_gate import record_application_answer_review
    from services.applications.preflight import questionnaire_fingerprint

    fingerprint = questionnaire_fingerprint(questionnaire)
    profile = store.profile(profile_id)
    for question in questionnaire.get("questions", []):
        if not isinstance(question, dict):
            continue
        question_id = question.get("id")
        label = question.get("label")
        requirements = question.get("requirements")
        answer_ids = (requirements.get("answer_ids", [])
                      if isinstance(requirements, dict)
                      and isinstance(requirements.get("answer_ids"), list) else [])
        if not isinstance(question_id, str) or not isinstance(label, str):
            continue
        for answer in profile.get("answers", []):
            if not isinstance(answer, dict):
                continue
            saved = answer.get("question")
            matches = (
                (isinstance(saved, str) and saved.strip()
                 and " ".join(saved.split()).casefold() == " ".join(label.split()).casefold())
                or answer.get("id") in answer_ids
                or (answer.get("id") == question_id and saved is None)
            )
            if not matches or answer.get("verified") is not True or answer.get("user_approved") is not True:
                continue
            try:
                record_application_answer_review(
                    store, profile_id, application_id,
                    question_id=question_id, question=label,
                    answer_id=answer["id"], metadata_fingerprint=fingerprint,
                )
            except ValueError:
                continue
