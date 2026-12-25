"""Mounted consent -> durable outbox -> fresh worker -> synthetic browser/reload."""
import copy
import inspect
import os
import time
from contextlib import contextmanager
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select, update
from services.applications.mock_adapter import FixtureMockBrowserSession, apply_mock

import httpx
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from services.applications.attempt_history import read_attempt_history
from tests.browser import test_mock_run_controls as flow
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401
from tests.answer_approval_fixtures import approved_preflight

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


_THREAD_ERROR_CLASS_ENUMS = {
    ("playwright._impl._errors", "Error"): "PLAYWRIGHT_ERROR",
    ("playwright._impl._errors", "TargetClosedError"): "PLAYWRIGHT_TARGET_CLOSED",
    ("playwright._impl._errors", "TimeoutError"): "PLAYWRIGHT_TIMEOUT",
    ("builtins", "TimeoutError"): "TIMEOUT_ERROR",
    ("services.applications.browser_profiles", "BrowserProfileUnsafe"): "BROWSER_PROFILE_UNSAFE",
    ("builtins", "ValueError"): "VALUE_ERROR",
    ("builtins", "KeyError"): "KEY_ERROR",
    ("builtins", "TypeError"): "TYPE_ERROR",
    ("builtins", "AttributeError"): "ATTRIBUTE_ERROR",
    ("builtins", "RuntimeError"): "RUNTIME_ERROR",
    ("builtins", "LaunchRefused"): "LAUNCH_REFUSED",
    ("builtins", "IndexError"): "INDEX_ERROR",
    ("builtins", "OSError"): "OS_ERROR",
    ("builtins", "PermissionError"): "PERMISSION_ERROR",
    ("builtins", "FileNotFoundError"): "FILE_NOT_FOUND_ERROR",
    ("builtins", "AssertionError"): "ASSERTION_ERROR",
    ("builtins", "NotImplementedError"): "NOT_IMPLEMENTED_ERROR",
    ("builtins", "MemoryError"): "MEMORY_ERROR",
    ("builtins", "Exception"): "EXCEPTION",
    ("services.applications.rehearsal_store", "RehearsalStoreError"): "REHEARSAL_STORE_ERROR",
    ("services.applications.errors", "ApplicationValidationError"): "APPLICATION_VALIDATION_ERROR",
    ("services.documents.errors", "PreparationError"): "DOCUMENT_PREPARATION_ERROR",
    ("fixtures.company_monitoring_stack", "FixtureError"): "FIXTURE_ERROR",
    ("greenlet", "error"): "GREENLET_ERROR",
    ("json", "JSONDecodeError"): "JSON_DECODE_ERROR",
    ("sqlalchemy.exc", "SQLAlchemyError"): "SQLALCHEMY_ERROR",
    ("sqlalchemy.exc", "OperationalError"): "SQLALCHEMY_OPERATIONAL_ERROR",
    ("sqlalchemy.exc", "IntegrityError"): "SQLALCHEMY_INTEGRITY_ERROR",
    ("httpx", "HTTPError"): "HTTPX_ERROR",
}


def _thread_error_enum(error):
    kind = type(error)
    return _THREAD_ERROR_CLASS_ENUMS.get((kind.__module__, kind.__qualname__), "OTHER")


# Ranges are located by source text inside apply_mock, so that edits elsewhere in
# the adapter cannot shift them. A missing anchor fails at import.
_APPLY_MOCK_SOURCE, _APPLY_MOCK_FIRST_LINE = inspect.getsourcelines(apply_mock)


def _apply_mock_line(anchor, after=0):
    """Return the file line of the first apply_mock line past `after` holding anchor."""
    for lineno, text in enumerate(_APPLY_MOCK_SOURCE, _APPLY_MOCK_FIRST_LINE):
        if lineno > after and anchor in text:
            return lineno
    raise LookupError("apply_mock anchor not found: " + anchor)


