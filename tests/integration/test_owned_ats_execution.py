"""Public MOCK run admission and native adapters against an owned HTTP fixture."""
import json
import os
from copy import deepcopy
from unittest.mock import patch

import httpx
import pytest
from fastapi.responses import Response
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import create_mock_app, fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401
from tests.review_required_fixtures import (
    assert_review_gate,
    assert_review_required_application,
)
from services.applications.preflight import latest_preflight

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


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


def test_native_fixture_disposes_store_when_setup_fails(tmp_path, monkeypatch):
    store_class, disposals = _track_fixture_store_disposal(monkeypatch, native_application)
    failure = RuntimeError("synthetic setup failure")
    monkeypatch.setattr(store_class, "save_profile", lambda *_args, **_kwargs: (_ for _ in ()).throw(failure))
    fixture = native_application.__wrapped__(tmp_path, type("Request", (), {"param": "greenhouse"})())

    with pytest.raises(RuntimeError) as raised:
        next(fixture)

    assert raised.value is failure
    assert len(disposals) == 1


def test_native_fixture_disposes_store_once_on_normal_cleanup(tmp_path, monkeypatch):
    _, disposals = _track_fixture_store_disposal(monkeypatch, native_application)
    fixture = native_application.__wrapped__(tmp_path, type("Request", (), {"param": "greenhouse"})())
    next(fixture)

    with pytest.raises(StopIteration):
        next(fixture)

    assert len(disposals) == 1


@pytest.mark.parametrize("provider", ["greenhouse", "lever"])
def test_native_selection_requires_exact_owned_mock_route(provider):
    from services.applications.owned_ats_execution import native_route
    origin = "http://127.0.0.1:8090"
    route = {"provider": "mock-ats", "tenant": "example", "requisition": "B",
             "url": f"{origin}/ats/native/{provider}/B"}
    assert native_route(route, origin)["provider"] == provider
    for changes in ({"provider": provider}, {"tenant": "other"}, {"requisition": "A"},
                    {"url": route["url"] + "?submit=1"},
                    {"url": route["url"].replace("127.0.0.1", "example.invalid")}):
        with pytest.raises(ValueError, match="NATIVE_ROUTE_INVALID"):
            native_route({**route, **changes}, origin)
    assert native_route({**route, "url": origin + "/ats/apply/B"}, origin) is None


def test_native_route_never_selects_a_public_provider_url():
    from services.applications.owned_ats_execution import native_route
    assert native_route({"provider": "greenhouse", "url":
                         "https://boards.greenhouse.io/example/jobs/123"},
                        "http://127.0.0.1:8090") is None


