"""Owned-loopback Ashby native fixture dry-run, fail-closed review, and submit denial."""
import hashlib
import json
import os
from copy import deepcopy
from unittest.mock import patch

import httpx
import pytest
from fastapi.responses import Response
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import create_mock_app, fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.adapters.ashby import AshbyApplicationAdapter
from services.applications.attempt_history import AttemptConflict
from services.applications.form_analysis import analyze_controls
from services.applications.mock_adapter import apply_mock
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS
from services.applications.owned_ats_execution import (
    _hash,
    execute_native,
    native_route,
    validate_native_receipt,
)
from services.applications.owned_ats_fixture import OwnedATSFixtureError, freeze_fixture
from services.applications.run_requests import _reject_ashby_submit
from services.applications.upload_integrity import snapshot_bytes
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import (
    profile_with_exact_country_marked_ordinary,
    record_mock_slot_reviews,
)
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation
from tests.integration.verified_company_fixture import verify_discovered_jobs


def _track_fixture_store_disposal(monkeypatch, fixture_function):
    fixture_globals = fixture_function.__wrapped__.__globals__
    store_class = fixture_globals["Store"]
    disposals = []

    def create_store(url):
        store = store_class(url)
        engine = store.engine

        class EngineProxy:
            def __getattr__(self, name):
                return getattr(engine, name)

            def dispose(self, *args, **kwargs):
                disposals.append(engine)
                return engine.dispose(*args, **kwargs)

        store.engine = EngineProxy()
        return store

    monkeypatch.setitem(fixture_globals, "Store", create_store)
    return store_class, disposals


def test_ashby_fixture_disposes_store_when_setup_fails(tmp_path, monkeypatch):
    store_class, disposals = _track_fixture_store_disposal(monkeypatch, ashby_application)
    failure = RuntimeError("synthetic setup failure")
    monkeypatch.setattr(store_class, "save_profile", lambda *_args, **_kwargs: (_ for _ in ()).throw(failure))
    fixture = ashby_application.__wrapped__(tmp_path)

    with pytest.raises(RuntimeError) as raised:
        next(fixture)

    assert raised.value is failure
    assert len(disposals) == 1


def test_ashby_fixture_disposes_store_once_on_normal_cleanup(tmp_path, monkeypatch):
    _, disposals = _track_fixture_store_disposal(monkeypatch, ashby_application)
    fixture = ashby_application.__wrapped__(tmp_path)
    next(fixture)

    with pytest.raises(StopIteration):
        next(fixture)

    assert len(disposals) == 1


def test_ashby_native_route_and_capabilities_keep_public_actions_disabled():
    origin = "http://127.0.0.1:8090"
    route = {
        "provider": "mock-ats",
        "tenant": "example",
        "requisition": "B",
        "url": f"{origin}/ats/native/ashby/B",
    }
    assert native_route(route, origin) == {
        "provider": "ashby",
        "requisition": "B",
        "path": "/ats/native/ashby/B",
    }
    for changes in (
        {"provider": "ashby"},
        {"tenant": "other"},
        {"requisition": "A"},
        {"url": route["url"] + "?submit=true"},
        {"url": route["url"].replace("127.0.0.1", "example.invalid")},
    ):
        with pytest.raises(OwnedATSFixtureError, match="OWNED_ATS_NATIVE_ROUTE_INVALID"):
            native_route({**route, **changes}, origin)
    assert native_route(
        {"provider": "ashby", "url": "https://jobs.ashbyhq.com/example/engineering-123"},
        origin,
    ) is None

    adapter = AshbyApplicationAdapter()
    assert adapter.capabilities() == {
        "route_normalization": True,
        "form_metadata_extraction": True,
        "human_review_for_uncertainty": True,
        "mock_fixture_upload": True,
        "document_upload": False,
        "live_form_interaction": False,
        "submission": False,
    }


