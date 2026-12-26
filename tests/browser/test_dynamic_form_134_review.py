"""Light fixture and normal-workflow proof for #134 optional/repeatable shapes.

The browser suite already covers the protected dynamic-field API and the mounted
review UI. This file deliberately stays at the fixture and normal mock-preflight
boundary so it can run without Chromium; no employer POST, review POST or submit
POST is made.
"""
import hashlib
import inspect
import os
import time
import copy
from contextlib import contextmanager
from pathlib import Path
import shutil
import threading
import unittest
from unittest.mock import patch
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select, update

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_dynamic_review
from services.applications.form_analysis import analyze_questionnaire
from services.applications.mock_adapter import (
    FixtureMockBrowserSession, _include_question_shape, apply_mock,
)
from services.applications.preflight import (
    build_dynamic_form_snapshot,
    build_preflight_result,
    latest_preflight,
)
from services.applications.rehearsal_store import RehearsalStoreError
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.verified_company_fixture import verify_discovered_jobs
from tests.answer_review_fixtures import (
    build_preflight_reviews, confirm_fixture_questions,
    profile_with_exact_country_marked_ordinary,
    record_mock_slot_reviews,
)
from tests.integration.test_spine import PROFILE
from tests.browser import test_mock_run_controls as flow


ROOT = Path(__file__).resolve().parents[2]


# Captured from the pre-change baseline at 57d9e215. These are exact response
# bytes for the default fictional fixture, including the encrypted-session
# workflow's default route.
BASELINE_SHA256 = {
    "/ats/questions/B": "86980011f2b1b582b2d899ecd6b9950af4ca414f1fcad8e0ce057ab7d233c901",
    "/ats/apply/B": "f3485e761cc84a09b1428d5149aacc200c9183abd426e29a75a52b7d6e3875ae",
    "/ats/apply/B?flow=onepage": "502b16cf0f2771b9fabda11f3a86bf146daaf44490315f66d73bf19a21f603aa",
    "/ats/questions/A": "a9030d18c99664276d97ecdd40bfa8f8feb8b4c68df19257f4c0c98fadb40965",
}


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


def _post_review_profile(store, *, optional_details=False):
    profile_with_exact_country_marked_ordinary(store, PROFILE)
    profile = store.profile("fixture")
    return profile


