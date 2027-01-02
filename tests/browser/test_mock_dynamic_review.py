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
from tests.answer_review_fixtures import build_preflight_reviews, record_mock_slot_reviews
from tests.browser import test_mock_run_controls as flow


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


import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401
from tests.answer_approval_fixtures import approved_preflight, record_approvals

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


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
        # The user reviews the saved answers again on the form this route now opens.
        record_approvals(self.store, "fixture", self.app_id)
        record_mock_slot_reviews(self.store, self.app_id, self.fixture)
        self.open_application()

    def client_receipt(self, request_id):
        response = self.context.request.get(
            f"{self.origin}/profiles/fixture/applications/{self.app_id}/mock-runs/{request_id}")
        self.assertEqual(response.status, 200, response.text())
        return response.json()

    def test_review_lost_reply_reload_new_worker_and_replay_never_submit(self):
        def run_worker_with_public_receipt(operation_id, request_id, **kwargs):
            try:
                return self.run_worker(operation_id, **kwargs)
            except AssertionError:
                try:
                    receipt = self.client_receipt(request_id)
                    state = receipt["state"]
                    error_code = receipt["error_code"]
                except Exception:
                    state = error_code = "UNAVAILABLE"
                self.fail(
                    "Worker assertion failed; public scoped mock-run receipt "
                    f"state={state} error_code={error_code}"
                )

        self.panel.get_by_role("button", name="Run dry-run", exact=True).click()
        expect(self.panel).to_contain_text("QUEUED")
        first = self.operations()[0]["id"]
        first_request = self.posts[0]["request_id"]
        run_worker_with_public_receipt(
            first, first_request, expected_status="BLOCKED", refresh_panel=False)
        self.panel.get_by_role("button", name="Refresh run status", exact=True).click()
        expect(self.panel).to_contain_text("BLOCKED")
        self.assertEqual(self.store.application(self.app_id)["state"], "REVIEW_REQUIRED")
        review = self.page.get_by_role("region", name="Conditional dry-run review", exact=True)
        expect(review.get_by_text("Oklahoma", exact=True)).to_be_visible()
        save = review.get_by_role("button", name="Save conditional-field review", exact=True)
        expect(save).to_be_disabled()
        endpoint = f"{self.origin}/profiles/fixture/applications/{self.app_id}/mock-dynamic-review"
        committed = []
        def lose_reply(route):
            if route.request.method == "POST":
                response = route.fetch()
                self.assertEqual(response.status, 200)
                committed.append(response.json())
                route.abort("failed")
            else:
                route.continue_()
        self.page.route(endpoint, lose_reply)
        review.get_by_role("checkbox").check()
        save.click()
        expect(review).to_contain_text("Conditional review saved")
        self.page.unroute(endpoint, lose_reply)
        self.assertEqual(len(committed), 1)
        self.open_application()
        expect(review).to_contain_text("Conditional review saved")
        expect(review.get_by_role("checkbox")).not_to_be_checked()
        self.run_worker(first, expected_status="ALREADY_CLAIMED_OR_CAPACITY", refresh_panel=False)
        self.assertEqual(len(read_attempt_history(self.store, "fixture", self.app_id)["attempts"]), 1)
        self.panel.get_by_role("button", name="Start a new reviewed run", exact=True).click()
        self.panel.get_by_role("button", name="Run dry-run", exact=True).click()
        expect(self.panel).to_contain_text("QUEUED")
        second = next(row["id"] for row in self.operations() if row["id"] != first)
        second_request = self.posts[1]["request_id"]
        run_worker_with_public_receipt(second, second_request)
        self.assertEqual(self.store.application(self.app_id)["state"], "DRY_RUN_COMPLETE")
        self.run_worker(second, expected_status="ALREADY_CLAIMED_OR_CAPACITY", refresh_panel=False)
        self.open_application()
        expect(self.panel).to_contain_text("COMPLETED")
        self.assertEqual(self.counts(), {"review": 1, "submit": 0})
        self.assertEqual(len(read_attempt_history(self.store, "fixture", self.app_id)["attempts"]), 2)
        self.assertIsNone(self.store.application(self.app_id)["confirmation"])
        self.assertFalse(self.external)

    def test_mounted_shape_observations_are_value_free_and_manual_only(self):
        dynamic = self.enterContext(fixture_server(scenario="dynamic-134-late"))
        with self.store.engine.begin() as connection:
            app = self.store.application(self.app_id)
            route = connection.execute(select(m.routes).where(
                m.routes.c.id == app["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(
                url=f"{dynamic}/ats/apply/{route['requisition']}"))
        # The user reviews the saved answers again on the form this route now opens.
        record_approvals(self.store, "fixture", self.app_id)
        record_mock_slot_reviews(self.store, self.app_id, dynamic)

        from services.applications.mock_adapter import apply_mock
        results, errors = [], []

        def inspect_fixture_form():
            try:
                results.append(apply_mock(self.store, self.app_id, dynamic, self.root))
            except BaseException as error:
                errors.append(error)

        worker = threading.Thread(target=inspect_fixture_form, daemon=True)
        worker.start()
        worker.join(timeout=90)
        self.assertFalse(worker.is_alive(), "Synthetic form inspection exceeded its bounded wait")
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["state"], "REVIEW_REQUIRED")
        self.open_application()

        review = self.page.get_by_role("region", name="Conditional dry-run review", exact=True)
        expect(review).to_contain_text("Review these shapes manually")
        expect(review).to_contain_text("Optional section")
        expect(review).to_contain_text("optional-details")
        expect(review).to_contain_text("Repeatable group")
        expect(review).to_contain_text("experience-role")
        expect(review).to_contain_text("experience")
        expect(review.get_by_role("button", name="Save conditional-field review", exact=True)).to_have_count(0)
        expect(review.get_by_role("button", name="Save manual shape choice", exact=True)).to_have_count(0)
        expect(review).not_to_contain_text("United States")
        expect(review).not_to_contain_text("Engineer")
        self.assertFalse(self.external)
        self.assertEqual(httpx.get(dynamic + "/_test/request-counts", trust_env=False).json()["submit"], 0)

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
        preflight = build_preflight_result(self.store.profile("fixture"), route, questionnaire,
            {"resume", "cover-letter"}, application_id=self.app_id,
            reviewed_answers=build_preflight_reviews(
                self.store.profile("fixture"), self.app_id, route, questionnaire))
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
        # The user reviews the saved answers on this altered form.
        record_approvals(self.store, "fixture", self.app_id,
                         fingerprint=preflight["metadata_fingerprint"])
        observed = observe(self.store, self.app_id, preflight, [{
            "question_id": "region", "id": "region", "name": "region",
            "tag": "select", "input_type": "select-one", "required": False,
            "optional": True, "optional_section_id": "details", "repeatable": False,
            "visible": True, "conditional": True,
        }])
        self.assertIsNotNone(observed["shape_choice"])
        review = self.page.get_by_role("region", name="Conditional dry-run review", exact=True)
        review.get_by_role("button", name="Refresh conditional review", exact=True).click()
        section = review.get_by_role("checkbox", name="Include optional section details", exact=True)
        section.check()
        review.get_by_role("checkbox", name="I reviewed this exact shape for this profile and application").check()
        review.get_by_role("button", name="Save manual shape choice", exact=True).click()
        expect(review).to_contain_text("Manual shape choice saved for this current form shape")
        self.assertFalse(self.external)
        self.assertEqual(httpx.get(self.fixture + "/_test/request-counts", trust_env=False).json(),
                         {"review": 0, "submit": 0})
        with self.store.engine.connect() as connection:
            payload = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.app_id,
                m.audit.c.action == "MOCK_DYNAMIC_SHAPE_REVIEWED",
            )).scalar_one()
        replay = httpx.post(self.origin + f"/profiles/fixture/applications/{self.app_id}/mock-dynamic-review/shape-choice",
            json={"request_id": payload["request_id"],
                  "fingerprint": payload["shape_fingerprint"],
                  "choice": {"version": 1, "optional_sections": ["details"],
                             "repeatable_groups": []}, "acknowledged": True},
            trust_env=False)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual([section["id"] for section in payload["choice"]["optional_sections"]],
                         ["details"])
        self.assertIs(payload["submission_enabled"], False)
        self.assertNotIn("Oklahoma", repr(payload))

    def test_mounted_known_rows_require_explicit_ordered_scoped_consent(self):
        dynamic = self.enterContext(fixture_server(scenario="dynamic-134-known-rows"))
        with self.store.engine.begin() as connection:
            app = self.store.application(self.app_id)
            route = connection.execute(select(m.routes).where(
                m.routes.c.id == app["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == app["route_id"]).values(
                url=f"{dynamic}/ats/apply/{route['requisition']}?dynamic=known"))
        # The user reviews the saved answers again on the form this route now opens.
        record_approvals(self.store, "fixture", self.app_id)
        record_mock_slot_reviews(self.store, self.app_id, dynamic)
        fixture_url = f"{dynamic}/ats/apply/{route['requisition']}?dynamic=known"

        @contextmanager
        def fixture_form_page():
            # Each block of real fixture controls gets a short-lived page. The page is closed
            # before apply_mock starts its own worker Chromium, so no extra browser stays open.
            context = self.page.context.browser.new_context()
            try:
                page = context.new_page()
                page.goto(fixture_url)
                yield page
            finally:
                context.close()

        with fixture_form_page() as fixture_page:
            expect(fixture_page.locator('[data-mjobs-repeatable-row] select')).to_have_count(2)
            self.assertEqual(fixture_page.locator('[data-mjobs-repeatable-row] select').nth(0).input_value(), "")
            self.assertEqual(fixture_page.locator('[data-mjobs-repeatable-row] select').nth(1).input_value(), "")

        answers = {row["id"]: row for row in self.store.profile("fixture")["answers"]}
        self.assertNotEqual("country", "remote")
        for answer_id in ("country", "remote"):
            self.assertIs(answers[answer_id]["verified"], True)
            self.assertIs(answers[answer_id]["user_approved"], True)

        from services.applications.mock_adapter import apply_mock

        def set_fixture_state(state):
            response = httpx.post(dynamic + "/_test/known-row-state", json={"state": state},
                                  trust_env=False)
            self.assertEqual(response.status_code, 200, response.text)

        def inspect_real_form():
            results, errors = [], []

            def run():
                try:
                    self.store.assert_workspace_mode("FIXTURE")
                    application = self.store.application(self.app_id)
                    request_id = f"b125-known-rows-{uuid.uuid4().hex}"
                    session = FixtureMockBrowserSession(
                        operation_id=request_id,
                        application_id=application["id"],
                        profile_id=application["profile_id"],
                        origin=dynamic,
                        expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
                    )
                    results.append(apply_mock(
                        self.store, self.app_id, dynamic, self.root,
                        request_id=request_id, fixture_browser_session=session))
                except BaseException as error:
                    errors.append(error)

            _release_outer_browser(self)
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            resources = _sample_worker_resources(worker, timeout_seconds=90)
            self.assertFalse(worker.is_alive(), "Synthetic known-row inspection exceeded its bounded wait")
            if errors:
                self.fail(_thread_error_diagnostic_message(errors[0], resources))
            _reopen_outer_ui(self)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["state"], "REVIEW_REQUIRED")

        def refresh_review():
            self.open_application()
            review = self.page.get_by_role("region", name="Conditional dry-run review", exact=True)
            review.get_by_role("button", name="Refresh conditional review", exact=True).click()
            return review

        def sync_invalid_review():
            endpoint = self.origin + f"/profiles/fixture/applications/{self.app_id}/mock-dynamic-review"
            def is_current_get(response):
                return (response.request.method == "GET" and response.url == endpoint
                        and response.status == 200)
            with self.page.expect_response(is_current_get) as response_info:
                self.open_application()
            self.assertEqual(response_info.value.status, 200)
            snapshot = httpx.get(endpoint, trust_env=False).json()
            self.assertEqual(snapshot["profile_id"], "fixture")
            self.assertEqual(snapshot["application_id"], self.app_id)
            self.assertIsNone(snapshot["shape_choice"])
            self.assertIsNone(snapshot["latest_shape_review"])
            self.assertIs(snapshot["submission_enabled"], False)
            review = self.page.get_by_role("region", name="Conditional dry-run review", exact=True)
            if ("NO_OBSERVED_CONDITIONAL_FIELDS" in snapshot["blockers"]
                    and not snapshot["observations"]):
                expect(review).to_have_count(0)
            else:
                expect(review).to_be_visible()
                with self.page.expect_response(is_current_get) as refreshed_info:
                    review.get_by_role("button", name="Refresh conditional review", exact=True).click()
                self.assertEqual(refreshed_info.value.status, 200)
                self.assertEqual(httpx.get(endpoint, trust_env=False).json(), snapshot)
                expect(review).to_be_visible()
            expect(self.page.get_by_role("button", name="Save manual shape choice", exact=True)).to_have_count(0)
            current = httpx.get(endpoint, trust_env=False).json()
            self.assertEqual(current, snapshot)
            self.assertIsNone(current["shape_choice"])
            self.assertIsNone(current["latest_shape_review"])
            return snapshot

        # Duplicate, hidden, and unknown row identities never produce a selectable shape.
        invalid_snapshots = {}
        for invalid_state in ("duplicate", "hidden", "unknown"):
            set_fixture_state(invalid_state)
            inspect_real_form()
            invalid_snapshots[invalid_state] = sync_invalid_review()
        self.assertIn("NO_OBSERVED_CONDITIONAL_FIELDS", invalid_snapshots["duplicate"]["blockers"])
        self.assertEqual(invalid_snapshots["duplicate"]["observations"], [])
        self.assertEqual(invalid_snapshots["hidden"]["observations"], [
            {"question_id": "known-row-remote", "kind": "REPEAT", "group": "experience"},
        ])
        self.assertEqual(invalid_snapshots["unknown"]["observations"], [
            {"question_id": "known-row-country", "kind": "REPEAT", "group": "experience"},
            {"question_id": "unknown-row", "kind": "REPEAT", "group": "experience"},
        ])
        for observed_state in ("hidden", "unknown"):
            self.assertIn("MOCK_DYNAMIC_FIELDS_UNSUPPORTED", invalid_snapshots[observed_state]["blockers"])

        # Remove then add a row through the fixture's real rendered controls before consent.
        set_fixture_state("two")
        with fixture_form_page() as fixture_page:
            fixture_page.get_by_role("button", name="Remove second known row", exact=True).click()
            expect(fixture_page.locator('[data-mjobs-repeatable-row] select')).to_have_count(1)
        inspect_real_form()
        with fixture_form_page() as fixture_page:
            fixture_page.get_by_role("button", name="Add second known row", exact=True).click()
            expect(fixture_page.locator('[data-mjobs-repeatable-row] select')).to_have_count(2)
        inspect_real_form()

        review = refresh_review()
        review.get_by_role("checkbox", name="Include row 1 from experience", exact=True).check()
        review.get_by_role("checkbox", name="Include row 2 from experience", exact=True).check()
        review.get_by_role("checkbox", name="I reviewed this exact shape for this profile and application").check()
        review.get_by_role("button", name="Save manual shape choice", exact=True).click()
        expect(review).to_contain_text("Manual shape choice saved for this current form shape")
        with self.store.engine.connect() as connection:
            receipt = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.app_id,
                m.audit.c.action == "MOCK_DYNAMIC_SHAPE_REVIEWED",
            ).order_by(m.audit.c.id.desc())).scalar_one()
        self.assertEqual(set(receipt), {"version", "profile_id", "application_id", "request_id",
                                        "shape_fingerprint", "choice", "acknowledged",
                                        "submission_enabled"})
        self.assertEqual(receipt["profile_id"], "fixture")
        self.assertEqual(receipt["application_id"], self.app_id)
        self.assertIs(receipt["acknowledged"], True)
        self.assertIs(receipt["submission_enabled"], False)
        group = receipt["choice"]["repeatable_groups"][0]
        self.assertEqual(group["id"], "experience")
        self.assertEqual([row["order"] for row in group["rows"]], [0, 1])
        self.assertEqual([row["id"] for row in group["rows"]],
                         ["experience-row-country", "experience-row-remote"])
        self.assertEqual([row["slots"][0]["answer_id"] for row in group["rows"]],
                         ["country", "remote"])
        readback = httpx.get(self.origin + f"/profiles/fixture/applications/{self.app_id}/mock-dynamic-review",
                             trust_env=False).json()
        self.assertEqual(readback["latest_shape_review"]["choice"], receipt["choice"])
        self.assertNotIn("United States", repr(receipt))
        self.assertNotIn("yes", repr(receipt))
        self.assertEqual(httpx.get(dynamic + "/_test/known-row-counts", trust_env=False).json(),
                         {"row_fills": 0})
        self.assertEqual(httpx.get(dynamic + "/_test/request-counts", trust_env=False).json(),
                         {"review": 0, "submit": 0})
        self.assertFalse(self.external)

        replay_body = {"request_id": receipt["request_id"],
                       "fingerprint": receipt["shape_fingerprint"],
                       "choice": {"version": 1, "optional_sections": [],
                                  "repeatable_groups": [{"id": "experience",
                                      "row_ids": [row["id"] for row in group["rows"]]}]},
                       "acknowledged": True}
        exact_replay = httpx.post(self.origin + f"/profiles/fixture/applications/{self.app_id}/mock-dynamic-review/shape-choice",
                                  json=replay_body, trust_env=False)
        self.assertEqual(exact_replay.status_code, 200, exact_replay.text)
        self.assertTrue(exact_replay.json()["replayed"])

        # Reordering or removing current form rows makes the prior exact receipt stale.
        with fixture_form_page() as fixture_page:
            fixture_page.get_by_role("button", name="Reorder known rows", exact=True).click()
            expect(fixture_page.locator('[data-mjobs-repeatable-row] select')).to_have_count(2)
            expect(fixture_page.locator('[data-mjobs-repeatable-row] select').nth(0)).to_have_attribute(
                "data-mjobs-question-id", "known-row-remote")
        inspect_real_form()
        review = refresh_review()
        expect(review).not_to_contain_text("Manual shape choice saved for this current form shape")
        stale = httpx.post(self.origin + f"/profiles/fixture/applications/{self.app_id}/mock-dynamic-review/shape-choice",
                           json=replay_body, trust_env=False)
        self.assertEqual(stale.status_code, 409)
        with fixture_form_page() as fixture_page:
            fixture_page.get_by_role("button", name="Remove second known row", exact=True).click()
            expect(fixture_page.locator('[data-mjobs-repeatable-row] select')).to_have_count(1)
            expect(fixture_page.locator('[data-mjobs-repeatable-row] select').nth(0)).to_have_attribute(
                "data-mjobs-question-id", "known-row-country")
        inspect_real_form()
        stale = httpx.post(self.origin + f"/profiles/fixture/applications/{self.app_id}/mock-dynamic-review/shape-choice",
                           json=replay_body, trust_env=False)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(httpx.get(dynamic + "/_test/known-row-counts", trust_env=False).json(),
                         {"row_fills": 0})
        self.assertEqual(httpx.get(dynamic + "/_test/request-counts", trust_env=False).json(),
                         {"review": 0, "submit": 0})
        self.assertFalse(self.external)
