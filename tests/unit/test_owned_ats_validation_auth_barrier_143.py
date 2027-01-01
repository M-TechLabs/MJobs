"""Offline regression for AUTH_REQUIRED immediately before owned ATS validation."""
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests.unit.test_owned_ats_auth_barrier_143 import (
    _FakePage,
    _FakeStore,
    _make_context,
)
from services.applications.owned_ats_execution import execute_native
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS


def _run_reviewed_validation_page(fake_page, *, on_step_finish):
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
    op_id = "op-143-validation"
    store = _FakeStore()
    context = _make_context(app_id, op_id, client.origin)
    store.bind_context(context)
    steps = []
    active = {"step": None}

    def start_step(step):
        active["step"] = step
        steps.append(f"{step}:STARTED")

    def finish_step(status):
        step = active["step"]
        if step is None:
            return
        steps[-1] = f"{step}:{status}"
        active["step"] = None
        on_step_finish(step, status)

    @contextmanager
    def fake_facade(_browser, _frozen, **_kwargs):
        class _Facade:
            context = SimpleNamespace(new_page=lambda: fake_page)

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


def test_execute_native_auth_barrier_after_upload_blocks_validation_and_preserves_progress():
    fake_page = _FakePage()

    def expire_after_upload(step, status):
        if step == "UPLOAD_RESUME" and status == "COMPLETED":
            fake_page.selectors_present.add("[data-auth-required]")

    with (
        patch(
            "services.applications.owned_ats_execution.prepare_reviewed_fixture",
            return_value={"documents": []},
        ) as prepare_reviewed_fixture,
        patch("services.applications.owned_ats_execution.record_verified_uploads") as record_verified_uploads,
    ):
        result, store, steps = _run_reviewed_validation_page(
            fake_page, on_step_finish=expire_after_upload,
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
        "UPLOAD_RESUME:COMPLETED",
        "VALIDATE:FAILED",
    ]
    prepare_reviewed_fixture.assert_called_once()
    record_verified_uploads.assert_called_once()
