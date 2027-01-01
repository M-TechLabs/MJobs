"""Unit tests for owned native fixture access barriers (MJ-REQ-142 / #143)."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from packages.domain.safety import Fact
from services.applications.application_adapter import (
    ApplicationContext,
    CurrentAutomationPolicy,
    OperationEphemeralBrowserProfile,
)
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS
from services.applications.owned_ats_execution import _observe, execute_native
from services.applications.owned_ats_fixture import OwnedATSFixtureError


class _FakeLocator:
    def __init__(self, *, count: int = 0):
        self._count = count

    def count(self):
        return self._count

    def fill(self, _value, **_kwargs):
        raise AssertionError("Must not fill after an access barrier")

    def input_value(self):
        raise AssertionError("Must not read back after an access barrier")

    def evaluate(self, *_args, **_kwargs):
        raise AssertionError("Must not evaluate form validity after an access barrier")


class _FakePage:
    def __init__(self, selectors_present: set[str] | None = None, *, on_fill=None):
        self.selectors_present = set(selectors_present or ())
        self.on_fill = on_fill
        self.url = "http://127.0.0.1:18792/ats/native/greenhouse/A"
        self.filled: dict[str, str] = {}
        self.goto_calls: list[str] = []

    def set_default_timeout(self, _timeout):
        pass

    def goto(self, url, **_kwargs):
        self.goto_calls.append(url)
        return SimpleNamespace(status=200)

    def locator(self, selector: str):
        if selector.startswith('[name="') and selector.endswith('"]'):
            field_name = selector[len('[name="'):-len('"]')]
            page = self

            class _FieldLocator:
                def fill(self, value, **_kwargs):
                    page.filled[field_name] = value
                    if page.on_fill is not None:
                        page.on_fill(field_name, page)

                def input_value(self):
                    return page.filled[field_name]

            return _FieldLocator()
        parts = [part.strip() for part in selector.split(",")]
        present = sum(1 for part in parts if part in self.selectors_present)
        return _FakeLocator(count=present)

    def content(self):
        return "<!DOCTYPE html><html><body><form></form></body></html>"


def test_observe_distinguishes_auth_required_from_intervention():
    with pytest.raises(OwnedATSFixtureError, match="OWNED_ATS_AUTH_REQUIRED"):
        _observe(_FakePage({"[data-auth-required]"}), {"provider": "greenhouse"}, lambda: None)

    with pytest.raises(OwnedATSFixtureError, match="OWNED_ATS_INTERVENTION_REQUIRED"):
        _observe(_FakePage({"[data-intervention]"}), {"provider": "greenhouse"}, lambda: None)


def test_observe_maps_adapter_auth_required_status():
    class _AuthAdapter:
        def analyze_page(self, _page, *, check=None):
            return {"status": "AUTH_REQUIRED", "reason": "LOGIN_EXPIRED", "fields": []}

    with pytest.raises(OwnedATSFixtureError, match="OWNED_ATS_AUTH_REQUIRED"):
        _observe(_FakePage(), {"provider": "greenhouse"}, lambda: None, adapter=_AuthAdapter())


class _FakeStore:
    def __init__(self, initial_state: str = "PREPARED"):
        self.state = initial_state
        self.trace: list[str] = []
        self.transitions: list[tuple[list[str], str, str]] = []
        self.engine = MagicMock()
        self._profile = None
        self._route = None
        self._documents = []

    def bind_context(self, context: ApplicationContext):
        self._profile = context.profile
        self._route = context.route
        self._documents = [context.resume, context.cover_letter]
        connect_cm = MagicMock()
        conn = MagicMock()
        connect_cm.__enter__.return_value = conn
        self.engine.connect.return_value = connect_cm
        conn.execute.side_effect = [
            SimpleNamespace(mappings=lambda: SimpleNamespace(one=lambda: self._route)),
            SimpleNamespace(mappings=lambda: self._documents),
        ] * 20

    def profile(self, _profile_id: str):
        return self._profile

    def _audit(self, *_args, **_kwargs):
        pass

    def assert_workspace_mode(self, mode: str):
        assert mode == "FIXTURE"

    def application(self, _app_id: str):
        return {
            "id": "a" * 64,
            "job_id": "job-1",
            "profile_id": "fixture",
            "profile_version": 1,
            "document_version": 1,
            "route_id": "route-1",
            "target": "MOCK",
            "state": self.state,
            "trace": list(self.trace),
        }

    def transition(self, _app_id: str, allowed, target: str, reason: str, _receipt=None):
        assert self.state in allowed, f"{self.state!r} not in {allowed!r}"
        self.transitions.append((list(allowed), target, reason))
        self.state = target
        self.trace.append(reason)


def _make_context(app_id: str, op_id: str, origin: str):
    route = {
        "id": "route-1",
        "provider": "mock-ats",
        "tenant": "example",
        "requisition": "A",
        "url": f"{origin}/ats/native/greenhouse/A",
    }
    answers = {
        slot: Fact(id=slot, text="yes", source="profile", verified=True,
                   user_approved=True, confidence=100)
        for slot in MOCK_ANSWER_SLOTS
    }
    profile = {
        "id": "fixture",
        "version": 1,
        "name": "Synthetic Applicant",
        "email": "applicant@example.invalid",
        "answers": [{"id": slot, "text": "yes", "question": label}
                    for slot, label in MOCK_ANSWER_SLOTS.items()],
    }
    return ApplicationContext(
        profile=profile,
        job={"id": "job-1"},
        route=route,
        resume={"id": "doc-r", "kind": "resume", "version": 1,
                "files": {"pdf": "resume.pdf"}, "sha256": {"pdf": "1" * 64}},
        cover_letter={"id": "doc-c", "kind": "cover-letter", "version": 1,
                      "files": {"pdf": "cover.pdf"}, "sha256": {"pdf": "2" * 64}},
        answer_bank=answers,
        browser_profile=OperationEphemeralBrowserProfile(
            operation_id=op_id, application_id=app_id,
        ),
        automation_policy=CurrentAutomationPolicy(submission_requested=False),
    )


def _run_execute_native_with_page(fake_page: _FakePage):
    app_id = "a" * 64
    op_id = "op-143"
    origin = "http://127.0.0.1:18799"
    store = _FakeStore()
    context = _make_context(app_id, op_id, origin)
    store.bind_context(context)
    steps: list[str] = []
    active = {"step": None}

    def start_step(step: str):
        active["step"] = step
        steps.append(f"{step}:STARTED")

    def finish_step(status: str):
        step = active["step"]
        if step is None:
            return
        if steps and steps[-1] == f"{step}:STARTED":
            steps[-1] = f"{step}:{status}"
        else:
            steps.append(f"{step}:{status}")
        active["step"] = None

    @contextmanager
    def fake_facade(_browser, _frozen, **_kwargs):
        class _Facade:
            def __init__(self):
                self.context = SimpleNamespace(new_page=lambda: fake_page)

            def __call__(self):
                pass

        yield _Facade()

    fake_playwright = MagicMock()
    fake_playwright.__enter__.return_value.chromium.launch.return_value = MagicMock()
    client = SimpleNamespace(origin=origin, check=lambda: None)

    with (
        patch("services.applications.owned_ats_execution.sync_playwright",
              return_value=fake_playwright),
        patch("services.applications.owned_ats_execution.open_fixture_facade",
              side_effect=fake_facade),
        patch("services.applications.owned_ats_execution.unreviewed_answer_slots",
              return_value=[]),
        patch("services.applications.owned_ats_execution.freeze_forwarding",
              return_value=SimpleNamespace()),
        patch("services.applications.owned_ats_execution.snapshot_prepared",
              return_value={"sha256": "1" * 64}),
        patch("services.applications.mock_adapter.record_captcha_observation") as record_captcha,
    ):
        result = execute_native(
            store=store,
            application=store.application(app_id),
            route=context.route,
            client=client,
            root=MagicMock(),
            profile=context.profile,
            documents=[context.resume, context.cover_letter],
            upload_snapshots={"resume": {"sha256": "1" * 64},
                              "cover-letter": {"sha256": "1" * 64}},
            preflight={"metadata_fingerprint": "f" * 64},
            attempt_id="b" * 32,
            request_id=op_id,
            submit=False,
            confidence=100,
            check=lambda: None,
            start_step=start_step,
            finish_step=finish_step,
            context=context,
        )
    return result, store, steps, record_captcha


def test_execute_native_auth_barrier_in_detect_form_preserves_progress():
    result, store, steps, record_captcha = _run_execute_native_with_page(
        _FakePage({"[data-auth-required]"})
    )
    assert result["state"] == "AUTH_REQUIRED"
    assert store.transitions == [
        (["PREPARED"], "FILLING", "NAVIGATE"),
        (["FILLING"], "AUTH_REQUIRED", "AUTH_REQUIRED"),
    ]
    assert steps == ["NAVIGATE:COMPLETED", "DETECT_FORM:FAILED"]
    record_captcha.assert_not_called()


def test_execute_native_intervention_barrier_in_detect_form_transitions_cleanly():
    result, store, steps, record_captcha = _run_execute_native_with_page(
        _FakePage({"[data-intervention]"})
    )
    assert result["state"] == "USER_INTERVENTION_REQUIRED"
    assert store.transitions == [
        (["PREPARED"], "FILLING", "NAVIGATE"),
        (["FILLING"], "USER_INTERVENTION_REQUIRED", "CHALLENGE_DETECTED"),
    ]
    assert steps == ["NAVIGATE:COMPLETED", "DETECT_FORM:FAILED"]
    record_captcha.assert_not_called()


def test_execute_native_captcha_barrier_in_detect_form_records_captcha_reason():
    result, store, steps, record_captcha = _run_execute_native_with_page(
        _FakePage({"[data-intervention]", "[data-sitekey]"})
    )
    assert result["state"] == "USER_INTERVENTION_REQUIRED"
    assert store.transitions == [
        (["PREPARED"], "FILLING", "NAVIGATE"),
        (["FILLING"], "USER_INTERVENTION_REQUIRED", "CHALLENGE_DETECTED"),
        (["USER_INTERVENTION_REQUIRED"], "USER_INTERVENTION_REQUIRED", "CAPTCHA_REQUIRED"),
    ]
    assert steps == ["NAVIGATE:COMPLETED", "DETECT_FORM:FAILED"]
    record_captcha.assert_called_once_with(
        store, "fixture", "a" * 64, detected=True)


def _run_execute_native_reviewed_page(fake_page: _FakePage, *, on_step_finish=None):
    valid_analysis = {
        "status": "PASS",
        "reason": None,
        "fields": [
            {"name": key, "aria_label": label, "sensitivity": "STANDARD", "ambiguous": False}
            for key, label in {
                "name": "Name", "email": "Email", "resume": "Resume",
                "cover_letter": "Cover letter", **MOCK_ANSWER_SLOTS,
            }.items()
        ],
    }
    client = SimpleNamespace(
        origin="http://127.0.0.1:18799",
        check=lambda: None,
        get=lambda _url: SimpleNamespace(json=lambda: {"contract_sha256": "c" * 64}),
    )
    app_id = "a" * 64
    op_id = "op-143-fill"
    store = _FakeStore()
    context = _make_context(app_id, op_id, client.origin)
    store.bind_context(context)
    steps: list[str] = []
    active = {"step": None}

    def start_step(step: str):
        active["step"] = step
        steps.append(f"{step}:STARTED")

    def finish_step(status: str):
        step = active["step"]
        if step is None:
            return
        if steps and steps[-1] == f"{step}:STARTED":
            steps[-1] = f"{step}:{status}"
        else:
            steps.append(f"{step}:{status}")
        active["step"] = None
        if on_step_finish is not None:
            on_step_finish(step, status)

    @contextmanager
    def fake_facade(_browser, _frozen, **_kwargs):
        class _Facade:
            def __init__(self):
                self.context = SimpleNamespace(new_page=lambda: fake_page)

            def __call__(self):
                pass

        yield _Facade()

    fake_playwright = MagicMock()
    fake_playwright.__enter__.return_value.chromium.launch.return_value = MagicMock()

    @dataclass(frozen=True)
    class _FakeForwarding:
        application_id: str = app_id

    @dataclass(frozen=True)
    class _FakeContract:
        application_id: str = app_id
        provider: str = "greenhouse"
        route_url: str = "https://boards.greenhouse.io/example/jobs/1001"
        route_sha256: str = "d" * 64
        origin: str = "http://127.0.0.1:18792"
        page_url: str = fake_page.url
        template_sha256: str = "e" * 64
        analysis_sha256: str = "f" * 64
        profile_id: str = "fixture"
        profile_version: int = 1
        profile_sha256: str = "1" * 64
        document_version: int = 1
        documents: tuple = ()
        reviewed_fields: tuple = ()

    with (
        patch("services.applications.owned_ats_execution.sync_playwright",
              return_value=fake_playwright),
        patch("services.applications.owned_ats_execution.open_fixture_facade",
              side_effect=fake_facade),
        patch("services.applications.owned_ats_execution.unreviewed_answer_slots",
              return_value=[]),
        patch("services.applications.owned_ats_execution.freeze_forwarding",
              return_value=_FakeForwarding()),
        patch("services.applications.owned_ats_execution._observe",
              return_value=("<form></form>", valid_analysis, {"provider": "greenhouse"}, {})),
        patch("services.applications.owned_ats_execution.questionnaire_fingerprint",
              return_value="f" * 64),
        patch("services.applications.owned_ats_execution.snapshot_prepared",
              return_value={"sha256": "1" * 64}),
        patch("services.applications.owned_ats_execution.freeze_fixture",
              return_value=_FakeContract()),
    ):
        result = execute_native(
            store=store,
            application=store.application(app_id),
            route=context.route,
            client=client,
            root=MagicMock(),
            profile=context.profile,
            documents=[context.resume, context.cover_letter],
            upload_snapshots={"resume": {"sha256": "1" * 64},
                              "cover-letter": {"sha256": "1" * 64}},
            preflight={"metadata_fingerprint": "f" * 64},
            attempt_id="b" * 32,
            request_id=op_id,
            submit=False,
            confidence=100,
            check=lambda: None,
            start_step=start_step,
            finish_step=finish_step,
            context=context,
        )

    return result, store, steps


def test_execute_native_auth_barrier_during_fill_contact_preserves_completed_steps():
    def expire_on_name(_field, page):
        page.selectors_present.add("[data-auth-required]")

    fake_page = _FakePage(on_fill=expire_on_name)
    result, _store, steps = _run_execute_native_reviewed_page(fake_page)

    assert result["state"] == "AUTH_REQUIRED"
    assert steps == [
        "NAVIGATE:COMPLETED",
        "DETECT_FORM:COMPLETED",
        "FILL_CONTACT:FAILED",
    ]
    assert "email" not in fake_page.filled


def test_execute_native_auth_barrier_in_upload_resume_blocks_upload_and_preserves_progress():
    fake_page = _FakePage()

    def expire_after_fill_contact(step, status):
        if step == "FILL_CONTACT" and status == "COMPLETED":
            fake_page.selectors_present.add("[data-auth-required]")

    with patch(
        "services.applications.owned_ats_execution.prepare_reviewed_fixture"
    ) as prepare_reviewed_fixture:
        result, store, steps = _run_execute_native_reviewed_page(
            fake_page, on_step_finish=expire_after_fill_contact,
        )

    assert result["state"] == "AUTH_REQUIRED"
    assert store.transitions == [
        (["PREPARED"], "FILLING", "NAVIGATE"),
        (["FILLING"], "AUTH_REQUIRED", "AUTH_REQUIRED"),
    ]
    assert steps == [
        "NAVIGATE:COMPLETED",
        "DETECT_FORM:COMPLETED",
        "FILL_CONTACT:COMPLETED",
        "UPLOAD_RESUME:FAILED",
    ]
    assert set(fake_page.filled) == {"name", "email"}
    prepare_reviewed_fixture.assert_not_called()
