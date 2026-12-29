"""Fixed, local structural evidence for direct MOCK admission tests.

This helper exercises the same preflight, two-stage analyzer, attempt binding,
and receipt persistence APIs as the fixture adapter without launching a browser.
Only safe synthetic control metadata is supplied; no audit rows are inserted by
the helper. Its ordinary-only questionnaire intentionally omits demographic
questions so these tests can reach downstream admission refusals without
pretending a saved Country answer is reusable.
"""

from sqlalchemy import select, update

from packages.persistence import models as m
from services.applications.attempt_history import start_attempt
from services.applications.form_classification_receipts import (
    analyze_rendered_stages,
    analyze_visible_questionnaire,
    record_form_classification_receipt,
)
from services.applications.preflight import (
    build_preflight_result,
    persist_preflight,
    questionnaire_fingerprint,
)
from tests.answer_review_fixtures import build_preflight_reviews


_QUESTIONS = (
    ("name", "Name", True, {"profile_paths": ["name"]}),
    ("email", "Email", True, {"profile_paths": ["email"]}),
    ("resume", "Resume", True, {"document_kinds": ["resume"]}),
    ("cover-letter", "Cover letter", True, {"document_kinds": ["cover-letter"]}),
    ("remote", "Are you open to remote work?", True, {"answer_ids": ["remote"]}),
    ("fixture_question", "Describe your experience managing Azure subscriptions.", True,
     {"answer_ids": ["fixture_question"]}),
    ("application-id", "Application ID", True,
     {"application_context": ["application_id"]}),
    ("optional_note", "Optional note", False, {"answer_ids": ["optional_note"]}),
)

_PRE_REVIEW = [
    {"name": "name", "tag": "input", "input_type": "text", "required": True,
     "multiple": False},
    {"name": "email", "tag": "input", "input_type": "email", "required": True,
     "multiple": False},
    {"name": "resume", "tag": "input", "input_type": "file", "required": True,
     "multiple": False},
    {"name": "cover", "tag": "input", "input_type": "file", "required": True,
     "multiple": False},
    {"name": "supporting", "tag": "input", "input_type": "file", "required": False,
     "multiple": True},
    {"name": "remote", "tag": "input", "input_type": "radio", "required": True,
     "multiple": False},
    {"name": "reviewed", "tag": "input", "input_type": "checkbox", "required": True,
     "multiple": False},
]
_CONFIRMATION = [
    {"name": "application_id", "tag": "input", "input_type": "text", "required": True,
     "multiple": False},
    {"name": "answer", "tag": "textarea", "input_type": "textarea", "required": True,
     "multiple": False},
    {"name": "confirmed", "tag": "input", "input_type": "checkbox", "required": True,
     "multiple": False},
]


def ordinary_mock_test_profile(profile):
    """Return a copy with the two mock form answers labeled as ordinary.

    Downstream admission tests exercise limits and route refusal behavior after
    a successful review. Their synthetic form has no demographic question, so
    give the matching answer labels explicit ordinary meanings here.
    """
    return {
        **profile,
        "answers": [
            ({**answer, "question": "Are you open to remote work?"}
             if answer["id"] == "remote" else
             {**answer,
              "question": "Describe your experience managing Azure subscriptions.",
              "text": "I managed Azure subscriptions in this synthetic test fixture."}
             if answer["id"] == "fixture_question" else answer)
            for answer in profile["answers"]
        ],
    }


def prepare_mock_admission_review(store, application_id, *, request_id):
    """Create an exact current active attempt and persisted two-stage PASS.

    The caller supplies an editable, prepared MOCK application with the ordinary
    mock route and its current documents. The only direct row update is the
    attempt's completed VALIDATE step, for which the current public persistence
    API has no standalone recorder; attempt identity and all evidence use the
    production APIs.
    """
    application = store.application(application_id)
    if application["target"] != "MOCK" or application["state"] != "READY_TO_SUBMIT":
        raise ValueError("MOCK_ADMISSION_FIXTURE_PRECONDITION")
    with store.engine.connect() as connection:
        route = dict(connection.execute(select(m.routes).where(
            m.routes.c.id == application["route_id"],
            m.routes.c.job_id == application["job_id"],
        )).mappings().one())
        documents = [dict(row) for row in connection.execute(select(m.documents).where(
            m.documents.c.application_id == application_id,
            m.documents.c.version == application["document_version"],
        ).order_by(m.documents.c.kind, m.documents.c.application_id)).mappings()]
    if (route.get("provider") != "mock-ats" or route.get("tenant") != "example"
            or {row["kind"] for row in documents} != {"resume", "cover-letter"}):
        raise ValueError("MOCK_ADMISSION_FIXTURE_PRECONDITION")

    profile = store.profile(application["profile_id"], application["profile_version"])
    questionnaire = {
        "provider": route["provider"], "tenant": route["tenant"],
        "requisition": route["requisition"], "revision": 1,
        "questions": [
            {"id": question_id, "label": label, "required": required,
             "requirements": requirements,
             **({"condition": {"question_id": "country", "equals": "United States"}}
                if question_id == "region" else {})}
            for question_id, label, required, requirements in _QUESTIONS
        ],
    }
    fingerprint = questionnaire_fingerprint(questionnaire)
    expected = analyze_visible_questionnaire(questionnaire, fixture_mode="ordinary-only")
    observed = analyze_rendered_stages(_PRE_REVIEW, _CONFIRMATION)
    if expected.get("status") != "PASS" or observed.get("status") != "PASS":
        raise ValueError("MOCK_ADMISSION_FIXTURE_CLASSIFICATION_UNAVAILABLE")

    reviews = build_preflight_reviews(
        profile, application_id, route, questionnaire, form_fingerprint=fingerprint,
    )
    preflight = build_preflight_result(
        profile, route, questionnaire, {row["kind"] for row in documents},
        application_id=application_id, reviewed_answers=reviews,
    )
    if preflight.get("result") != "PASS":
        raise ValueError("MOCK_ADMISSION_FIXTURE_PREFLIGHT_UNAVAILABLE")
    preflight["document_version"] = application["document_version"]
    persist_preflight(store, application_id, preflight)

    # start_attempt owns the immutable STARTED receipt. Existing direct
    # admission fixtures are already READY_TO_SUBMIT, so return them to the
    # editable state expected by this production reservation API first.
    with store.engine.begin() as connection:
        connection.execute(update(m.applications).where(
            m.applications.c.id == application_id,
            m.applications.c.state == "READY_TO_SUBMIT",
        ).values(state="PREPARED"))
    attempt_id = start_attempt(
        store, application, route, documents, submit=True, request_id=request_id,
    )["id"]
    store.transition(application_id, ["PREPARED"], "FILLING")
    store.transition(application_id, ["FILLING"], "READY_TO_SUBMIT", "VALIDATE")
    with store.engine.begin() as connection:
        connection.execute(update(m.attempts).where(
            m.attempts.c.id == attempt_id,
            m.attempts.c.application_id == application_id,
            m.attempts.c.state == "RUNNING",
        ).values(steps=["VALIDATE:COMPLETED"]))
    if not record_form_classification_receipt(
            store, application_id=application_id, attempt_id=attempt_id,
            route_id=route["id"], profile_version=application["profile_version"],
            document_version=application["document_version"],
            questionnaire_sha256=fingerprint, form_valid=True,
            confirmation_form_valid=True, expected_analysis=expected,
            observed_analysis=observed):
        raise ValueError("MOCK_ADMISSION_FIXTURE_RECEIPT_UNAVAILABLE")
    return attempt_id
