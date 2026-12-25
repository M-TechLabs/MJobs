"""Controlled SQLite integration proof for #145 / MJ-REQ-144 ambiguous submission."""
import base64
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
import httpx

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.applications.attempt_history import AttemptConflict, read_attempt_history
from services.applications.mock_adapter import apply_mock
from services.applications.run_requests import queue_mock_run
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.mock_admission_review_fixture import _CONFIRMATION, _PRE_REVIEW
from tests.integration.test_spine import PROFILE
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401
from tests.review_required_fixtures import assert_review_required_application

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


def _structural_controls(rows):
    """Full bounded control metadata, shaped as mock_adapter._visible_form_controls returns it.

    The structural rows are the same synthetic contract used by the current
    MOCK admission fixture, so the product's own classifier records the PASS
    receipt during apply_mock. Nothing here patches the gate or its decision.
    """
    return [{
        "question_id": None, "id": None, "name": None, "tag": None, "input_type": None,
        "required": False, "multiple": False, "repeatable": False,
        "repeatable_group": None, "repeatable_row_id": None, "repeatable_row_order": None,
        "optional": False, "optional_section_id": None, "visible": True,
        "conditional": False, **row,
    } for row in rows]


class _FakeLocator:
    def __init__(self, page, kind, target):
        self._page = page
        self._kind = kind
        self._target = target

    @property
    def first(self):
        return self

    def count(self):
        return 0 if self._kind == "selector" and self._target in (
            "[data-auth-required]", "[data-intervention]", '[data-intervention="CAPTCHA"]',
        ) else 1

    def wait_for(self, timeout=None):
        if self._kind == "selector" and self._target == "[data-confirmation]":
            raise RuntimeError("Target page, context or browser has been closed")
        return None

    def set_input_files(self, files):
        if self._kind == "label":
            self._page.uploaded[self._target] = list(files)

    def fill(self, value):
        return None

    def check(self):
        return None

    def select_option(self, label=None):
        return None

    def click(self):
        if self._kind == "role" and self._target == ("button", "Review application"):
            self._page.stage = "confirmation"
        if self._kind == "role" and self._target == ("button", "Submit mock application"):
            self._page.submit_clicked = True
            if self._page.on_submit is not None:
                self._page.on_submit()
        return None

    def evaluate(self, script, *args, **kwargs):
        if self._kind == "selector" and self._target == "form":
            if "querySelectorAll" in script:
                return self._page.structural_controls()
            return True
        if self._kind == "label" and "input.files" in script:
            files = self._page.uploaded.get(self._target, [])
            return [
                {
                    "name": item["name"],
                    "size": len(item["buffer"]),
                    "type": item["mimeType"],
                    "content": base64.b64encode(item["buffer"]).decode("ascii"),
                }
                for item in files
            ]
        return None


class _FakePage:
    def __init__(self, on_submit=None):
        self.url = ""
        self.uploaded = {}
        self.submit_clicked = False
        self.on_submit = on_submit
        self.stage = "pre_review"

    def structural_controls(self):
        rows = _PRE_REVIEW if self.stage == "pre_review" else _CONFIRMATION
        return _structural_controls(rows)

    def set_default_timeout(self, timeout_ms):
        return None

    def goto(self, url, wait_until=None, timeout=None):
        self.url = url

    def locator(self, selector):
        return _FakeLocator(self, "selector", selector)

    def get_by_label(self, label, exact=True):
        return _FakeLocator(self, "label", label)

    def get_by_role(self, role, name=None, exact=True):
        return _FakeLocator(self, "role", (role, name))


class _FakeContext:
    def __init__(self, page):
        self._page = page

    def route(self, pattern, handler):
        return None

    def new_page(self):
        return self._page

    def close(self):
        return None


class _FakeBrowser:
    def __init__(self, page):
        self._page = page

    def new_context(self, **kwargs):
        return _FakeContext(self._page)

    def close(self):
        return None


class _FakePlaywright:
    def __init__(self, page):
        self._page = page
        self.chromium = self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def launch(self, **kwargs):
        return _FakeBrowser(self._page)

    def launch_persistent_context(self, *args, **kwargs):
        return _FakeContext(self._page)