def test_mock_server_ashby_fixture_form_is_opt_in_and_rejects_post():
    with TestClient(create_mock_app()) as baseline:
        assert baseline.get("/ats/native/ashby/B").status_code == 404
        assert baseline.get("/ats/native/ashby/B/questions").status_code == 404

    with TestClient(create_mock_app(scenario="native-ashby")) as client:
        assert client.get("/ats/native/greenhouse/B").status_code == 404
        assert client.get("/ats/native/lever/B").status_code == 404
        page = client.get("/ats/native/ashby/B")
        assert page.status_code == 200
        assert page.text.count("<form") == 1
        assert 'id="ashby-job-board"' in page.text
        assert 'data-ashby-fixture="native-v1"' in page.text
        assert 'action="/ats/native/ashby/B/dry-run"' in page.text
        assert "<script" not in page.text.lower()
        assert "<iframe" not in page.text.lower()
        assert 'type="submit"' not in page.text.lower()
        for label in (
            "Name", "Email", "Country", "Phone", "Resume",
            "Cover letter", "Email",
        ):
            assert f'aria-label="{label}"' in page.text

        questions = client.get("/ats/native/ashby/B/questions")
        assert questions.status_code == 200
        assert questions.json()["template_version"] == "native-form-v1"
        assert len(questions.json()["contract_sha256"]) == 64

        rejected_post = client.post("/ats/native/ashby/B/submit", data={"application_id": "app-1"})
        assert rejected_post.status_code == 405
        assert client.get("/ats/receipts/app-1").json() == {"status": "not_found"}


