"""Controlled SQLite integration proof for #145 / MJ-REQ-144 ambiguous submission."""
import base64
import hashlib
import re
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
from services.applications.mock_adapter import MOCK_FORM_MATCH_SELECTORS, apply_mock
from services.applications.run_requests import queue_mock_run
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import (
    approve_held_mock_question_from_owner_screen,
    record_ordinary_mock_slot_reviews,
)
from tests.integration.mock_admission_review_fixture import _CONFIRMATION, _PRE_REVIEW
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


# Visible labels the mock ATS form renders for each fixture control name
# (see fixtures/mock_server.py). The ordered form matcher reads these labels.
_MOCK_FORM_LABELS = {
    "name": "Name", "email": "Email", "resume": "Resume", "cover": "Cover letter",
    "supporting": "Supporting documents", "country": "Country",
    "remote": "Remote role", "reviewed": "Documents reviewed",
    "application_id": "Application ID", "answer": "Approved fixture answer",
    "confirmed": "Confirm fictional test submission",
}

# This submission fixture exercises the owner-approved Country question, so
# its rendered main form must include the Country control present in the mock
# ATS. The shared admission fixture intentionally remains ordinary-only.
_OWNER_APPROVED_PRE_REVIEW = [
    *_PRE_REVIEW,
    {"name": "country", "tag": "select", "input_type": "select-one", "required": True,
     "multiple": False},
]


def _adapter_fields_for(name):
    """Fields whose adapter-bound selector matches this control name."""
    marker = '[name="%s"]' % name
    return [field_id for field_id, selector in MOCK_FORM_MATCH_SELECTORS.items()
            if selector.endswith(marker)]