class DynamicForm134FixtureTests(unittest.TestCase):
    def _profile(self, *, optional_details=False):
        store = Store("sqlite:///:memory:")
        self.addCleanup(store.engine.dispose)
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        return _post_review_profile(store, optional_details=optional_details)

    def test_default_fixture_bytes_stay_compatible(self):
        with fixture_server() as origin:
            for path, expected in BASELINE_SHA256.items():
                response = httpx.get(origin + path)
                self.assertEqual(response.status_code, 200, path)
                self.assertEqual(hashlib.sha256(response.content).hexdigest(),
                                 expected, path)
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_dynamic_134_shapes_are_opt_in_bounded_and_value_free(self):
        with fixture_server() as baseline, fixture_server(scenario="dynamic-134") as dynamic:
            default_questions = httpx.get(baseline + "/ats/questions/B").json()
            self.assertEqual(len(default_questions["questions"]), 10)
            default_html = httpx.get(baseline + "/ats/apply/B").text
            self.assertNotIn("data-mjobs-optional-section", default_html)
            self.assertNotIn("data-mjobs-repeatable", default_html)

            questions = httpx.get(dynamic + "/ats/questions/B").json()
            self.assertEqual(len(questions["questions"]), 12)
            by_id = {question["id"]: question for question in questions["questions"]}
            self.assertEqual(by_id["country"]["tag"], "select")
            self.assertEqual(by_id["country"]["options"], ["United States", "Canada"])
            self.assertEqual(by_id["optional-details"]["optional_section_id"],
                             "optional-details")
            self.assertEqual(by_id["optional-details"]["optional_sections"],
                             ["optional-details"])
            self.assertIs(by_id["optional-details"]["required"], True)
            self.assertEqual(by_id["experience-role"]["repeatable_group"], "experience")
            self.assertIs(by_id["experience-role"]["repeatable"], True)
            self.assertEqual(by_id["experience-role"]["repeatable_min_rows"], 1)
            self.assertEqual(by_id["experience-role"]["repeatable_max_rows"], 3)
            self.assertEqual(by_id["experience-role"]["options"], ["Engineer", "Analyst"])

            combined = httpx.get(dynamic + "/ats/apply/B").text
            self.assertIn('data-mjobs-optional-section="optional-details"', combined)
            self.assertIn('data-mjobs-repeatable="experience"', combined)
            self.assertIn('name="optional-details"', combined)
            self.assertIn('name="experience-role-1"', combined)

            optional_only = httpx.get(dynamic + "/ats/apply/B?dynamic=optional").text
            self.assertIn("data-mjobs-optional-section", optional_only)
            self.assertNotIn("data-mjobs-repeatable", optional_only)
            repeatable_only = httpx.get(dynamic + "/ats/apply/B?dynamic=repeatable").text
            self.assertNotIn("data-mjobs-optional-section", repeatable_only)
            self.assertIn("data-mjobs-repeatable", repeatable_only)

            self.assertEqual(httpx.get(dynamic + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_normal_mock_preflight_marks_optional_and_repeatable_for_review(self):
        with fixture_server(scenario="dynamic-134") as origin:
            questions = httpx.get(origin + "/ats/questions/B").json()
            route = {"provider": "mock-ats", "tenant": "example",
                     "requisition": "B", "url": origin + "/ats/apply/B"}
            wording_hold = build_preflight_result(
                self._profile(), route, questions, {"resume", "cover-letter"},
                application_id="synthetic-134",
            )
            self.assertEqual(wording_hold["reason"], "ANSWER_REVIEW_UNKNOWN_QUESTION")
            self.assertIn("optional-details", {row["question_id"] for row in wording_hold["missing"]})
            # Even an approved label must still satisfy the independent mapping guard.
            unmapped = copy.deepcopy(questions)
            next(q for q in unmapped["questions"] if q["id"] == "optional-details")["label"] = "Phone"
            result = build_preflight_result(
                self._profile(), route, unmapped,
                {"resume", "cover-letter"}, application_id="synthetic-134",
                owner_approved_answers={a.scope.question_id: a for a in confirm_fixture_questions(
                    self._profile(), "synthetic-134", route, unmapped,
                    values={"optional-details": "synthetic"})},
            )
            self.assertEqual(result["result"], "UNKNOWN")
            self.assertEqual(result["reason"], "UNMAPPED_REQUIRED_QUESTION")
            _include_question_shape(result, questions, analyze_questionnaire(questions))
            snapshot = build_dynamic_form_snapshot(result)
            self.assertIsNotNone(snapshot)
            self.assertEqual(snapshot["optional_sections"],
                             [{"section_id": "optional-details",
                               "field_ids": ["optional-details"]}])
            self.assertEqual(snapshot["repeatable_groups"][0]["group_id"],
                             "experience")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_late_shapes_follow_supported_country_preflight(self):
        with fixture_server(scenario="dynamic-134-late") as origin:
            questions = httpx.get(origin + "/ats/questions/B").json()
            self.assertEqual(len(questions["questions"]), 10)
            country = next(row for row in questions["questions"] if row["id"] == "country")
            self.assertEqual(country["tag"], "select")
            self.assertEqual(country["options"], ["United States", "Canada"])
            route = {"provider": "mock-ats", "tenant": "example", "requisition": "B",
                     "url": origin + "/ats/apply/B"}
            profile = self._profile()
            approvals = confirm_fixture_questions(profile, "synthetic-134-late", route, questions)
            reviews = {item.scope.question_id: item for item in approvals}
            self.assertIn("country", reviews)
            unmarked = build_preflight_result(
                PROFILE, route, questions, {"resume", "cover-letter"},
                application_id="synthetic-134-late",
                owner_approved_answers={key: r for key, r in reviews.items() if key != "country"},
            )
            self.assertEqual(unmarked["result"], "UNKNOWN")
            self.assertTrue(any(row["question_id"] == "country" and row["review_required"]
                                for row in unmarked["answer_review"]))
            self.assertIn("country", {row["question_id"] for row in unmarked["missing"]})
            result = build_preflight_result(
                profile, route, questions, {"resume", "cover-letter"},
                application_id="synthetic-134-late", owner_approved_answers=reviews,
            )
            self.assertEqual(result["result"], "PASS")
            html = httpx.get(origin + "/ats/apply/B?dynamic=late").text
            self.assertIn('id="country-dependent" hidden', html)
            self.assertIn('data-mjobs-optional-section="optional-details"', html)
            self.assertIn('data-mjobs-repeatable="experience"', html)
            self.assertIn("event.target.value !== 'United States'", html)
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})