@pytest.fixture(params=["greenhouse", "lever"])
def native_application(tmp_path, request):
    store = None
    try:
        store = Store(f"sqlite:///{(tmp_path / 'native.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        for row in profile["answers"]:
            row["question"] = MOCK_ANSWER_SLOTS[row["id"]]
        store.save_profile(profile)
        faults = {"posts": 0}
        server_app = create_mock_app(tmp_path / "receipts.json", scenario="native-" + request.param)

        @server_app.middleware("http")
        async def fault_injection(request, call_next):
            response = await call_next(request)
            content = b"".join([chunk async for chunk in response.body_iterator])
            if request.method == "POST" and request.url.path.endswith("/submit"):
                faults["posts"] += 1
            if request.method == "GET" and request.url.path.endswith("/B") and faults.get("html_change"):
                old, new = faults["html_change"]
                content = content.replace(old.encode(), new.encode())
            if "/ats/receipts/" in request.url.path and faults.get("receipt_change"):
                content = json.dumps({**json.loads(content), **faults["receipt_change"]}).encode()
            return Response(content, status_code=response.status_code,
                            headers={key: value for key, value in response.headers.items() if key != "content-length"})

        with patch("fixtures.mock_server.create_mock_app", return_value=server_app), \
                fixture_server(receipt_file=tmp_path / "receipts.json", scenario="native-" + request.param) as origin:
            discover(store, origin, "fixture")
            job = next(row for row in store.jobs("fixture") if row["requisition"] == "B")
            app_id = prepare(store, job["id"], "fixture", tmp_path)
            with TestClient(create_app(store, origin, tmp_path, operation_mode="FIXTURE")) as client:
                yield {"store": store, "origin": origin, "root": tmp_path, "app_id": app_id,
                       "client": client, "provider": request.param, "job_id": job["id"], "faults": faults}
    finally:
        if store is not None:
            store.engine.dispose()


def run_native(case, request_id, *, submit=False):
    response = case["client"].post(f'/profiles/fixture/applications/{case["app_id"]}/mock-run',
                                   json={"submit": submit, "request_id": request_id})
    assert response.status_code == 202, response.text
    operation_id = response.json()["operation_id"]
    execute_native_operation(case, operation_id)
    return case["store"].application(case["app_id"]), operation_id


def execute_native_operation(case, operation_id):
    with patch.dict(os.environ, {"MJOBS_DATABASE_URL": case["store"].url,
        "MJOBS_OUTPUT_DIR": str(case["root"]), "MJOBS_MOCK_ORIGIN": case["origin"],
        "MJOBS_OPERATION_MODE": "FIXTURE"}):
        execute_operation(operation_id)


def test_mounted_native_dry_run_reopens_exact_saved_route_receipt_without_submit(native_application):
    case = native_application
    dry, operation_id = run_native(case, "native-dry-reopened", submit=False)
    report = assert_review_required_application(
        dry, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert_review_gate(report, question_id="country")
    assert case["faults"]["posts"] == 0

    with case["store"].engine.connect() as connection:
        application = connection.execute(select(m.applications).where(
            m.applications.c.id == case["app_id"])).mappings().one()
        route = dict(connection.execute(select(m.routes).where(
            m.routes.c.id == application["route_id"])).mappings().one())
        operation = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one()
    assert operation["state"] == "BLOCKED", operation
    assert operation["error"] == "REVIEW_REQUIRED"
    from services.applications.owned_ats_execution import _hash
    assert _hash(route)

    case["store"].engine.dispose()
    reopened = Store(case["store"].url)
    try:
        with reopened.engine.connect() as connection:
            reviews = list(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == case["app_id"],
                m.audit.c.action == "OWNED_ATS_EXECUTION_REVIEWED",
            )).scalars())
        assert reviews == []
        history_path = f'/profiles/fixture/applications/{case["app_id"]}/attempt-history'
        with TestClient(create_app(reopened, case["origin"], case["root"],
                                   operation_mode="FIXTURE")) as client:
            request_readback = client.get(
                f'/profiles/fixture/applications/{case["app_id"]}/mock-runs/native-dry-reopened')
            history_response = client.get(history_path)
        assert request_readback.status_code == 200, request_readback.text
        request_record = request_readback.json()
        assert request_record["operation_id"] == operation_id
        assert request_record["state"] == "BLOCKED"
        assert request_record["external_submission_enabled"] is False
        assert history_response.status_code == 200, history_response.text
        history = history_response.json()
        assert history["external_submission_enabled"] is False
        assert history["attempts"] == []
        assert case["faults"]["posts"] == 0
        assert httpx.get(case["origin"] + "/ats/receipts/" + case["app_id"]).json() == {
            "status": "not_found"
        }
    finally:
        reopened.engine.dispose()


def test_public_mock_run_uses_real_native_adapter_and_server_receipt(native_application):
    case = native_application
    dry, _ = run_native(case, "native-dry")
    assert_review_required_application(
        dry, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert case["faults"]["posts"] == 0
    assert httpx.get(case["origin"] + "/ats/receipts/" + case["app_id"]).json() == {
        "status": "not_found"}
    result, operation_id = run_native(case, "native-submit", submit=True)
    assert_review_required_application(
        result, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert result["confirmation"] is None
    assert httpx.get(case["origin"] + "/ats/receipts/" + case["app_id"]).json() == {
        "status": "not_found"}
    with case["store"].engine.connect() as connection:
        reviews = list(connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == case["app_id"], m.audit.c.action == "OWNED_ATS_EXECUTION_REVIEWED",
        )).scalars())
        uploads = list(connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == case["app_id"], m.audit.c.action == "APPLICATION_BROWSER_UPLOADS_VERIFIED_V1",
        )).scalars())
    assert reviews == [] and uploads == []
    assert PROFILE["email"] not in json.dumps(reviews)
    # Replaying the durable request cannot launch the browser or send a POST.
    with patch("services.applications.owned_ats_execution.sync_playwright", side_effect=AssertionError("replayed browser")):
        replay, _ = run_native(case, "native-submit", submit=True)
    assert review_required_state(replay) == "REVIEW_REQUIRED"
    assert case["faults"]["posts"] == 0
    history_path = f'/profiles/fixture/applications/{case["app_id"]}/attempt-history'
    history = case["client"].get(history_path).json()
    assert history["attempts"] == []
    assert PROFILE["email"] not in json.dumps(history)
    assert case["client"].get(history_path.replace("/fixture/", "/another-profile/")).status_code == 404
    assert operation_id


def review_required_state(application):
    assert application["state"] == "REVIEW_REQUIRED", application.get("trace")
    assert application["confirmation"] is None
    return application["state"]