def _stage_ranges():
    starts, after = [], 0
    # (stage, anchor, offset from the anchor line to the first line of the stage)
    for stage, anchor, offset in (
        ("PRE_CONTEXT", "def apply_mock(", 0),
        ("PROFILE_LAUNCH", "with sync_playwright() as playwright:", 0),
        ("CONTEXT_SETUP", "services.applications.browser_profile_metadata import", -2),
        ("NAVIGATE", 'start_step("NAVIGATE")', 0),
        ("DETECT_FORM", 'start_step("DETECT_FORM")', 0),
        ("UPLOAD_DOCUMENTS", 'start_step("UPLOAD_RESUME")', 0),
        ("FILL_CONTACT", 'start_step("FILL_CONTACT")', 0),
        ("FORM_DYNAMIC", 'start_step("FILL_LOCATION")', 0),
        ("ANSWER_STANDARD", 'start_step("ANSWER_STANDARD")', 0),
        ("UPLOAD_RECHECK", "# Recheck after every autofill event", -1),
        ("REVIEW_FORM", "# Capture only the bounded, visible, enabled structural", 0),
        ("ANSWER_CUSTOM", 'start_step("ANSWER_CUSTOM")', 0),
        ("VALIDATE", 'start_step("VALIDATE")', 0),
        ("SUBMIT", "# The operation deadline may expire", 0),
        ("VERIFY_CONFIRMATION", 'start_step("VERIFY_CONFIRMATION")', 0),
        ("FAILURE_HANDLING", "handle_browser_failure(error)", -1),
        ("TERMINAL_CLOSE", "finally:", 0),
    ):
        after = _apply_mock_line(anchor, after)
        starts.append((after + offset, stage))
    ends = [first - 1 for first, _ in starts[1:]]
    ends.append(_APPLY_MOCK_FIRST_LINE + len(_APPLY_MOCK_SOURCE) - 1)
    return tuple((first, last, stage) for (first, stage), last in zip(starts, ends))


_THREAD_ERROR_STAGE_RANGES = _stage_ranges()

_THREAD_ERROR_STAGE_ENUMS = (
    "PRE_CONTEXT", "PROFILE_LAUNCH", "CONTEXT_SETUP", "NAVIGATE", "DETECT_FORM",
    "UPLOAD_DOCUMENTS", "FILL_CONTACT", "FORM_DYNAMIC", "ANSWER_STANDARD",
    "UPLOAD_RECHECK", "REVIEW_FORM", "ANSWER_CUSTOM", "VALIDATE", "SUBMIT",
    "VERIFY_CONFIRMATION", "FAILURE_HANDLING", "TERMINAL_CLOSE", "OTHER",
)


def _thread_error_stage_from_frames(frames):
    for is_apply_mock, lineno in reversed(frames):
        if not is_apply_mock:
            continue
        for first, last, stage in _THREAD_ERROR_STAGE_RANGES:
            if first <= lineno <= last:
                return stage
        return "OTHER"
    return "OTHER"


def _thread_error_stage(error):
    frames = []
    tb = getattr(error, "__traceback__", None)
    while tb is not None:
        frame = tb.tb_frame
        frames.append((frame.f_code is apply_mock.__code__, tb.tb_lineno))
        tb = tb.tb_next
    return _thread_error_stage_from_frames(frames)


def _site_ranges():
    record_first = _apply_mock_line("services.applications.browser_profile_metadata import") - 1
    record_last = _apply_mock_line("record_execution_context_opened(", record_first)
    route = _apply_mock_line("context.route(", record_last)
    new_page = _apply_mock_line("context.new_page()", route)
    subscribe = _apply_mock_line("subscribe_debug_events(", new_page)
    timeout = _apply_mock_line("page.set_default_timeout(", subscribe)
    return (
        (record_first, record_last, "RECORD_CONTEXT"),
        (route, route, "ROUTE_REGISTRATION"),
        (new_page, new_page, "NEW_PAGE"),
        (timeout, timeout, "DEFAULT_TIMEOUT"),
    )