@pytest.fixture
def ashby_application(tmp_path):
    store = None
    try:
        store = Store(f"sqlite:///{(tmp_path / 'ashby.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        for row in profile["answers"]:
            row["question"] = MOCK_ANSWER_SLOTS[row["id"]]
        profile_with_exact_country_marked_ordinary(store, profile)
        faults = {"posts": 0}
        server_app = create_mock_app(tmp_path / "receipts.json", scenario="native-ashby")

        @server_app.middleware("http")
        async def fault_injection(request, call_next):
            response = await call_next(request)
            content = b"".join([chunk async for chunk in response.body_iterator])
            if request.method == "POST":
                faults["posts"] += 1
            if request.method == "GET" and request.url.path.endswith("/B") and faults.get("html_change"):
                old, new = faults["html_change"]
                content = content.replace(old.encode(), new.encode())
            return Response(
                content,
                status_code=response.status_code,
                headers={key: value for key, value in response.headers.items() if key != "content-length"},
            )

        with patch("fixtures.mock_server.create_mock_app", return_value=server_app), \
                fixture_server(receipt_file=tmp_path / "receipts.json", scenario="native-ashby") as origin:
            discover(store, origin, "fixture")
            verify_discovered_jobs(store)
            job = next(row for row in store.jobs("fixture") if row["requisition"] == "B")
            app_id = prepare(store, job["id"], "fixture", tmp_path)
            record_mock_slot_reviews(store, app_id, origin)
            with TestClient(create_app(store, origin, tmp_path, operation_mode="FIXTURE")) as client:
                yield {
                    "store": store,
                    "origin": origin,
                    "root": tmp_path,
                    "app_id": app_id,
                    "client": client,
                    "job_id": job["id"],
                    "faults": faults,
                }
    finally:
        if store is not None:
            store.engine.dispose()


def execute_ashby_operation(case, operation_id):
    with patch.dict(os.environ, {
        "MJOBS_DATABASE_URL": case["store"].url,
        "MJOBS_OUTPUT_DIR": str(case["root"]),
        "MJOBS_MOCK_ORIGIN": case["origin"],
        "MJOBS_OPERATION_MODE": "FIXTURE",
    }):
        return execute_operation(operation_id)


def run_ashby_dry_run(case, request_id):
    response = case["client"].post(
        f'/profiles/fixture/applications/{case["app_id"]}/mock-run',
        json={"submit": False, "request_id": request_id},
    )
    assert response.status_code == 202, response.text
    operation_id = response.json()["operation_id"]
    execute_ashby_operation(case, operation_id)
    return case["store"].application(case["app_id"]), operation_id


def save_answers_and_reprepare(case, answers):
    current_profile = case["store"].profile("fixture")
    profile = deepcopy(PROFILE)
    profile.update(
        name=current_profile["name"],
        email=current_profile["email"],
        answers=[
            {
                key: row[key]
                for key in (
                    "id",
                    "text",
                    "source",
                    "verified",
                    "user_approved",
                    "confidence",
                    "question",
                )
                if key in row
            }
            for row in answers
        ],
        expected_version=current_profile["version"],
    )
    saved = case["client"].put("/profiles", json=profile)
    assert saved.status_code == 200, saved.text
    application = case["store"].application(case["app_id"])
    response = case["client"].post(
        f'/profiles/fixture/applications/{case["app_id"]}/reprepare',
        json={
            "expected_profile_version": saved.json()["version"],
            "expected_application_profile_version": application["profile_version"],
            "expected_document_version": application["document_version"],
            "expected_state": application["state"],
        },
    )
    assert response.status_code == 200, response.text
    reprepared = response.json()
    assert reprepared["document_version"] == application["document_version"] + 1
    assert reprepared["state"] == "PREPARED"


def test_mounted_ashby_dry_run_fills_reviewed_fields_uploads_and_reopens_receipt(ashby_application):
    case = ashby_application
    dry, operation_id = run_ashby_dry_run(case, "ashby-dry-reopened")
    assert dry["state"] == "DRY_RUN_COMPLETE", dry["trace"]
    assert case["faults"]["posts"] == 0
    assert httpx.get(case["origin"] + "/ats/receipts/" + case["app_id"]).json() == {
        "status": "not_found"
    }

    with case["store"].engine.connect() as connection:
        application = connection.execute(select(m.applications).where(
            m.applications.c.id == case["app_id"])).mappings().one()
        route = dict(connection.execute(select(m.routes).where(
            m.routes.c.id == application["route_id"])).mappings().one())
        operation = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one()
        documents = list(connection.execute(select(m.documents).where(
            m.documents.c.application_id == case["app_id"],
            m.documents.c.version == application["document_version"],
        )).mappings())
    assert operation["state"] == "COMPLETED"
    expected_doc_hashes = {row["sha256"]["pdf"] for row in documents}
    assert len(expected_doc_hashes) == 2

    case["store"].engine.dispose()
    reopened = Store(case["store"].url)
    try:
        with reopened.engine.connect() as connection:
            review = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == case["app_id"],
                m.audit.c.action == "OWNED_ATS_EXECUTION_REVIEWED",
            )).mappings().one()["payload"]
            uploads = list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == case["app_id"],
                m.audit.c.action == "APPLICATION_BROWSER_UPLOADS_VERIFIED_V1",
            )).scalars())
        assert review["submit"] is False
        assert review["request_id"] == operation_id
        assert review["route_sha256"] == _hash(route)
        assert review["contract"]["provider"] == "ashby"
        assert {row["field_key"] for row in review["contract"]["reviewed_fields"]} == set(MOCK_ANSWER_SLOTS)
        assert review["forwarding"]["upstream_origin"] == case["origin"]
        assert review["forwarding"]["routes"] == [["GET", "/ats/native/ashby/B"]]
        assert PROFILE["email"] not in json.dumps(review)
        assert len(uploads) == 1
        assert {row["sha256"] for row in uploads[0]["documents"]} == expected_doc_hashes

        history_path = f'/profiles/fixture/applications/{case["app_id"]}/attempt-history'
        with TestClient(create_app(reopened, case["origin"], case["root"],
                                   operation_mode="FIXTURE")) as client:
            request_readback = client.get(
                f'/profiles/fixture/applications/{case["app_id"]}/mock-runs/ashby-dry-reopened'
            )
            history_response = client.get(history_path)
        assert request_readback.status_code == 200, request_readback.text
        request_record = request_readback.json()
        assert request_record["operation_id"] == operation_id
        assert request_record["state"] == "COMPLETED"
        assert request_record["external_submission_enabled"] is False
        assert history_response.status_code == 200, history_response.text
        history = history_response.json()
        assert history["external_submission_enabled"] is False
        attempt = history["attempts"][0]
        assert attempt["state"] == "DRY_RUN_COMPLETE"
        assert "VALIDATE:COMPLETED" in attempt["steps"]
        assert {row["sha256"] for row in attempt["verified_uploads"]} == expected_doc_hashes
        assert attempt["native_fixture"]["provider"] == "ashby"
        assert attempt["native_fixture"]["request_id"] == operation_id
        assert attempt["native_fixture"]["route_sha256"] == _hash(route)
        assert attempt["native_fixture"]["reviewed_fields"] == review["contract"]["reviewed_fields"]
        assert PROFILE["email"] not in json.dumps(history)
        assert case["faults"]["posts"] == 0

        # Replaying the exact dry-run request ID never re-launches Playwright.
        with patch("services.applications.owned_ats_execution.sync_playwright",
                   side_effect=AssertionError("replayed browser")):
            replay_res = case["client"].post(
                f'/profiles/fixture/applications/{case["app_id"]}/mock-run',
                json={"submit": False, "request_id": "ashby-dry-reopened"},
            )
            assert replay_res.status_code == 202
            assert replay_res.json()["replayed"] is True
    finally:
        reopened.engine.dispose()


