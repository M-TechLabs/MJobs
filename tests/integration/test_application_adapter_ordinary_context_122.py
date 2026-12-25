"""The ordinary mounted owned-mock flow receives the same normalized inputs."""
from pathlib import Path
import tempfile
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation
from tests.integration.verified_company_fixture import verify_discovered_jobs


def _profile_with_exact_country_ordinary_mark():
    preferences = dict(PROFILE.get("preferences") or {})
    preferences["reviewed_ordinary_questions"] = ["Country"]
    return {**PROFILE, "preferences": preferences}


def test_mounted_ordinary_mock_dry_run_uses_the_shared_application_context():
    with tempfile.TemporaryDirectory(prefix="mjobs-context-122-ordinary-") as temporary:
        root = Path(temporary)
        store = Store(f"sqlite:///{(root / 'ordinary.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        # This flow tests ordinary queue behavior after the owner marked the
        # exact Country wording ordinary; the default hold is tested elsewhere.
        store.save_profile(_profile_with_exact_country_ordinary_mark())
        try:
            with fixture_server() as origin:
                discover(store, origin, "fixture")
                verify_discovered_jobs(store)
                job = next(row for row in store.jobs("fixture")
                           if row["requisition"] == "B")
                application_id = prepare(store, job["id"], "fixture", root)
                record_mock_slot_reviews(store, application_id, origin)
                with TestClient(create_app(
                        store, origin, root, operation_mode="FIXTURE")) as client:
                    response = client.post(
                        f"/profiles/fixture/applications/{application_id}/mock-run",
                        json={"submit": False, "request_id": "ordinary-context-122"},
                    )
                    assert response.status_code == 202, response.text
                    operation_id = response.json()["operation_id"]
                    contexts = []
                    normalize = mock_adapter.normalize_application_context

                    def capture_context(**values):
                        context = normalize(**values)
                        contexts.append(context)
                        return context

                    with patch.dict("os.environ", {
                            "MJOBS_DATABASE_URL": store.url,
                            "MJOBS_OUTPUT_DIR": str(root),
                            "MJOBS_MOCK_ORIGIN": origin,
                            "MJOBS_OPERATION_MODE": "FIXTURE",
                    }), patch.object(mock_adapter, "normalize_application_context",
                                     side_effect=capture_context), \
                            patch.object(mock_adapter.CurrentAutomationPolicy,
                                         "resolve_for_submission",
                                         side_effect=AssertionError(
                                             "dry run must not resolve submission policy")):
                        outcome = execute_operation(operation_id)
                    assert outcome["status"] == "COMPLETED"
                    assert store.application(application_id)["state"] == "DRY_RUN_COMPLETE"
                    assert httpx.get(origin + "/_test/request-counts").json() == {
                        "review": 1, "submit": 0,
                    }

            assert len(contexts) == 1
            context = contexts[0]
            with store.engine.connect() as connection:
                route_row = dict(connection.execute(select(m.routes).where(
                    m.routes.c.id == store.application(application_id)["route_id"]
                )).mappings().one())
                document_rows = list(connection.execute(select(m.documents).where(
                    m.documents.c.application_id == application_id
                )).mappings())
            assert context.profile["id"] == "fixture"
            assert context.profile["version"] == store.application(application_id)["profile_version"]
            assert context.job["id"] == job["id"]
            assert context.route["id"] == route_row["id"] == store.application(application_id)["route_id"]
            assert context.route["url"] == route_row["url"]
            by_kind = {row["kind"]: row for row in document_rows}
            assert context.resume["id"] == by_kind["resume"]["id"]
            assert context.cover_letter["id"] == by_kind["cover-letter"]["id"]
            assert set(context.answer_bank) == {"country", "remote", "fixture_question"}
            assert context.browser_profile.scope == "CONFIGURED_PRIVATE_PROFILE"
            assert context.browser_profile.operation_id == operation_id
            assert context.automation_policy.submission_requested is False

            with store.engine.connect() as connection:
                operation = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id)).mappings().one())
                audit_rows = list(connection.execute(select(
                    m.audit.c.action, m.audit.c.payload).where(
                    m.audit.c.entity_id == application_id)).all())
            assert operation["state"] == "COMPLETED"
            assert "application_context" not in operation["params"]
            context_rows = [
                (action, payload["application_context"])
                for action, payload in audit_rows
                if isinstance(payload, dict) and "application_context" in payload
            ]
            # The established DOCUMENTS_PREPARED audit schema adds this exact
            # owner/category triple for audit-history scoping. The new normalized
            # ApplicationContext itself remains in memory only.
            assert context_rows
            assert all(action == "DOCUMENTS_PREPARED" for action, _context in context_rows)
            assert all(context == {
                "profile_id": "fixture",
                "application_id": application_id,
                "target": "MOCK",
            } for _action, context in context_rows)
            assert all(set(context) == {"profile_id", "application_id", "target"}
                       for _action, context in context_rows)

            database_url = store.url
            store.engine.dispose()
            reopened = Store(database_url)
            try:
                assert reopened.application(application_id)["state"] == "DRY_RUN_COMPLETE"
                with TestClient(create_app(
                        reopened, "http://127.0.0.1:1", root,
                        operation_mode="FIXTURE")) as client:
                    detail = client.get(f"/profiles/fixture/applications/{application_id}")
                assert detail.status_code == 200, detail.text
                assert detail.json()["state"] == "DRY_RUN_COMPLETE"
            finally:
                reopened.engine.dispose()
        finally:
            store.engine.dispose()