_THREAD_ERROR_SITE_RANGES = _site_ranges()

_THREAD_ERROR_SITE_ENUMS = (
    "RECORD_CONTEXT", "ROUTE_REGISTRATION", "NEW_PAGE", "DEFAULT_TIMEOUT", "OTHER",
)

_THREAD_ERROR_MESSAGE_PATTERNS = (
    "PID_THREAD_PRESSURE", "SHARED_MEMORY", "TARGET_CLOSED", "TRANSPORT_PERMISSION", "OTHER",
)


def _thread_error_site_from_frames(frames):
    for is_apply_mock, lineno in reversed(frames):
        if not is_apply_mock:
            continue
        for first, last, site in _THREAD_ERROR_SITE_RANGES:
            if first <= lineno <= last:
                return site
        return "OTHER"
    return "OTHER"


def _thread_error_site(error):
    frames = []
    tb = getattr(error, "__traceback__", None)
    while tb is not None:
        frame = tb.tb_frame
        frames.append((frame.f_code is apply_mock.__code__, tb.tb_lineno))
        tb = tb.tb_next
    return _thread_error_site_from_frames(frames)


def _thread_error_message_pattern(error):
    try:
        parts = []
        args = getattr(error, "args", ())
        if isinstance(args, (tuple, list)):
            parts = [part for part in args if isinstance(part, str)]
        if not parts:
            parts = [str(error)]
        text = " ".join(parts).lower()
    except Exception:
        return "OTHER"
    for token in (
        "target page, context or browser has been closed", "target closed",
        "browser has been closed", "page has been closed", "context has been closed",
    ):
        if token in text:
            return "TARGET_CLOSED"
    for token in (
        "shared memory", "/dev/shm", "no space left on device", "enospc", "bus error",
        "out of memory", "cannot allocate memory", "memory allocation", "enomem",
    ):
        if token in text:
            return "SHARED_MEMORY"
    for token in (
        "resource temporarily unavailable", "pthread_create", "can't start new thread",
        "cannot start new thread", "thread creation", "fork failed", "fork:",
        "unable to create thread", "too many processes", "pids",
    ):
        if token in text:
            return "PID_THREAD_PRESSURE"
    for token in (
        "permission denied", "operation not permitted", "access denied", "eacces", "eperm",
        "transport", "protocol error", "connection closed", "connection reset", "broken pipe",
        "econnreset", "epipe", "connection refused", "failed to connect", "pipe closed", "socket",
    ):
        if token in text:
            return "TRANSPORT_PERMISSION"
    return "OTHER"


_CGROUP_ROOT = "/sys/fs/cgroup"
_CGROUP_READ_BOUND = 256
_CGROUP_MAX_PIDS = 100000
_CGROUP_MAX_EVENTS = 1 << 20
_CGROUP_MAX_SHM_MIB = 1 << 20


def _cgroup_read_bytes(path):
    try:
        with open(path, "rb") as handle:
            return handle.read(_CGROUP_READ_BOUND)
    except Exception:
        return None


def _cgroup_scalar(path, key=None, maximum=_CGROUP_MAX_EVENTS):
    raw = _cgroup_read_bytes(path)
    if raw is None:
        return -1
    try:
        text = raw.decode("ascii", "strict")
    except Exception:
        return -1
    if key is None:
        token = text.strip()
    else:
        token = None
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == key:
                token = parts[1]
                break
        if token is None:
            return -1
    if not token.isdigit() or len(token) > 12:
        return -1
    try:
        value = int(token)
    except Exception:
        return -1
    return value if 0 <= value <= maximum else -1


def _cgroup_shm_free_mib():
    statvfs = getattr(os, "statvfs", None)
    if not callable(statvfs):
        return -1
    try:
        v = statvfs("/dev/shm")
        value = (v.f_bavail * v.f_frsize) // 1048576
        return min(max(int(value), 0), _CGROUP_MAX_SHM_MIB)
    except Exception:
        return -1