def test_ashby_rejects_submit_true_before_queue_launch_or_post(ashby_application):
    case = ashby_application
    with patch("services.applications.owned_ats_execution.sync_playwright",
               side_effect=AssertionError("browser must not launch on Ashby submit=True")):
        denied = case["client"].post(
            f'/profiles/fixture/applications/{case["app_id"]}/mock-run',
            json={"submit": True, "request_id": "ashby-submit-denied"},
        )
        assert denied.status_code == 409, denied.text
        assert denied.json()["detail"]["code"] == "OWNED_ATS_ASHBY_SUBMISSION_UNSUPPORTED"

        legacy_denied = case["client"].post(
            f'/profiles/fixture/applications/{case["app_id"]}/mock-run',
            json={"submit": True},
        )
        assert legacy_denied.status_code == 409, legacy_denied.text
        assert legacy_denied.json()["detail"]["code"] == "OWNED_ATS_ASHBY_SUBMISSION_UNSUPPORTED"

        with pytest.raises(AttemptConflict, match="OWNED_ATS_ASHBY_SUBMISSION_UNSUPPORTED"):
            apply_mock(
                case["store"],
                case["app_id"],
                case["origin"],
                case["root"],
                submit=True,
                request_id="direct-apply-mock-denied",
            )

        application = case["store"].application(case["app_id"])
        with case["store"].engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"])).mappings().one())
            operations = connection.execute(select(m.operations).where(
                m.operations.c.entity_id == case["app_id"],
                m.operations.c.kind == "APPLY_MOCK",
            )).all()
            attempts = connection.execute(select(m.attempts).where(
                m.attempts.c.application_id == case["app_id"],
            )).all()
        assert operations == []
        assert attempts == []

        with pytest.raises(OwnedATSFixtureError, match="OWNED_ATS_ASHBY_SUBMISSION_UNSUPPORTED"):
            execute_native(
                store=case["store"],
                application=application,
                route=route,
                client=type("Client", (), {"origin": case["origin"]})(),
                root=case["root"],
                profile=case["store"].profile("fixture"),
                documents=(),
                upload_snapshots={},
                preflight={"metadata_fingerprint": "0" * 64},
                attempt_id="attempt-denied",
                request_id="request-denied",
                submit=True,
                confidence=100,
                check=lambda: None,
                start_step=lambda _step: None,
                finish_step=lambda _status: None,
            )

    assert validate_native_receipt(
        case["store"],
        application,
        route,
        case["origin"],
        {"application_id": case["app_id"], "submission_count": 1},
    ) is None
    assert case["faults"]["posts"] == 0
    assert httpx.get(case["origin"] + "/ats/receipts/" + case["app_id"]).json() == {
        "status": "not_found"
    }


def test_ashby_submit_gate_preserves_other_providers_and_non_owned_query_urls():
    for route in (
        {"provider": "mock-ats", "tenant": "example", "requisition": "B",
         "url": "http://127.0.0.1:8090/ats/native/greenhouse/B"},
        {"provider": "mock-ats", "tenant": "example", "requisition": "B",
         "url": "http://127.0.0.1:8090/ats/native/lever/B"},
        {"provider": "mock-ats", "tenant": "example", "requisition": "B",
         "url": "http://127.0.0.1:8090/ats/apply/B?next=/ats/native/ashby/B"},
    ):
        _reject_ashby_submit(route, True)


