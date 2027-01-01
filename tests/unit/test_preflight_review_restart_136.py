"""Issue 136: reviewed synthetic answers remain scoped after store reopen."""
from copy import deepcopy

import pytest

from services.applications.answer_review_gate import (
    active_application_answer_reviews,
    record_application_answer_review,
)
from services.applications.preflight import (
    build_preflight_result, latest_preflight, persist_preflight,
    questionnaire_fingerprint,
)
from tests.unit import test_preflight_metadata_readback_136 as fixtures


@pytest.fixture
def seeded_store():
    case = fixtures.PreflightMetadataReadback136Tests()
    case.setUp()
    try:
        profile = case.save_and_load_profile(fixtures.base_profile())
        case.seed_application(profile["version"])
        yield case, profile
    finally:
        case.doCleanups()


def test_review_and_preflight_readback_remain_bound_after_reopen(seeded_store):
    case, profile = seeded_store
    questionnaire = fixtures.valid_questionnaire()
    fingerprint = questionnaire_fingerprint(questionnaire)
    review = record_application_answer_review(
        case.store, fixtures.PROFILE_ID, fixtures.APPLICATION_ID,
        question_id="synthetic-question", question="Synthetic validation question",
        answer_id="synthetic-answer", form_fingerprint=fingerprint,
        route=fixtures.ROUTE,
    )
    result = build_preflight_result(
        profile, fixtures.ROUTE, questionnaire, {"resume", "cover-letter"},
        application_id=fixtures.APPLICATION_ID, reviewed_answers=[review],
    )
    assert result["result"] == "PASS"
    result["document_version"] = 1
    persist_preflight(case.store, fixtures.APPLICATION_ID, result)
    case.store.engine.dispose()
    reopened = case.reopen_store()
    reviews = active_application_answer_reviews(
        reopened, fixtures.PROFILE_ID, fixtures.APPLICATION_ID,
        form_fingerprint=fingerprint,
    )
    assert reviews == [review]
    saved = latest_preflight(reopened, fixtures.APPLICATION_ID)
    assert saved["result"] == "PASS"
    assert saved["is_current"] is True
    assert fixtures.SENTINEL not in str(reviews) + str(saved)

    changed = deepcopy(profile)
    changed["answers"][0]["text"] = "Different synthetic answer"
    assert active_application_answer_reviews(
        reopened, fixtures.PROFILE_ID, fixtures.APPLICATION_ID,
        profile=changed, form_fingerprint=fingerprint,
    ) == []
    assert active_application_answer_reviews(
        reopened, fixtures.PROFILE_ID, fixtures.APPLICATION_ID,
        form_fingerprint="0" * 64,
    ) == []
    assert active_application_answer_reviews(
        reopened, fixtures.PROFILE_ID, fixtures.APPLICATION_ID,
        route=dict(fixtures.ROUTE, requisition="OTHER"), form_fingerprint=fingerprint,
    ) == []
    assert latest_preflight(reopened, fixtures.APPLICATION_ID) == saved
