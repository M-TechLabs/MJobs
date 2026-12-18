"""Durable, provider-free confirmation readback for the controlled ATS fixture."""
from uuid import uuid4
from unittest.mock import patch

from packages.persistence import models as m
from packages.persistence.store import now
from sqlalchemy import select
from services.applications.confirmation_recovery import ACTION
from tests.integration.test_owned_ats_execution import native_application


def test_latest_confirmation_readback_is_exact_and_provider_free(native_application):
    case = native_application
    result = {
        "check_id": uuid4().hex,
        "profile_id": "fixture",
        "application_id": case["app_id"],
        "status": "CONFIRMED",
        "provider_receipt_verified": True,
        "confirmation_source": "RECEIPT_LOOKUP",
        "browser_started": False,
        "submission_attempted": False,
    }
    with case["store"].engine.connect() as connection:
        application = connection.execute(select(m.applications).where(
            m.applications.c.id == case["app_id"])).mappings().one()
        route = connection.execute(select(m.routes).where(
            m.routes.c.id == application["route_id"])).mappings().one()
    from services.applications.confirmation_recovery import _route_identity

    with case["store"].engine.begin() as connection:
        connection.execute(m.audit.insert().values(
            id=result["check_id"], entity_id=case["app_id"], action=ACTION,
            timestamp=now(), payload={
                "schema_version": 1, "route_id": application["route_id"],
                "route_identity": _route_identity(dict(route)), "result": result,
            }))

    path = f'/profiles/fixture/applications/{case["app_id"]}/confirmation-check/latest'
    # The latest receipt endpoint must return only the saved check. It must not
    # contact the fixture server or repeat the original submission.
    with patch("services.applications.confirmation_recovery.MockClient.get",
               side_effect=AssertionError("latest readback contacted provider")):
        readback = case["client"].get(path)
    assert readback.status_code == 200, readback.text
    assert readback.json() == {"result": {**result, "replayed": True}}