def _cgroup_snapshot():
    return {
        "pids_current": _cgroup_scalar(_CGROUP_ROOT + "/pids.current", maximum=_CGROUP_MAX_PIDS),
        "pids_events_max": _cgroup_scalar(_CGROUP_ROOT + "/pids.events", "max"),
        "memory_events_max": _cgroup_scalar(_CGROUP_ROOT + "/memory.events", "max"),
        "memory_events_oom_kill": _cgroup_scalar(_CGROUP_ROOT + "/memory.events", "oom_kill"),
        "shm_free_mib": _cgroup_shm_free_mib(),
    }


def _sample_worker_resources(worker, timeout_seconds=90):
    start = time.monotonic()
    initial = _cgroup_snapshot()
    peak_pids = initial["pids_current"]
    shm_min = initial["shm_free_mib"]
    while worker.is_alive() and time.monotonic() - start < timeout_seconds:
        snap = _cgroup_snapshot()
        if snap["pids_current"] >= 0:
            peak_pids = snap["pids_current"] if peak_pids < 0 else max(peak_pids, snap["pids_current"])
        if snap["shm_free_mib"] >= 0:
            shm_min = snap["shm_free_mib"] if shm_min < 0 else min(shm_min, snap["shm_free_mib"])
        time.sleep(0.02)
    remaining = max(0.0, timeout_seconds - (time.monotonic() - start))
    worker.join(timeout=remaining)
    final = _cgroup_snapshot()
    if final["pids_current"] >= 0:
        peak_pids = final["pids_current"] if peak_pids < 0 else max(peak_pids, final["pids_current"])
    if final["shm_free_mib"] >= 0:
        shm_min = final["shm_free_mib"] if shm_min < 0 else min(shm_min, final["shm_free_mib"])
    return {
        "pids_current_peak": peak_pids,
        "pids_events_max_initial": initial["pids_events_max"],
        "pids_events_max_final": final["pids_events_max"],
        "memory_events_max_initial": initial["memory_events_max"],
        "memory_events_max_final": final["memory_events_max"],
        "memory_events_oom_kill_initial": initial["memory_events_oom_kill"],
        "memory_events_oom_kill_final": final["memory_events_oom_kill"],
        "shm_free_mib_min": shm_min,
    }


def _thread_error_diagnostic_message(error, resources):
    return (
        "THREAD_INSPECTION_ERROR:"
        f"{_thread_error_enum(error)}:{_thread_error_stage(error)}:{_thread_error_site(error)}:"
        f"{_thread_error_message_pattern(error)}:CG:"
        f"{resources['pids_current_peak']}:{resources['pids_events_max_initial']}:"
        f"{resources['pids_events_max_final']}:{resources['memory_events_max_initial']}:"
        f"{resources['memory_events_max_final']}:{resources['memory_events_oom_kill_initial']}:"
        f"{resources['memory_events_oom_kill_final']}:{resources['shm_free_mib_min']}"
    )

def _release_outer_browser(test):
    # Preserve in-memory browser-local state, then close the harness-owned outer Chromium
    # so the worker's own sanctioned launch is the only browser alive during the bounded wait.
    test.close_browser_ui(preserve_state=True)


def _reopen_outer_ui(test):
    # Reopen the real MJobs UI through the harness's shared browser helpers, which restore the
    # preserved in-memory storage state. Locators are reacquired from the new page afterwards.
    test.open_browser_ui()
    test.open_application()

