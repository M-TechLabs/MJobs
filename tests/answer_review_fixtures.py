"""Explicit per-application answer review setup helpers for tests.

These helpers record deliberate reviews matching exact application, route,
form fingerprint, question id, question text, and answer digest. They never
weaken production gates or auto-approve sensitive questions.
"""
from __future__ import annotations

from copy import deepcopy

from sqlalchemy import select

from packages.persistence import models as m
from services.answers.question_sensitivity import provenanced_reviewed_ordinary_questions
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
    """Seed an isolated test database at the post-review state, without HTTP."""
    result = deepcopy(profile)
    preferences = result.setdefault("preferences", {})
    reviewed = preferences.setdefault("reviewed_ordinary_questions", [])
    if "Country" not in reviewed:
        reviewed.append("Country")
    store.save_profile(result, owner_screen_ordinary_questions=["Country"])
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
    reviewed = provenanced_reviewed_ordinary_questions(profile)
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
                    reviewed_ordinary_questions=reviewed,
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


def approve_held_mock_question_from_owner_screen(
        store, application_id, origin, output_dir, *, question_id="country",
        answer="United States", submit=False):
    """Drive the owner-screen challenge and confirmation endpoints in fixtures."""
    from fastapi.testclient import TestClient
    from apps.api.main import create_app
    from services.applications.preflight import latest_preflight

    preflight = latest_preflight(store, application_id)
    if not preflight or preflight.get("is_current") is not True:
        from services.applications.mock_adapter import apply_mock
        apply_mock(store, application_id, origin, output_dir, submit=False)
        preflight = latest_preflight(store, application_id)
    question_rows = [row for row in (preflight or {}).get("missing", [])
                     if row.get("question_id") == question_id]
    if len(question_rows) != 1:
        raise AssertionError("The held question was not present in the current preflight.")
    application = store.application(application_id)
    profile = store.profile(application["profile_id"])
    headers = {
        "Origin": "http://testserver",
        "Sec-Fetch-Site": "same-origin",
        "X-MJobs-Owner-Screen-Action": "confirm-held-answer",
    }
    path = (f"/profiles/{application['profile_id']}/applications/{application_id}"
            f"/owner-answer-challenges")
    with TestClient(create_app(
            store, origin, output_dir, "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE")) as client:
        challenge = client.post(path, headers=headers, json={
            "question_id": question_id,
            "question": question_rows[0]["question"],
            "form_fingerprint": preflight["metadata_fingerprint"],
            "expected_profile_version": profile["version"],
            "answer": answer,
        })
        if challenge.status_code != 201:
            raise AssertionError(challenge.text)
        response = client.post(
            path.removesuffix("owner-answer-challenges") + "owner-answer-approvals",
            headers=headers,
            json={"challenge_id": challenge.json()["challenge_id"],
                  "answer": answer, "submit": submit},
        )
        if response.status_code != 200:
            raise AssertionError(response.text)
        return response.json()
