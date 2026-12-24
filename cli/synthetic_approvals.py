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