@unittest.skipUnless(os.environ.get("MJOBS_RUN_DYNAMIC_134_WORKFLOW") == "1",
                     "explicit normal-workflow slot required")
class DynamicForm134WorkflowTests(unittest.TestCase):
    def setUp(self):
        # Keep the SQLite/documents fixture inside the workspace so it also
        # works under the sandbox, and remove it during teardown.
        self.root = ROOT / "outputs" / ("mj134-" + uuid.uuid4().hex)
        self.root.mkdir(parents=True)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")

    def tearDown(self):
        self.store.engine.dispose()
        shutil.rmtree(self.root, ignore_errors=True)

    def _prepared(self, origin, *, optional_details=False):
        _post_review_profile(self.store, optional_details=optional_details)
        discover(self.store, origin, "fixture")
        verify_discovered_jobs(self.store)
        job = next(row for row in self.store.jobs() if row["requisition"] == "B")
        application_id = prepare(self.store, job["id"], "fixture", self.root)
        record_mock_slot_reviews(self.store, application_id, origin)
        return application_id

    def test_normal_mock_preflight_requires_review_without_browser_or_posts(self):
        with fixture_server(scenario="dynamic-134") as origin:
            application_id = self._prepared(origin, optional_details=True)
            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("browser must not launch")):
                result = apply_mock(self.store, application_id, origin, self.root)

            self.assertEqual(result["state"], "REVIEW_REQUIRED")
            self.assertIn("QUESTION_PREFLIGHT_UNKNOWN", result["trace"])
            report = latest_preflight(self.store, application_id)
            self.assertEqual(report["result"], "UNKNOWN")
            self.assertEqual(report["reason"], "UNMAPPED_REQUIRED_QUESTION")
            self.assertTrue(report["is_current"])
            self.assertEqual(report["dynamic_form_metadata"]["optional_sections"],
                             [{"section_id": "optional-details",
                               "field_ids": ["optional-details"]}])
            self.assertEqual(report["dynamic_form_metadata"]["repeatable_groups"][0]["group_id"],
                             "experience")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})
            self.assertEqual(httpx.get(origin + "/ats/receipts/" + application_id).json(),
                             {"status": "not_found"})

    def test_mock_dynamic_review_cannot_bind_optional_or_repeatable_yet(self):
        with fixture_server(scenario="dynamic-134") as origin:
            application_id = self._prepared(origin, optional_details=True)
            apply_mock(self.store, application_id, origin, self.root)
            preflight = latest_preflight(self.store, application_id)
            controls = [
                {"question_id": "optional-details", "id": "optional-details",
                 "name": "optional-details", "tag": "input", "input_type": "text",
                 "required": True, "repeatable": False,
                 "optional": True, "optional_section_id": "optional-details",
                 "label": "Optional details", "options": []},
                {"question_id": "experience-role", "id": "experience-role-1",
                 "name": "experience-role-1", "tag": "select",
                 "input_type": "select-one", "required": True, "repeatable": True,
                 "repeatable_group": "experience", "label": "Prior role",
                 "options": [{"label": "Engineer", "value": "Engineer"},
                             {"label": "Analyst", "value": "Analyst"}]},
            ]

            reviewed = mock_dynamic_review.observe(
                self.store, application_id, preflight, controls)
            self.assertIs(reviewed["ready"], False)
            self.assertEqual(reviewed["blockers"],
                             ["MOCK_DYNAMIC_FIELDS_UNSUPPORTED"])
            self.assertIsNone(reviewed["latest_review"])
            self.assertIs(reviewed["submission_enabled"], False)
            self.assertEqual(reviewed["observations"], [
                {"question_id": "optional-details", "kind": "OPTIONAL", "group": "optional-details"},
                {"question_id": "experience-role", "kind": "REPEAT", "group": "experience"},
            ])
            self.assertNotIn("value", repr(reviewed["observations"]).lower())

            preview = mock_dynamic_review.preview(
                self.store, "fixture", application_id)
            self.assertRegex(preview["fingerprint"], r"^[0-9a-f]{64}$")
            self.assertEqual(preview["blockers"],
                             ["MOCK_DYNAMIC_FIELDS_UNSUPPORTED"])
            self.assertIs(preview["ready"], False)
            self.assertEqual(preview["observations"], reviewed["observations"])
            with self.assertRaises(RehearsalStoreError) as invalid_shape:
                mock_dynamic_review.observe(self.store, application_id, preflight, [
                    {"question_id": "optional-details", "optional": True,
                     "optional_section_id": "bad group"},
                ])
            self.assertEqual(str(invalid_shape.exception), "MOCK_DYNAMIC_SHAPE_INVALID")
            self.assertEqual(mock_dynamic_review.preview(
                self.store, "fixture", application_id)["fingerprint"], preview["fingerprint"])
            with self.assertRaises(RehearsalStoreError) as raised:
                mock_dynamic_review.acknowledge(
                    self.store, "fixture", application_id, "request-134",
                    preview["fingerprint"])
            self.assertEqual(str(raised.exception),
                             "MOCK_DYNAMIC_REVIEW_UNAVAILABLE")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_late_country_shapes_use_ordinary_observation_without_submit(self):
        with fixture_server(scenario="dynamic-134-late") as origin:
            application_id = self._prepared(origin)
            result = apply_mock(self.store, application_id, origin, self.root)
            self.assertEqual(result["state"], "REVIEW_REQUIRED")
            preflight = latest_preflight(self.store, application_id)
            # The initial metadata passes. Selecting Country reveals new
            # controls, which must supersede that PASS with a durable hold.
            with self.store.engine.connect() as connection:
                history = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
                ).order_by(m.audit.c.timestamp, m.audit.c.id)).scalars().all()
            self.assertEqual([item["result"] for item in history], ["PASS", "UNKNOWN"])
            self.assertEqual(preflight["result"], "UNKNOWN")
            self.assertEqual(preflight["reason"], "MOCK_DYNAMIC_SHAPE_REVIEW_REQUIRED")
            self.assertEqual(history[0]["metadata_fingerprint"], preflight["metadata_fingerprint"])
            reviewed = mock_dynamic_review.read(self.store, "fixture", application_id)
            self.assertIs(reviewed["ready"], False)
            self.assertIs(reviewed["latest_review"], None)
            self.assertIs(reviewed["submission_enabled"], False)
            self.assertEqual(reviewed["observations"], [
                {"question_id": "optional-details", "kind": "OPTIONAL", "group": "optional-details"},
                {"question_id": "experience-role", "kind": "REPEAT", "group": "experience"},
            ])
            with self.store.engine.connect() as connection:
                payload = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == mock_dynamic_review.ACTION,
                ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one()
            self.assertIs(payload["submission_enabled"], False)
            self.assertEqual(payload["metadata_fingerprint"], preflight["metadata_fingerprint"])
            self.assertEqual(payload["shapes"], reviewed["observations"])
            self.assertEqual([(row["optional_section_id"], row["question_id"])
                              for row in payload["shape_controls"] if row["optional"]],
                             [("optional-details", "optional-details")])
            self.assertEqual([(row["repeatable_group"], row["question_id"])
                              for row in payload["shape_controls"] if row["repeatable"]],
                             [("experience", "experience-role")])
            self.assertEqual(set(payload), {"version", "context", "metadata_fingerprint",
                                            "fields", "shapes", "shape_controls",
                                            "submission_enabled"})
            self.assertNotIn("value", repr(payload).lower())
            self.assertNotIn("United States", repr(payload))
            self.assertNotIn("Engineer", repr(payload))
            changed_profile = copy.deepcopy(PROFILE)
            changed_profile["name"] += " Changed"
            self.store.save_profile(changed_profile)
            stale = mock_dynamic_review.read(self.store, "fixture", application_id)
            self.assertIs(stale["ready"], False)
            self.assertIsNone(stale["latest_review"])
            self.assertIs(stale["submission_enabled"], False)
            self.assertIn("MOCK_DYNAMIC_INPUTS_CHANGED", stale["blockers"])
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})
            self.assertEqual(httpx.get(origin + "/ats/receipts/" + application_id).json(),
                             {"status": "not_found"})