def _structural_controls(rows):
    """Bounded control metadata, shaped as mock_adapter._visible_form_controls returns it.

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


def _matcher_controls(rows):
    """Controls shaped as the ordered form matcher's extraction script returns them.

    Each control carries the same label and adapter-selector evidence the real
    mock form exposes; the matcher's own validation and resolver decide the rest.
    """
    controls = []
    for index, row in enumerate(rows):
        name = row["name"]
        controls.append({
            "control_id": "control-%d" % index, "control_index": index,
            "tag": row["tag"], "input_type": row["input_type"],
            "name": name, "id": row.get("id"), "role": None,
            "labels": [_MOCK_FORM_LABELS[name]] if name in _MOCK_FORM_LABELS else [],
            "adapter_fields": _adapter_fields_for(name),
        })
    return controls


class _FakeLocator:
    def __init__(self, page, kind, target):
        self._page = page
        self._kind = kind
        self._target = target

    def _control_name(self):
        """Control name for label or ``[name=...]`` locators; None otherwise."""
        if self._kind == "label":
            return self._target
        match = re.search(r'\[name="([^"]+)"\]', self._target) if self._kind == "selector" else None
        return match.group(1) if match else None

    def _control(self):
        name = self._control_name()
        for row in self._page.current_rows():
            if row["name"] == name:
                return row
        return None

    @property
    def first(self):
        return self

    def count(self):
        return 0 if self._kind == "selector" and self._target in (
            "[data-auth-required]", "[data-intervention]", '[data-intervention="CAPTCHA"]',
            "[data-sitekey]", 'iframe[src*="captcha" i]', 'iframe[src*="turnstile" i]',
            'iframe[src*="challenges.cloudflare.com" i]', '[class*="captcha" i]',
            '[id*="captcha" i]', "[data-cf-chl]", '[class*="challenge" i]',
            '[id*="challenge" i]',
        ) else 1

    def input_value(self):
        control_name = self._control_name()
        if control_name == "name":
            return PROFILE["name"]
        if control_name == "email":
            return PROFILE["email"]
        return ""

    def wait_for(self, timeout=None):
        if self._kind == "selector" and self._target == "[data-confirmation]":
            raise RuntimeError("Target page, context or browser has been closed")
        return None

    def set_input_files(self, files):
        name = self._control_name()
        if name is not None:
            self._page.uploaded[name] = list(files)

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
            if "contract" in script:
                return _matcher_controls(self._page.current_rows())
            if "querySelectorAll" in script:
                return self._page.structural_controls()
            return True
        if self._kind in ("label", "selector") and "getClientRects" in script:
            row = self._control()
            if row is None:
                return None
            return {
                "tag": row["tag"], "input_type": row["input_type"], "name": row["name"],
                "id": row.get("id"), "visible": True,
            }
        if self._kind in ("label", "selector") and "input.files" in script:
            name = self._control_name()
            files = self._page.uploaded.get(name, [])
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

    def current_rows(self):
        return _OWNER_APPROVED_PRE_REVIEW if self.stage == "pre_review" else _CONFIRMATION

    def structural_controls(self):
        return _structural_controls(self.current_rows())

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
        verify_discovered_jobs(self.store)
        self.job = next(job for job in self.store.jobs("fixture") if job["requisition"] == "B")
        self.app_id = prepare(self.store, self.job["id"], "fixture", self.root)
        record_ordinary_mock_slot_reviews(self.store, self.app_id, self.origin)

    def tearDown(self):
        self.fixture.__exit__(None, None, None)
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_browser_break_after_submit_persists_unconfirmed_blocks_replay_and_reconciles_missing_receipt(self):
        page = _FakePage()
        with patch("services.applications.mock_adapter.sync_playwright", return_value=_FakePlaywright(page)):
            with self.assertRaisesRegex(RuntimeError, "Target page, context or browser has been closed"):
                approve_held_mock_question_from_owner_screen(
                    self.store, self.app_id, self.origin, self.root,
                    submit=True,
                )

        self.assertTrue(page.submit_clicked)
        application = self.store.application(self.app_id)
        self.assertEqual(application["state"], "SUBMISSION_UNCONFIRMED")
        self.assertIn("SUBMIT", application["trace"])
        self.assertEqual(application["trace"][-1], "RECONCILE_CONFIRMATION")
        history = read_attempt_history(self.store, "fixture", self.app_id)
        self.assertEqual(len(history["attempts"]), 1)
        self.assertEqual(history["attempts"][0]["state"], "SUBMISSION_UNCONFIRMED")
        self.assertIn("SUBMIT:COMPLETED", history["attempts"][0]["steps"])
        self.assertIn("VERIFY_CONFIRMATION:FAILED", history["attempts"][0]["steps"])
        self.store.engine.dispose()

        reopened = Store(self.db_url)
        try:
            self.assertEqual(reopened.application(self.app_id)["state"], "SUBMISSION_UNCONFIRMED")
            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("No browser allowed on replay")):
                replayed = apply_mock(reopened, self.app_id, self.origin, self.root,
                                      submit=True, request_id="ambiguous-submit-1")
            self.assertEqual(replayed["state"], "SUBMISSION_UNCONFIRMED")
            with self.assertRaisesRegex(AttemptConflict, "RECONCILIATION_REQUIRED"):
                queue_mock_run(reopened, "fixture", self.app_id, submit=True, request_id="blind-retry-1")
            with self.assertRaisesRegex(ValueError, "SUBMISSION_UNCONFIRMED"):
                reopened.transition(self.app_id, ["SUBMISSION_UNCONFIRMED"], "SUBMITTING", "RETRY")

            with TestClient(create_app(reopened, self.origin, self.root,
                                       "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
                with patch("services.applications.mock_adapter.sync_playwright",
                           side_effect=AssertionError("No browser allowed on reconciliation")):
                    check = client.post(
                        f"/profiles/fixture/applications/{self.app_id}/confirmation-check",
                        json={"request_id": "owner-check-1"},
                    )
                self.assertEqual(check.status_code, 200, check.text)
                body = check.json()
                self.assertEqual(body["status"], "NO_VERIFIED_RECEIPT")
                self.assertEqual(body["application_state"], "SUBMISSION_UNCONFIRMED")
                self.assertFalse(body["browser_started"])
                self.assertFalse(body["submission_attempted"])
                self.assertEqual(body["provider_method"], "GET")
                replay_check = client.post(
                    f"/profiles/fixture/applications/{self.app_id}/confirmation-check",
                    json={"request_id": "owner-check-1"},
                )
                self.assertEqual(replay_check.status_code, 200, replay_check.text)
                self.assertEqual(replay_check.json(), {**body, "replayed": True})
                latest = client.get(
                    f"/profiles/fixture/applications/{self.app_id}/confirmation-check/latest"
                )
                self.assertEqual(latest.status_code, 200, latest.text)
                self.assertEqual(latest.json()["result"], {**body, "replayed": True})

            with self.assertRaisesRegex(AttemptConflict, "RECONCILIATION_REQUIRED"):
                queue_mock_run(reopened, "fixture", self.app_id, submit=True, request_id="blind-retry-2")
            self.assertEqual(reopened.count("worker_operations"), 0)
            self.assertEqual(httpx.get(self.origin + "/_test/request-counts", trust_env=False).json(),
                             {"review": 0, "submit": 0})
        finally:
            reopened.engine.dispose()

    def test_browser_break_after_server_submit_reconciles_read_only_without_resubmit(self):
        parsed_origin = urlsplit(self.origin)
        self.assertEqual(parsed_origin.scheme, "http")
        self.assertEqual(parsed_origin.hostname, "127.0.0.1")

        def post_fictional_submit():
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
            with self.assertRaisesRegex(RuntimeError, "Target page, context or browser has been closed"):
                approve_held_mock_question_from_owner_screen(
                    self.store, self.app_id, self.origin, self.root,
                    submit=True,
                )

        self.assertEqual(self.store.application(self.app_id)["state"], "SUBMISSION_UNCONFIRMED")
        original_history = read_attempt_history(self.store, "fixture", self.app_id)
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts", trust_env=False).json(),
                         {"review": 0, "submit": 1})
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
                self.assertEqual(check.status_code, 200, check.text)
                body = check.json()
                self.assertEqual(body["status"], "CONFIRMED")
                self.assertEqual(body["application_state"], "CONFIRMED")
                self.assertTrue(body["provider_receipt_verified"])
                self.assertFalse(body["browser_started"])
                self.assertFalse(body["submission_attempted"])
                self.assertEqual(body["provider_method"], "GET")
                replay_check = client.post(
                    f"/profiles/fixture/applications/{self.app_id}/confirmation-check",
                    json={"request_id": "owner-check-2"},
                )
                self.assertEqual(replay_check.status_code, 200, replay_check.text)
                self.assertEqual(replay_check.json(), {**body, "replayed": True})
                latest = client.get(
                    f"/profiles/fixture/applications/{self.app_id}/confirmation-check/latest"
                )
                self.assertEqual(latest.status_code, 200, latest.text)
                self.assertEqual(latest.json()["result"], {**body, "replayed": True})
            self.assertEqual(reopened.application(self.app_id)["state"], "CONFIRMED")
            self.assertEqual(read_attempt_history(reopened, "fixture", self.app_id), original_history)
            self.assertEqual(httpx.get(self.origin + "/_test/request-counts", trust_env=False).json(),
                             {"review": 0, "submit": 1})
            with self.assertRaisesRegex(AttemptConflict, "APPLICATION_ALREADY_CONFIRMED"):
                queue_mock_run(reopened, "fixture", self.app_id, submit=True, request_id="no-resubmit-after-confirm")
        finally:
            reopened.engine.dispose()