def test_mounted_ordinary_mock_explicit_fixture_submit_uses_context_and_reopens_receipt():
    with tempfile.TemporaryDirectory(prefix="mjobs-context-122-submit-") as temporary:
        root = Path(temporary)
        store = Store(f"sqlite:///{(root / 'ordinary-submit.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(_profile_with_exact_country_ordinary_mark())
        try:
            with fixture_server() as origin:
                discover(store, origin, "fixture")
                verify_discovered_jobs(store)
                job = next(row for row in store.jobs("fixture")
                           if row["requisition"] == "B")
                application_id = prepare(store, job["id"], "fixture", root)
                record_mock_slot_reviews(store, application_id, origin)
                with TestClient(create_app(
                        store, origin, root, operation_mode="FIXTURE")) as client:
                    response = client.post(
                        f"/profiles/fixture/applications/{application_id}/mock-run",
                        json={"submit": True, "request_id": "ordinary-context-122-submit"},
                    )
                    assert response.status_code == 202, response.text
                    operation_id = response.json()["operation_id"]
                    contexts = []
                    normalize = mock_adapter.normalize_application_context

                    def capture_context(**values):
                        context = normalize(**values)
                        contexts.append(context)
                        return context

                    with patch.dict("os.environ", {
                            "MJOBS_DATABASE_URL": store.url,
                            "MJOBS_OUTPUT_DIR": str(root),
                            "MJOBS_MOCK_ORIGIN": origin,
                            "MJOBS_OPERATION_MODE": "FIXTURE",
                    }), patch.object(mock_adapter, "normalize_application_context",
                                     side_effect=capture_context):
                        outcome = execute_operation(operation_id)
                    assert outcome["status"] == "COMPLETED"
                    assert store.application(application_id)["state"] == "CONFIRMED"
                    assert httpx.get(origin + "/_test/request-counts").json() == {
                        "review": 1, "submit": 1,
                    }
                    receipt = httpx.get(
                        origin + f"/ats/receipts/{application_id}").json()
                    assert receipt["application_id"] == application_id
                    assert receipt["submission_count"] == 1

            assert len(contexts) == 1
            assert contexts[0].automation_policy.submission_requested is True
            assert contexts[0].browser_profile.scope == "CONFIGURED_PRIVATE_PROFILE"
            database_url = store.url
            store.engine.dispose()
            reopened = Store(database_url)
            try:
                with TestClient(create_app(
                        reopened, "http://127.0.0.1:1", root,
                        operation_mode="FIXTURE")) as client:
                    detail = client.get(
                        f"/profiles/fixture/applications/{application_id}")
                    history = client.get(
                        f"/profiles/fixture/applications/{application_id}/attempt-history")
                assert detail.status_code == 200, detail.text
                assert detail.json()["state"] == "CONFIRMED"
                assert history.status_code == 200, history.text
                assert history.json()["attempts"][0]["state"] == "CONFIRMED"
                assert history.json()["external_submission_enabled"] is False
            finally:
                reopened.engine.dispose()
        finally:
            store.engine.dispose()