def test_review_bindings_select_ashby_policy_only_for_ashby():
    controls = [
        {"tag": "input", "name": "email", "aria_label": "Custom email prompt", "input_type": "email"},
        {"tag": "input", "name": "resume", "input_type": "file"},
        {"tag": "input", "name": "cover_letter", "input_type": "file"},
    ]
    documents = []
    for kind in ("resume", "cover-letter"):
        content = b"%PDF-1.4\nsynthetic " + kind.encode()
        documents.append(snapshot_bytes(
            kind, f"{kind}-1", f"{kind}.pdf", "application/pdf",
            content, hashlib.sha256(content).hexdigest(),
        ))
    base_inputs = {
        "workspace_mode": "FIXTURE",
        "application_id": "application-1",
        "origin": "http://127.0.0.1:8765",
        "page_url": "http://127.0.0.1:8765/owned/application",
        "template": b"<form>owned fixture</form>",
        "analysis": analyze_controls(controls),
        "profile": {"id": "profile-1", "version": 3, "email": "synthetic@example.invalid", "answers": []},
        "document_version": 4,
        "documents": documents,
        "reviewed_fields": (),
    }
    routes = {
        "greenhouse": "https://boards.greenhouse.io/example/jobs/12345",
        "lever": "https://jobs.lever.co/example/01234567-89ab-cdef-0123-456789abcdef",
        "ashby": "https://jobs.ashbyhq.com/example/ashby-b",
    }
    # Hardened prompt authority rejects an unapproved custom prompt for every
    # owned provider, including Greenhouse and Lever; previously those two
    # providers accepted it because a familiar email name overrode the prompt.
    for provider in ("greenhouse", "lever", "ashby"):
        with pytest.raises(OwnedATSFixtureError, match="OWNED_ATS_FIELD_REVIEW_REQUIRED"):
            freeze_fixture(
                provider=provider,
                route={"provider": provider, "url": routes[provider]},
                **base_inputs,
            )
    reviewed_inputs = {
        **base_inputs,
        "profile": {
            **base_inputs["profile"],
            "answers": [{
                "id": "custom-email-1",
                "question": "Custom email prompt",
                "text": "Synthetic approved answer",
                "verified": True,
                "user_approved": True,
            }],
        },
        "reviewed_fields": ({"field_key": "email", "answer_id": "custom-email-1"},),
    }
    for provider in ("greenhouse", "lever", "ashby"):
        contract = freeze_fixture(
            provider=provider,
            route={"provider": provider, "url": routes[provider]},
            **reviewed_inputs,
        )
        assert contract.provider == provider
        assert [row.field_key for row in contract.reviewed_fields] == ["email"]


@pytest.mark.parametrize("change", ["unknown", "sensitive", "barrier", "invalid_control"])
def test_ashby_fails_closed_on_unknown_sensitive_barrier_and_invalid_controls(ashby_application, change):
    case = ashby_application
    if change == "unknown":
        case["faults"]["html_change"] = ('aria-label="Email" name="fixture_question"', 'aria-label="Another unapproved question" name="fixture_question"')
    elif change == "sensitive":
        case["faults"]["html_change"] = ('aria-label="Email" name="fixture_question"', 'aria-label="Social security number" name="fixture_question"')
    elif change == "barrier":
        case["faults"]["html_change"] = ("<form ", '<form data-intervention="CAPTCHA" ')
    else:
        case["faults"]["html_change"] = (
            'name="email" type="email" required',
            'name="email" type="email" pattern="cannot-match" required',
        )

    result, operation_id = run_ashby_dry_run(case, f"ashby-fail-{change}")
    assert result["state"] != "DRY_RUN_COMPLETE", result["trace"]
    assert case["faults"]["posts"] == 0
    with case["store"].engine.connect() as connection:
        operation = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one()
        manifests = connection.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == case["app_id"],
            m.audit.c.action == "APPLICATION_BROWSER_UPLOADS_VERIFIED_V1",
        )).all()
    assert operation["state"] != "COMPLETED"
    assert manifests == []


def test_ashby_unapproved_answer_requires_reviewed_resume_without_post(ashby_application):
    case = ashby_application
    answers = deepcopy(case["store"].profile("fixture")["answers"])
    save_answers_and_reprepare(case, [row for row in answers if row["id"] != "fixture_question"])
    blocked, _ = run_ashby_dry_run(case, "ashby-unapproved-answer")
    assert blocked["state"] == "REVIEW_REQUIRED"
    assert case["faults"]["posts"] == 0

    save_answers_and_reprepare(case, answers)
    refreshed, _ = run_ashby_dry_run(case, "ashby-reviewed-current-preflight")
    assert refreshed["state"] == "DRY_RUN_COMPLETE"
    base = f'/profiles/fixture/applications/{case["app_id"]}/answer-review-resumes'
    review = case["client"].get(base + "/questions/fixture_question")
    assert review.status_code == 200, review.text
    review_data = review.json()
    resumed = case["client"].post(
        base,
        json={
            "request_id": "ashby-reviewed-resume",
            "question_id": "fixture_question",
            "question_fingerprint": review_data["question"]["fingerprint"],
            "form_fingerprint": review_data["form_fingerprint"],
            "answer_id": "fixture_question",
            "expected_profile_version": case["store"].profile("fixture")["version"],
        },
    )
    assert resumed.status_code == 202, resumed.text
    execute_ashby_operation(case, resumed.json()["operation_id"])
    completed = case["client"].get(base + "/ashby-reviewed-resume")
    assert completed.status_code == 200, completed.text
    assert completed.json()["preflight"] == {"result": "PASS", "is_current": True}
    assert case["store"].application(case["app_id"])["state"] == "DRY_RUN_COMPLETE"
    assert case["faults"]["posts"] == 0
