"""Durable proof that the owned native path uses all normalized context inputs."""
import hashlib

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.mock_answer_bindings import bind_mock_answer_slots
from services.applications.answer_review_gate import active_application_answer_reviews
from services.applications.owned_ats_execution import _hash
from services.applications.preflight import latest_preflight
from tests.integration.test_owned_ats_execution import native_application, run_native


import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


def test_mounted_native_dry_run_reopens_normalized_application_context(native_application):
    case = native_application
    application, operation_id = run_native(case, "application-context-122", submit=False)
    assert application["state"] == "DRY_RUN_COMPLETE", application["trace"]
    assert case["faults"]["posts"] == 0

    with case["store"].engine.connect() as connection:
        persisted_application = dict(connection.execute(select(m.applications).where(
            m.applications.c.id == case["app_id"])).mappings().one())
        route = dict(connection.execute(select(m.routes).where(
            m.routes.c.id == persisted_application["route_id"])).mappings().one())
        documents = list(connection.execute(select(m.documents).where(
            m.documents.c.application_id == case["app_id"],
            m.documents.c.version == persisted_application["document_version"],
        )).mappings())
        operation = dict(connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one())
    assert operation["state"] == "COMPLETED"

    case["store"].engine.dispose()
    reopened = Store(case["store"].url)
    try:
        with reopened.engine.connect() as connection:
            payload = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == case["app_id"],
                m.audit.c.action == "OWNED_ATS_EXECUTION_REVIEWED",
            )).mappings().one()["payload"]
        context = payload["application_context"]
        profile = reopened.profile(persisted_application["profile_id"],
                                  persisted_application["profile_version"])
        assert context["profile"] == {
            "id": persisted_application["profile_id"],
            "version": persisted_application["profile_version"],
            "sha256": _hash(profile),
        }
        assert context["job"] == {"id": persisted_application["job_id"]}
        assert context["route"] == {
            "id": route["id"], "sha256": _hash(route),
            "url_sha256": hashlib.sha256(route["url"].encode()).hexdigest(),
        }
        by_kind = {row["kind"]: row for row in documents}
        for key, kind in (("resume", "resume"), ("cover_letter", "cover-letter")):
            assert context[key] == {
                "id": by_kind[kind]["id"], "kind": kind,
                "version": by_kind[kind]["version"],
                "files": by_kind[kind]["sha256"],
            }
        reviews = active_application_answer_reviews(
            reopened, persisted_application["profile_id"], case["app_id"],
            profile=profile, application=persisted_application,
            metadata_fingerprint=latest_preflight(
                reopened, case["app_id"])["metadata_fingerprint"],
        )
        bindings = bind_mock_answer_slots(profile["answers"], reviews)
        assert context["answer_bank"]["slots"] == [
            {"slot": slot, "answer_id": fact.id,
             "text_sha256": hashlib.sha256(fact.text.encode()).hexdigest(),
             "source_sha256": hashlib.sha256(fact.source.encode()).hexdigest(),
             "verified": True, "user_approved": True,
             "confidence": fact.confidence}
            for slot, fact in sorted(bindings.items())
        ]
        assert context["browser_profile"] == {
            "scope": "OPERATION_EPHEMERAL_FIXTURE",
            "operation_id": operation_id,
            "application_id": case["app_id"],
        }
        assert context["automation_policy"] == {
            "authority": "CENTRAL_CONFIGURED_SUBMISSION_POLICY",
            "submission_requested": False,
            "external_submissions_enabled": False,
        }
        # Applicant values and persistent browser profile identifiers never enter
        # the operation or the safe context projection.
        assert operation["params"].get("application_context") is None
        serialized = repr(context)
        assert all(fact.text not in serialized for fact in bindings.values())
        assert "browser_profile_path" not in serialized
    finally:
        reopened.engine.dispose()