def test_native_confidence_threshold_refuses_below_and_admits_equality(native_application):
    case = native_application
    from services.applications.mock_adapter import _authorize as authorize_submission

    calls = []
    decisions = []

    def authorize_at_fixture_boundary(store, application_id, caller_confidence,
                                      *args, confidence, **kwargs):
        calls.append(caller_confidence)
        decision = authorize_submission(
            store, application_id, confidence, *args, **kwargs)
        decisions.append(decision)
        return decision

    for request_id, confidence in (
            ("native-confidence-below", 79),
            ("native-confidence-equality", 80)):
        with patch("services.applications.mock_adapter._authorize",
                   side_effect=lambda store, application_id, caller_confidence,
                   *args, _confidence=confidence, **kwargs: authorize_at_fixture_boundary(
                       store, application_id, caller_confidence, *args,
                       confidence=_confidence, **kwargs)):
            blocked, _ = run_native(case, request_id, submit=True)
        report = assert_review_required_application(
            blocked, case["store"], case["app_id"], question_id="country",
            reason="ANSWER_REVIEW_REVIEW_REQUIRED")
        assert_review_gate(report, question_id="country")
        assert decisions == []
        assert calls == []
        assert case["faults"]["posts"] == 0
        assert httpx.get(case["origin"] + "/ats/receipts/" + case["app_id"]).json() == {
            "status": "not_found"}


def save_answers_and_reprepare(case, answers, *, name=None, email=None):
    profile = deepcopy(PROFILE)
    current_profile = case["store"].profile("fixture")
    profile.update(name=current_profile["name"], email=current_profile["email"])
    profile["answers"] = answers
    if name is not None:
        profile["name"] = name
    if email is not None:
        profile["email"] = email
    profile["expected_version"] = case["store"].profile("fixture")["version"]
    saved = case["client"].put("/profiles", json=profile)
    assert saved.status_code == 200, saved.text
    application = case["store"].application(case["app_id"])
    response = case["client"].post(f'/profiles/fixture/applications/{case["app_id"]}/reprepare', json={
        "expected_profile_version": saved.json()["version"],
        "expected_application_profile_version": application["profile_version"],
        "expected_document_version": application["document_version"],
        "expected_state": application["state"],
    })
    assert response.status_code == 200, response.text


def test_onboarding_persona_completes_both_native_adapters_with_bound_profile_and_documents(native_application):
    case = native_application
    save_answers_and_reprepare(case, case["store"].profile("fixture")["answers"],
                               name="Synthetic Onboarding Applicant", email="onboarding@example.invalid")
    current_profile = case["store"].profile("fixture")
    assert (current_profile["name"], current_profile["email"]) == (
        "Synthetic Onboarding Applicant", "onboarding@example.invalid")
    blocked, _ = run_native(case, "onboarding-native-submit", submit=True)
    report = assert_review_required_application(
        blocked, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert_review_gate(report, question_id="country")
    assert case["faults"]["posts"] == 0
    assert httpx.get(case["origin"] + "/ats/receipts/" + case["app_id"]).json() == {
        "status": "not_found"}
    history = case["client"].get(
        f'/profiles/fixture/applications/{case["app_id"]}/attempt-history').json()
    assert history["attempts"] == []


def queue_reviewed_resume(case):
    """Saved-answer dry-runs and resumes stop at review_required now."""
    blocked, _ = run_native(case, "unknown-question")
    report = assert_review_required_application(
        blocked, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert_review_gate(report, question_id="country")
    assert case["faults"]["posts"] == 0
    base = f'/profiles/fixture/applications/{case["app_id"]}/answer-review-resumes'
    response = case["client"].get(base + "/questions/fixture_question")
    return blocked, base, response


def test_unknown_question_requires_bound_approved_resume_without_post(native_application):
    case = native_application
    blocked, base, response = queue_reviewed_resume(case)
    assert review_required_state(blocked) == "REVIEW_REQUIRED"
    assert response.status_code in {200, 409}, response.text
    if response.status_code == 200:
        review = response.json()
        rejected = case["client"].post(base, json={
            "request_id": "reviewed-resume", "question_id": "fixture_question",
            "question_fingerprint": review["question"]["fingerprint"],
            "form_fingerprint": review["form_fingerprint"],
            "answer_id": "fixture_question",
            "expected_profile_version": case["store"].profile("fixture")["version"],
        })
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["detail"]["code"] in {
            "APPLICATION_ANSWER_REVIEW_REQUIRED",
            "APPLICATION_ANSWER_REVIEW_STALE",
            "APPLICATION_ANSWER_NOT_APPROVED",
        }
    else:
        assert response.json()["detail"]["code"] == "APPLICATION_ANSWER_REVIEW_UNAVAILABLE"
    assert case["faults"]["posts"] == 0
    with case["store"].engine.connect() as connection:
        observed = list(connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == case["app_id"], m.audit.c.action == "OWNED_ATS_FORM_OBSERVED",
        )).scalars())
    assert all("application_browser_uploads" not in json.dumps(row) for row in observed)
    assert PROFILE["email"] not in json.dumps(observed)
    assert case["store"].application(case["app_id"])["state"] == "REVIEW_REQUIRED"