class AmbiguousSubmission145Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-ambiguous-145-")
        self.root = Path(self.temp.name)
        self.db_url = f"sqlite:///{(self.root / 'test.db').as_posix()}"
        self.store = Store(self.db_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.fixture = fixture_server()
        self.origin = self.fixture.__enter__()
        discover(self.store, self.origin, "fixture")
        self.job = next(job for job in self.store.jobs("fixture") if job["requisition"] == "B")
        self.app_id = prepare(self.store, self.job["id"], "fixture", self.root)

    def tearDown(self):
        self.fixture.__exit__(None, None, None)
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_browser_break_after_submit_persists_unconfirmed_blocks_replay_and_reconciles_missing_receipt(self):
        page = _FakePage()
        with patch("services.applications.mock_adapter.sync_playwright", return_value=_FakePlaywright(page)):
            result = apply_mock(self.store, self.app_id, self.origin, self.root,
                                submit=True, request_id="ambiguous-submit-1")
        report = assert_review_required_application(
            result, self.store, self.app_id,
            question_id="country", reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
        assert page.submit_clicked is False
        assert result["state"] == "REVIEW_REQUIRED"
        assert result["trace"][-1] == "QUESTION_PREFLIGHT_UNKNOWN"
        assert result["confirmation"] is None
        assert self.store.count("application_attempts") == 0
        history = read_attempt_history(self.store, "fixture", self.app_id)
        assert history["attempts"] == []
        assert httpx.get(self.origin + "/_test/request-counts", trust_env=False).json() == {
            "review": 0, "submit": 0}
        self.store.engine.dispose()

        reopened = Store(self.db_url)
        try:
            assert reopened.application(self.app_id)["state"] == "REVIEW_REQUIRED"
            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("No browser allowed on replay")):
                replayed = apply_mock(reopened, self.app_id, self.origin, self.root,
                                      submit=True, request_id="ambiguous-submit-1")
            assert replayed["state"] == "REVIEW_REQUIRED"
            with self.assertRaisesRegex(ValueError, "Unsafe application transition"):
                reopened.transition(self.app_id, ["SUBMISSION_UNCONFIRMED"], "SUBMITTING", "RETRY")
            with TestClient(create_app(reopened, self.origin, self.root,
                                       "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
                with patch("services.applications.mock_adapter.sync_playwright",
                           side_effect=AssertionError("No browser allowed on reconciliation")):
                    check = client.post(
                        f"/profiles/fixture/applications/{self.app_id}/confirmation-check",
                        json={"request_id": "owner-check-1"},
                    )
                self.assertEqual(check.status_code, 409, check.text)
                self.assertEqual(check.json()["detail"]["code"],
                                 "CONFIRMATION_STATE_NOT_ELIGIBLE")
            assert reopened.count("worker_operations") == 0
            assert httpx.get(self.origin + "/_test/request-counts", trust_env=False).json() == {
                "review": 0, "submit": 0}
            assert reopened.application(self.app_id)["confirmation"] is None
        finally:
            reopened.engine.dispose()

    def test_browser_break_after_server_submit_reconciles_read_only_without_resubmit(self):
        parsed_origin = urlsplit(self.origin)
        self.assertEqual(parsed_origin.scheme, "http")
        self.assertEqual(parsed_origin.hostname, "127.0.0.1")
        submitted = []

        def post_fictional_submit():
            submitted.append(True)
            response = httpx.post(
                f"{self.origin}/ats/submit/{self.job['requisition']}",
                data={
                    "application_id": self.app_id,
                    "answer": "Controlled fictional test application.",
                    "confirmed": "on",
                },
                trust_env=False,
            )
            self.assertEqual(response.status_code, 200)

        page = _FakePage(on_submit=post_fictional_submit)
        with patch("services.applications.mock_adapter.sync_playwright", return_value=_FakePlaywright(page)), \
                patch("services.applications.mock_adapter._receipt", return_value=None):
            result = apply_mock(self.store, self.app_id, self.origin, self.root,
                                submit=True, request_id="ambiguous-submit-2")
        report = assert_review_required_application(
            result, self.store, self.app_id,
            question_id="country", reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
        assert page.submit_clicked is False
        assert submitted == []
        assert result["state"] == "REVIEW_REQUIRED"
        assert self.store.count("application_attempts") == 0
        assert httpx.get(self.origin + "/_test/request-counts", trust_env=False).json() == {
            "review": 0, "submit": 0}
        self.store.engine.dispose()

        reopened = Store(self.db_url)
        try:
            with TestClient(create_app(reopened, self.origin, self.root,
                                       "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
                with patch("services.applications.mock_adapter.sync_playwright",
                           side_effect=AssertionError("No browser allowed on reconciliation")):
                    check = client.post(
                        f"/profiles/fixture/applications/{self.app_id}/confirmation-check",
                        json={"request_id": "owner-check-2"},
                    )
                self.assertEqual(check.status_code, 409, check.text)
                self.assertEqual(check.json()["detail"]["code"],
                                 "CONFIRMATION_STATE_NOT_ELIGIBLE")
            assert reopened.application(self.app_id)["state"] == "REVIEW_REQUIRED"
            assert reopened.application(self.app_id)["confirmation"] is None
            assert reopened.count("worker_operations") == 0
            assert read_attempt_history(reopened, "fixture", self.app_id)["attempts"] == []
            assert httpx.get(self.origin + "/_test/request-counts", trust_env=False).json() == {
                "review": 0, "submit": 0}
        finally:
            reopened.engine.dispose()