class DynamicForm134MountedTests(flow.MockRunBrowserHarness):
    def test_interactive_country_shapes_stay_read_only_and_bounded(self):
        dynamic = self.enterContext(fixture_server(scenario="dynamic-134-interactive"))
        with self.store.engine.begin() as connection:
            application = self.store.application(self.app_id)
            route = connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(
                url=f"{dynamic}/ats/apply/{route['requisition']}"))
        record_mock_slot_reviews(self.store, self.app_id, dynamic)

        fixture_html = httpx.get(
            f"{dynamic}/ats/apply/{self.job['requisition']}", trust_env=False)
        self.assertEqual(fixture_html.status_code, 200)
        fixture_page = self.context.new_page()
        self.addCleanup(fixture_page.close)
        fixture_page.set_content(fixture_html.text)
        country_dependent = fixture_page.locator("#country-dependent")
        expect(country_dependent).to_be_hidden()
        fixture_page.get_by_label("Country", exact=True).select_option(label="Canada")
        expect(country_dependent).to_be_hidden()
        fixture_page.get_by_label("Country", exact=True).select_option(label="United States")
        expect(country_dependent).to_be_visible()

        optional_toggle = fixture_page.get_by_label("Add optional details", exact=True)
        optional_fields = fixture_page.locator("#optional-details-fields")
        optional_value = fixture_page.locator("#optional-details")
        expect(optional_fields).to_be_hidden()
        optional_toggle.check()
        expect(optional_fields).to_be_visible()
        optional_value.fill("synthetic value cleared when hidden")
        optional_toggle.uncheck()
        expect(optional_fields).to_be_hidden()
        self.assertEqual(optional_value.input_value(), "")
        optional_toggle.check()
        expect(optional_fields).to_be_visible()
        self.assertEqual(optional_value.input_value(), "")

        experience = fixture_page.locator('[data-mjobs-repeatable="experience"]')
        add_row = fixture_page.get_by_role("button", name="Add experience row", exact=True)
        fixture_page.locator("#experience-role-1").select_option(label="Engineer")
        add_row.click()
        self.assertEqual(experience.locator("select").count(), 2)
        fixture_page.locator("#experience-role-2").select_option(label="Analyst")
        rows = experience.locator("select").evaluate_all(
            "nodes => nodes.map(node => [node.id, node.name, node.value])")
        self.assertEqual(rows, [
            ["experience-role-1", "experience-role", "Engineer"],
            ["experience-role-2", "experience-role", "Analyst"],
        ])
        expect(add_row).to_be_disabled()
        add_row.evaluate("button => button.click()")
        self.assertEqual(experience.locator("select").count(), 2)
        fixture_page.get_by_role("button", name="Remove role 2", exact=True).click()
        self.assertEqual(experience.locator("select").count(), 1)
        expect(add_row).to_be_enabled()
        add_row.click()
        self.assertEqual(experience.locator("select").count(), 2)
        self.assertEqual(fixture_page.locator("#experience-role-2").get_attribute("data-mjobs-question-id"),
                         "experience-role-2")
        expect(add_row).to_be_disabled()

        fixture_page.get_by_label("Country", exact=True).select_option(label="Canada")
        expect(country_dependent).to_be_hidden()
        self.assertEqual(optional_value.input_value(), "")
        self.assertFalse(optional_toggle.is_checked())
        self.assertEqual(experience.locator("select").count(), 1)
        self.assertEqual(fixture_page.locator("#experience-role-1").input_value(), "")
        self.assertEqual(httpx.get(
            dynamic + "/_test/request-counts", trust_env=False).json(),
            {"review": 0, "submit": 0})

        result, errors = [], []

        def inspect_fixture_form():
            try:
                result.append(apply_mock(self.store, self.app_id, dynamic, self.root))
            except BaseException as error:
                errors.append(error)

        worker = threading.Thread(target=inspect_fixture_form, daemon=True)
        worker.start()
        worker.join(timeout=90)
        self.assertFalse(worker.is_alive(), "Synthetic form inspection exceeded its bounded wait")
        self.assertEqual(errors, [])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["state"], "REVIEW_REQUIRED")
        reviewed = mock_dynamic_review.read(self.store, "fixture", self.app_id)
        self.assertFalse(reviewed["ready"])
        self.assertIsNone(reviewed["latest_review"])
        self.assertFalse(reviewed["submission_enabled"])
        self.assertEqual(reviewed["observations"], [
            {"question_id": "optional-details-toggle", "kind": "OPTIONAL",
             "group": "optional-details"},
            {"question_id": "experience-role-1", "kind": "REPEAT", "group": "experience"},
        ])
        with self.store.engine.connect() as connection:
            payload = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.app_id,
                m.audit.c.action == mock_dynamic_review.ACTION,
            ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one()
        self.assertIs(payload["submission_enabled"], False)
        self.assertNotIn("value", repr(payload).lower())
        self.assertNotIn("United States", repr(payload))
        self.assertNotIn("Engineer", repr(payload))
        self.assertNotIn("Analyst", repr(payload))
        self.assertNotIn("synthetic value cleared when hidden", repr(payload))

        review_posts = []
        self.page.on("request", lambda request: review_posts.append(request.url)
                     if request.method == "POST" and "/mock-dynamic-review" in request.url else None)
        self.open_application()
        review = self.page.get_by_role("region", name="Conditional dry-run review", exact=True)
        expect(review).to_contain_text("Review these shapes manually")
        expect(review).to_contain_text("optional-details")
        expect(review).to_contain_text("experience")
        expect(review.get_by_role("button", name="Save conditional-field review", exact=True)).to_have_count(0)
        expect(review).not_to_contain_text("United States")
        expect(review).not_to_contain_text("Engineer")
        expect(review).not_to_contain_text("Analyst")
        self.assertEqual(review_posts, [])
        self.assertFalse(self.external)
        self.assertEqual(httpx.get(
            dynamic + "/_test/request-counts", trust_env=False).json(),
            {"review": 0, "submit": 0})
        self.assertEqual(httpx.get(
            dynamic + "/ats/receipts/" + self.app_id, trust_env=False).json(),
            {"status": "not_found"})

    def test_mounted_known_rows_require_explicit_ordered_scoped_consent(self):
        dynamic = self.enterContext(fixture_server(scenario="dynamic-134-known-rows"))
        with self.store.engine.begin() as connection:
            app = self.store.application(self.app_id)
            route = connection.execute(select(m.routes).where(
                m.routes.c.id == app["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == app["route_id"]).values(
                url=f"{dynamic}/ats/apply/{route['requisition']}?dynamic=known"))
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
        self.assertNotIn("2025550123", repr(receipt))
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


if __name__ == "__main__":
    unittest.main()