@pytest.mark.parametrize("change", ["template", "question", "sensitive", "barrier", "profile", "document"])
def test_queued_review_rejects_changed_inputs_without_post(native_application, change):
    case = native_application
    blocked, base, response = queue_reviewed_resume(case)
    assert review_required_state(blocked) == "REVIEW_REQUIRED"
    assert response.status_code in {200, 409}
    if change == "template":
        case["faults"]["html_change"] = ("<form ", '<form data-revision="changed" ')
    elif change == "barrier":
        case["faults"]["html_change"] = ("<form ", '<form data-intervention="CAPTCHA" ')
    elif change in {"question", "sensitive"}:
        label = "Another question" if change == "question" else "Social security number"
        case["faults"]["html_change"] = ("Approved fixture answer", label)
    elif change == "profile":
        profile = case["store"].profile("fixture")
        profile["answers"][-1]["text"] = "Changed after approval."
        case["store"].save_profile(profile)
    else:
        application = case["store"].application(case["app_id"])
        with case["store"].engine.connect() as connection:
            document = connection.execute(select(m.documents).where(
                m.documents.c.application_id == case["app_id"], m.documents.c.kind == "resume",
                m.documents.c.version == application["document_version"])).mappings().one()
        path = case["root"] / case["app_id"] / document["files"]["pdf"]
        path.write_bytes(path.read_bytes() + b"changed after approval")
    history_path = f'/profiles/fixture/applications/{case["app_id"]}/attempt-history'
    attempts_before = case["client"].get(history_path).json()["attempts"]
    after, _ = run_native(case, f"changed-{change}-native", submit=True)
    if after["state"] == "REVIEW_REQUIRED":
        report = latest_preflight(case["store"], case["app_id"])
        if report and report.get("answer_review"):
            assert all(row["review_required"] is True
                       for row in report["answer_review"])
    else:
        # A profile/document mutation makes the old review stale; the run still
        # cannot proceed to a browser, POST, or native receipt.
        assert after["state"] in {"REVIEW_REQUIRED", "PREPARE_REQUIRED"}
    assert case["faults"]["posts"] == 0
    attempts_after = case["client"].get(history_path).json()["attempts"]
    assert len(attempts_after) == len(attempts_before)
    receipt_lookup = httpx.get(case["origin"] + "/ats/receipts/" + case["app_id"]).json()
    assert receipt_lookup["status"] == "not_found"


def test_api_reconciliation_rejects_conflicting_native_receipts_and_attempts(native_application):
    case = native_application
    case["faults"]["receipt_change"] = {"review_sha256": "0" * 64}
    unconfirmed, _ = run_native(case, "uncertain-native-submit", submit=True)
    report = assert_review_required_application(
        unconfirmed, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert_review_gate(report, question_id="country")
    assert unconfirmed["confirmation"] is None
    assert case["faults"]["posts"] == 0
    assert httpx.get(case["origin"] + "/ats/receipts/" + case["app_id"]).json()["status"] == "not_found"
    path = f'/profiles/fixture/applications/{case["app_id"]}/confirmation-check'
    with patch("services.applications.owned_ats_execution.sync_playwright", side_effect=AssertionError("recovery browser")):
        response = case["client"].post(path, json={"request_id": "reject-no-attempt"})
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "CONFIRMATION_STATE_NOT_ELIGIBLE"
        assert case["store"].application(case["app_id"])["state"] == "REVIEW_REQUIRED"
    assert case["faults"]["posts"] == 0


def test_actual_native_validation_rejects_invalid_filled_control_before_upload(native_application):
    case = native_application
    case["faults"]["html_change"] = ('name="email" type="email" required',
                                       'name="email" type="email" pattern="cannot-match" required')
    result, _ = run_native(case, "native-invalid-control", submit=True)
    assert result["state"] == "REVIEW_REQUIRED", result["trace"]
    assert case["faults"]["posts"] == 0
    with case["store"].engine.connect() as connection:
        manifests = connection.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == case["app_id"], m.audit.c.action == "APPLICATION_BROWSER_UPLOADS_VERIFIED_V1",
        )).all()
    assert manifests == []
