"""Explicit per-application answer review setup helpers for tests.

These helpers record deliberate reviews matching exact application, route,
form fingerprint, question id, question text, and answer digest. They never
weaken production gates or auto-approve sensitive questions.
"""
from __future__ import annotations

from copy import deepcopy

from sqlalchemy import select

from packages.persistence import models as m
from services.applications.answer_review_gate import (
    build_review_record,
    record_application_answer_review,
)
from services.applications.mock_answer_bindings import (
    MOCK_ANSWER_SLOTS,
    bind_mock_answer_slots,
)
from services.applications.preflight import questionnaire_fingerprint


def profile_with_exact_country_marked_ordinary(store, profile):
    """Legacy helper name for callers. Only save a profile, with no classification marks.

    The caller must separately review the Country answer for each application.
    """
    result = deepcopy(profile)
    store.save_profile(result)
    return result


def build_preflight_reviews(profile, application_id, route, questionnaire,
                            *, form_fingerprint=None, question_ids=None):
    """Build in-memory review records for unit tests of build_preflight_result."""
    fp = (form_fingerprint if isinstance(form_fingerprint, str)
          else questionnaire_fingerprint(questionnaire))
    answers_by_id = {
        row.get("id"): row
        for row in profile.get("answers", [])
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    records = []
    for question in questionnaire.get("questions", []):
        if not isinstance(question, dict):
            continue
        qid = question.get("id")
        if question_ids is not None and qid not in question_ids:
            continue
        label = question.get("label")
        reqs = question.get("requirements") or {}
        for answer_id in reqs.get("answer_ids") or ():
            answer = answers_by_id.get(answer_id)
            if answer is None:
                continue
            try:
                records.append(build_review_record(
                    profile_id=profile.get("id") or "test-profile",
                    application_id=application_id,
                    route=route,
                    form_fingerprint=fp,
                    question_id=qid,
                    question=label,
                    answer=answer,
                ))
            except ValueError:
                continue
    return records


def record_mock_slot_reviews(store, application_id, origin, *, route=None,
                             form_fingerprint=None, questionnaire=None,
                             slots=None):
    """Persist explicit per-application reviews for mock ATS slots via the store."""
    application = store.application(application_id)
    profile_id = application["profile_id"]
    profile = store.profile(profile_id)
    if route is None:
        with store.engine.connect() as connection:
            row = connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"],
            )).mappings().one()
            route = dict(row)
    extra = []
    if form_fingerprint is None:
        if questionnaire is None:
            from services.applications.mock_adapter import _read_questionnaire
            from services.discovery.pipeline import MockClient

            client = MockClient(origin)
            try:
                questionnaire = _read_questionnaire(client, route)
            finally:
                client.close()
        form_fingerprint = questionnaire_fingerprint(questionnaire)
        if slots is None:
            # A form may ask for a saved answer again under another question id;
            # each such question needs its own review.
            extra = [question for question in questionnaire["questions"]
                     if question.get("required") and question.get("id") not in MOCK_ANSWER_SLOTS]
    bindings = bind_mock_answer_slots(profile.get("answers", []))
    target_slots = MOCK_ANSWER_SLOTS if slots is None else slots
    records = []
    for slot_id, label in target_slots.items():
        fact = bindings.get(slot_id)
        if fact is None:
            continue
        records.append(record_application_answer_review(
            store,
            profile_id,
            application_id,
            question_id=slot_id,
            question=label,
            answer_id=fact.id,
            form_fingerprint=form_fingerprint,
            route=route,
        ))
    for question in extra:
        for slot_id in (question.get("requirements") or {}).get("answer_ids") or ():
            if bindings.get(slot_id) is not None:
                records.append(record_application_answer_review(
                    store, profile_id, application_id,
                    question_id=question["id"], question=question["label"],
                    answer_id=bindings[slot_id].id,
                    form_fingerprint=form_fingerprint, route=route,
                ))
    return records


def record_ordinary_mock_slot_reviews(store, application_id, origin, **kwargs):
    """Review the ordinary mock slots and deliberately leave Country held."""
    slots = {slot_id: label for slot_id, label in MOCK_ANSWER_SLOTS.items()
             if slot_id != "country"}
    return record_mock_slot_reviews(
        store, application_id, origin, slots=slots, **kwargs,
    )

def confirm_fixture_questions(profile, application_id, route, questionnaire, *, submit=False,
                              values=None):
    """Exercise real single-use challenges on synthetic data, with no screen headers."""
    from services.applications.owner_answer_approval import OwnerAnswerApprovalRegistry, OwnerAnswerScope

    answers = {"name": "Alex Fixture", "email": "alex@example.test",
               "country": "United States", "remote": "2025550123",
               "fixture_question": "alex@example.test", **(values or {})}
    required = tuple(
        OwnerAnswerScope(profile["id"], application_id, route.get("id"), profile.get("version"),
                         questionnaire_fingerprint(questionnaire), q["id"], q["label"])
        for q in questionnaire["questions"] if q["required"] and q["id"] in answers
    )
    registry = OwnerAnswerApprovalRegistry()
    assert required
    for index, scope in enumerate(required):
        value = answers[scope.question_id]
        challenge = registry.issue(scope, value)
        confirmed, remaining = registry.confirm_for_attempt(
            challenge, scope, value, required=required, submit=submit,
        )
        assert registry.consume(challenge, scope, value) is None
        assert remaining == [q.question_id for q in required[index + 1:]]
        assert bool(confirmed) == (not remaining)
    return confirmed


def fixture_approvals(store, application_id, origin, *, submit=False, values=None):
    from services.applications.mock_adapter import _read_questionnaire
    from services.discovery.pipeline import MockClient

    application = store.application(application_id)
    assert application["target"] == "MOCK" and application["profile_id"] == "fixture"
    with store.engine.connect() as connection:
        route = dict(connection.execute(select(m.routes).where(
            m.routes.c.id == application["route_id"])).mappings().one())
    client = MockClient(origin)
    try:
        questionnaire = _read_questionnaire(client, route)
    finally:
        client.close()
    return confirm_fixture_questions(store.profile("fixture"), application_id, route,
                                     questionnaire, submit=submit, values=values)
