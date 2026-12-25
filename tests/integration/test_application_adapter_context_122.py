"""Durable proof that the owned native path uses all normalized context inputs."""
import hashlib

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.mock_answer_bindings import bind_mock_answer_slots
from services.applications.owned_ats_execution import _hash
from tests.integration.test_owned_ats_execution import native_application, run_native
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401
from tests.answer_approval_fixtures import approvals_for
from tests.review_required_fixtures import (
    assert_review_gate,
    assert_review_required_application,
)
from services.applications.preflight import latest_preflight

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


def test_mounted_native_dry_run_reopens_normalized_application_context(native_application):
    case = native_application
    application, operation_id = run_native(case, "application-context-122", submit=False)
    report = assert_review_required_application(
        application, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert_review_gate(report, question_id="country")
    assert case["faults"]["posts"] == 0

    with case["store"].engine.connect() as connection:
        persisted_application = dict(connection.execute(select(m.applications).where(
            m.applications.c.id == case["app_id"])).mappings().one())
        operation = dict(connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one())
        reviewed = list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == case["app_id"],
            m.audit.c.action == "OWNED_ATS_EXECUTION_REVIEWED",
        )).scalars())
    assert operation["state"] == "BLOCKED"
    assert operation["error"] == "REVIEW_REQUIRED"
    assert reviewed == []
    assert persisted_application["state"] == "REVIEW_REQUIRED"

    case["store"].engine.dispose()
    reopened = Store(case["store"].url)
    try:
        profile = reopened.profile(persisted_application["profile_id"],
                                   persisted_application["profile_version"])
        bindings = bind_mock_answer_slots(profile["answers"], approvals_for(profile["answers"]))
        assert bindings == {}
        stored_preflight = latest_preflight(reopened, case["app_id"])
        assert stored_preflight["result"] == "UNKNOWN"
        assert stored_preflight["reason"] == "ANSWER_REVIEW_REVIEW_REQUIRED"
        assert all(row["review_required"] is True
                   for row in stored_preflight["answer_review"])
        assert all(answer["text"] not in repr(stored_preflight)
                   for answer in profile["answers"])
        assert "browser_profile_path" not in repr(stored_preflight)
        request_readback = case["client"].get(
            f'/profiles/fixture/applications/{case["app_id"]}/mock-runs/application-context-122')
        assert request_readback.status_code == 200, request_readback.text
        assert request_readback.json()["state"] == "BLOCKED"
    finally:
        reopened.engine.dispose()