class ConditionalControlIdentityTests(unittest.TestCase):
    def test_replaced_control_cannot_inherit_inspected_identity(self):
        from services.applications.mock_adapter import _visible_form_controls
        from services.applications.mock_dynamic_review import observed_controls
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                for mutation in ["node.name = 'unreviewed'", "node.id = 'replacement'",
                                 "node.required = false", "node.multiple = true", "node.disabled = true",
                                 "node.style.display = 'none'", "node.setAttribute('data-mjobs-dynamic-field', '')"]:
                    with self.subTest(mutation=mutation):
                        page.set_content('<form><label for="region">State or province</label>'
                            '<select id="region" name="region" required data-mjobs-question-id="region">'
                            '<option value="">Choose</option><option>Oklahoma</option></select></form>')
                        inspected = _visible_form_controls(page)
                        page.locator('select').evaluate('node => { ' + mutation + '; }')
                        self.assertEqual(observed_controls(page, inspected), [])
                        self.assertEqual(page.locator('select').input_value(), '')
            finally:
                browser.close()


class MockDynamicReviewBrowserTests(flow.MockRunBrowserHarness):
    def setUp(self):
        profile = copy.deepcopy(flow.PROFILE)
        profile["answers"].append({"id": "state", "question": "State or province", "text": "Oklahoma",
            "source": "fictional-test-profile", "verified": True, "user_approved": True, "confidence": 100})
        with patch.object(flow, "PROFILE", profile):
            super().setUp()
        with self.store.engine.begin() as connection:
            app = self.store.application(self.app_id)
            route = connection.execute(select(m.routes).where(m.routes.c.id == app["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(
                url=f"{self.fixture}/ats/apply/{route['requisition']}?dynamic=known"))
        self.open_application()

    def client_receipt(self, request_id):
        response = self.context.request.get(
            f"{self.origin}/profiles/fixture/applications/{self.app_id}/mock-runs/{request_id}")
        self.assertEqual(response.status, 200, response.text())
        return response.json()

    def test_review_lost_reply_reload_new_worker_and_replay_never_submit(self):
        # Review-always: the worker stops at the preflight review gate before
        # observing conditional fields, so no conditional consent is offered or
        # submitted, and no browser review or mock submission request occurs.
        self.panel.get_by_role("button", name="Run dry-run", exact=True).click()
        expect(self.panel).to_contain_text("QUEUED")
        first = self.operations()[0]["id"]
        self.run_worker(first, expected_status="BLOCKED",
                        expected_receipt_state="BLOCKED")
        expect(self.panel).to_contain_text("BLOCKED")
        application = self.store.application(self.app_id)
        self.assertEqual(application["state"], "REVIEW_REQUIRED")
        self.assertEqual(application["trace"][-1], "QUESTION_PREFLIGHT_UNKNOWN")
        self.assertIsNone(application["confirmation"])
        self.assertEqual(len(read_attempt_history(
            self.store, "fixture", self.app_id)["attempts"]), 0)
        review = self.page.get_by_role("region", name="Conditional dry-run review", exact=True)
        expect(review).to_have_count(0)
        expect(self.page.get_by_role(
            "button", name="Save conditional-field review", exact=True)).to_have_count(0)
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        self.assertFalse(self.external)
        report = self.store.application(self.app_id)
        self.assertEqual(report["state"], "REVIEW_REQUIRED")
        with self.store.engine.connect() as connection:
            gate_rows = list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.app_id,
                m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
            )).scalars())
        self.assertTrue(gate_rows)
        self.assertEqual(gate_rows[-1]["reason"], "ANSWER_REVIEW_UNKNOWN_ANSWER")
        self.assertTrue(all(row["review_required"] is True
                            for row in gate_rows[-1]["answer_review"]))

    def test_mounted_shape_observations_are_value_free_and_manual_only(self):
        dynamic = self.enterContext(fixture_server(scenario="dynamic-134-late"))
        with self.store.engine.begin() as connection:
            app = self.store.application(self.app_id)
            route = connection.execute(select(m.routes).where(
                m.routes.c.id == app["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(
                url=f"{dynamic}/ats/apply/{route['requisition']}"))

        from services.applications.mock_adapter import apply_mock
        result = apply_mock(self.store, self.app_id, dynamic, self.root)
        self.assertEqual(result["state"], "REVIEW_REQUIRED")
        self.assertEqual(result["trace"][-1], "QUESTION_PREFLIGHT_UNKNOWN")
        self.open_application()
        review = self.page.get_by_role("region", name="Conditional dry-run review", exact=True)
        expect(review).to_have_count(0)
        expect(self.page.get_by_role(
            "button", name="Save conditional-field review", exact=True)).to_have_count(0)
        expect(self.page.get_by_role(
            "button", name="Save manual shape choice", exact=True)).to_have_count(0)
        self.assertFalse(self.external)
        self.assertEqual(httpx.get(dynamic + "/_test/request-counts", trust_env=False).json(),
                         {"review": 0, "submit": 0})
        self.assertEqual(self.store.count("application_attempts"), 0)
        with self.store.engine.connect() as connection:
            observations = list(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.app_id,
                m.audit.c.action == "MOCK_DYNAMIC_FIELDS_OBSERVED",
            )).scalars())
        self.assertEqual(observations, [])

    def test_mounted_manual_shape_choice_is_scoped_and_never_submits(self):
        from services.applications import mock_adapter
        from services.applications.form_analysis import analyze_questionnaire
        from services.applications.mock_dynamic_review import observe
        from services.applications.preflight import (
            build_preflight_result, persist_preflight, questionnaire_fingerprint,
        )
        with self.store.engine.connect() as connection:
            app = self.store.application(self.app_id)
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == app["route_id"])).mappings().one())
        questionnaire = httpx.get(f"{self.fixture}/ats/questions/{route['requisition']}?dynamic=known",
                                  trust_env=False).json()
        for question in questionnaire.get("questions", []):
            if question.get("id") == "country":
                question.update({"type": "select", "tag": "select",
                                 "input_type": "select-one",
                                 "options": ["United States", "Canada"]})
        preflight = approved_preflight(self.store.profile("fixture"), route, questionnaire,
            {"resume", "cover-letter"}, application_id=self.app_id)
        preflight["metadata_fingerprint"] = questionnaire_fingerprint(questionnaire)
        mock_adapter._include_question_shape(
            preflight, questionnaire, analyze_questionnaire(questionnaire))
        for mapping in preflight.get("mappings", []):
            if mapping.get("question_id") == "region":
                mapping.update({"required": False, "optional": True,
                                "optional_sections": ["details"]})
        preflight.update({
            "profile_version": self.store.profile("fixture")["version"],
            "document_version": self.store.application(self.app_id)["document_version"],
            "route_id": route["id"]})
        persist_preflight(self.store, self.app_id, preflight)
        observed = observe(self.store, self.app_id, preflight, [{
            "question_id": "region", "id": "region", "name": "region",
            "tag": "select", "input_type": "select-one", "required": False,
            "optional": True, "optional_section_id": "details", "repeatable": False,
            "visible": True, "conditional": True,
        }])
        self.assertIsNone(observed["shape_choice"])
        self.assertFalse(observed["ready"])
        self.assertIn("MOCK_DYNAMIC_FIELDS_UNSUPPORTED", observed["blockers"])
        self.open_application()
        expect(self.page.get_by_role(
            "button", name="Save manual shape choice", exact=True)).to_have_count(0)
        refused = httpx.post(
            self.origin + f"/profiles/fixture/applications/{self.app_id}/mock-dynamic-review/shape-choice",
            json={"request_id": "shape-choice-1", "fingerprint": "a" * 64,
                  "choice": {"version": 1, "optional_sections": ["details"],
                             "repeatable_groups": []}, "acknowledged": True},
            trust_env=False)
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertFalse(self.external)
        self.assertEqual(httpx.get(self.fixture + "/_test/request-counts", trust_env=False).json(),
                         {"review": 0, "submit": 0})
        self.assertEqual(self.store.count("application_attempts"), 0)
        with self.store.engine.connect() as connection:
            reviews = list(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.app_id,
                m.audit.c.action == "MOCK_DYNAMIC_SHAPE_REVIEWED",
            )).scalars())
        self.assertEqual(reviews, [])

    def test_mounted_known_rows_require_explicit_ordered_scoped_consent(self):
        dynamic = self.enterContext(fixture_server(scenario="dynamic-134-known-rows"))
        with self.store.engine.begin() as connection:
            app = self.store.application(self.app_id)
            route = connection.execute(select(m.routes).where(
                m.routes.c.id == app["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == app["route_id"]).values(
                url=f"{dynamic}/ats/apply/{route['requisition']}?dynamic=known"))
        fixture_url = f"{dynamic}/ats/apply/{route['requisition']}?dynamic=known"

        context = self.page.context.browser.new_context()
        try:
            fixture_page = context.new_page()
            fixture_page.goto(fixture_url)
            expect(fixture_page.locator('[data-mjobs-repeatable-row] select')).to_have_count(2)
            self.assertEqual(
                fixture_page.locator('[data-mjobs-repeatable-row] select').nth(0).input_value(), "")
            self.assertEqual(
                fixture_page.locator('[data-mjobs-repeatable-row] select').nth(1).input_value(), "")
        finally:
            context.close()

        answers = {row["id"]: row for row in self.store.profile("fixture")["answers"]}
        self.assertNotEqual("country", "remote")
        for answer_id in ("country", "remote"):
            self.assertIs(answers[answer_id]["verified"], True)
            self.assertIs(answers[answer_id]["user_approved"], True)

        from services.applications.mock_adapter import apply_mock
        results = []
        worker = threading.Thread(
            target=lambda: results.append(apply_mock(
                self.store, self.app_id, dynamic, self.root,
                request_id=f"known-rows-{uuid.uuid4().hex}")),
            daemon=True,
        )
        worker.start()
        worker.join(timeout=90)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["state"], "REVIEW_REQUIRED")
        self.open_application()
        review = self.page.get_by_role("region", name="Conditional dry-run review", exact=True)
        expect(review).to_have_count(0)
        expect(self.page.get_by_role(
            "button", name="Save manual shape choice", exact=True)).to_have_count(0)
        snapshot = httpx.get(
            self.origin + f"/profiles/fixture/applications/{self.app_id}/mock-dynamic-review",
            trust_env=False).json()
        self.assertIsNone(snapshot["shape_choice"])
        self.assertIsNone(snapshot["latest_shape_review"])
        self.assertIs(snapshot["submission_enabled"], False)
        self.assertEqual(snapshot["observations"], [])
        refused = httpx.post(
            self.origin + f"/profiles/fixture/applications/{self.app_id}/mock-dynamic-review/shape-choice",
            json={"request_id": "known-row-choice", "fingerprint": "a" * 64,
                  "choice": {"version": 1, "optional_sections": [],
                             "repeatable_groups": []}, "acknowledged": True},
            trust_env=False)
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(self.store.count("application_attempts"), 0)
        with self.store.engine.connect() as connection:
            reviews = list(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.app_id,
                m.audit.c.action == "MOCK_DYNAMIC_SHAPE_REVIEWED",
            )).scalars())
            observations = list(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.app_id,
                m.audit.c.action == "MOCK_DYNAMIC_FIELDS_OBSERVED",
            )).scalars())
        self.assertEqual(reviews, [])
        self.assertEqual(observations, [])
        self.assertEqual(httpx.get(dynamic + "/_test/known-row-counts", trust_env=False).json(),
                         {"row_fills": 0})
        self.assertEqual(httpx.get(dynamic + "/_test/request-counts", trust_env=False).json(),
                         {"review": 0, "submit": 0})
        self.assertFalse(self.external)


if __name__ == "__main__":
    unittest.main()
