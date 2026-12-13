"""MJ-REQ-008 (#9): opt-in owned Chromium crash/resume with durable checkpoints.

Reconciles retained Dec 5 progress-journal/RQ/dispatcher evidence, Oct 7 UI
Page.crash/Browser.crash recovery (tests/browser/test_application_pipeline.py),
Dec 12-13 mocked-Playwright BrowserCollection retry (#161), and Dec 13 real
loopback BrowserCollection budget checks (#403).

The renderer case navigates to ``chrome://crash``; its preceding CDP
``Page.enable`` is wiring only. This renderer crash proves less than a full
browser-process interruption, which on Windows uses abrupt termination of
the uniquely identified process launched by this fixture:
under the current services/discovery/sources/browser.py + workers/retries.py contract,
only page.on("crash") maps to transient SOURCE_NETWORK_ERROR (QUEUED retry),
whereas a full browser-process disconnect fails closed to DEAD_LETTERED
(BROWSER_COLLECTION_FAILED). Changing that boundary overlaps #19/#156/#161
production files, so this slice remains strictly test-only.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import BrowserType, Error as PlaywrightError, sync_playwright
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.browser import BROWSER_PAGE_CRASH_CODE
from services.discovery.sources.collect import configure_source
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY
from services.operations.progress import get_operation_progress
from tests.browser.test_agent_browser_run_budget_403 import (
    build_jsonld_posting_html,
    start_loopback_collection_fixture,
)
from tests.integration.test_spine import PROFILE
from tools.verification import progress
from workers.tasks import execute_operation


_LIVE_ENV = "MJOBS_BROWSER_CRASH_008_LIVE"
_LIVE_SKIP_REASON = f"set {_LIVE_ENV}=1 only in a coordinated Chromium slot"
_COMMIT_SHA = "35563ea3b456fc6bdcc7dff5f25a230b3892467d"


def _init_journal(root: Path) -> tuple[Path, Path]:
    (root / "planning").mkdir(parents=True, exist_ok=True)
    (root / "docs/evidence").mkdir(parents=True, exist_ok=True)
    (root / "docs/evidence/checkpoint-008.json").write_text(
        json.dumps({"requirement_id": "MJ-REQ-008"}), encoding="utf-8",
    )
    state_path = root / "planning/IMPLEMENTATION_STATE.json"
    state_path.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    return state_path, root / progress.DEFAULT_OUTPUT_JOURNAL


def _append_checkpoint(journal_root: Path, state_path: Path, output_path: Path,
                       milestone_id: str, timestamp: str, phase: str,
                       step: str, limitation: str) -> dict:
    entry = {
        "milestone_id": milestone_id,
        "timestamp": timestamp,
        "current_phase": phase,
        "completed_steps": [step],
        "files_added": ["tests/browser/test_journal_browser_crash_008.py"],
        "files_modified": ["none"],
        "tests_completed": [step],
        "tests_remaining": ["Physical host restart"],
        "migrations_applied": ["none"],
        "live_integrations_tested": ["loopback-only"],
        "known_errors": [],
        "known_limitations": [limitation],
        "last_safe_checkpoint": {
            "git_commit": _COMMIT_SHA,
            "evidence_path": "docs/evidence/checkpoint-008.json",
        },
    }
    progress.append_milestone(state_path, entry, output_state_path=output_path)
    if progress.validate_journal(journal_root):
        raise AssertionError(f"Journal validation failed at {milestone_id}")
    return entry


def _close_if_connected(browser) -> None:
    if browser.is_connected():
        browser.close()


def _open_owned_chromium_process_handle(browser, expected_executable: str):
    """Open a handle only after CDP and executable identity prove ownership."""
    if os.name != "nt":
        raise RuntimeError("Owned Chromium process termination requires Windows")

    from ctypes import wintypes

    cdp = browser.new_browser_cdp_session()

    def browser_pid() -> int:
        process_info = cdp.send("SystemInfo.getProcessInfo").get("processInfo", [])
        matches = [entry for entry in process_info if entry.get("type") == "browser"]
        if len(matches) != 1 or type(matches[0].get("id")) is not int:
            raise AssertionError("CDP did not identify exactly one browser process")
        return matches[0]["id"]

    pid = browser_pid()
    if pid <= 0:
        raise AssertionError("CDP returned an invalid browser process ID")

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessId.argtypes = [wintypes.HANDLE]
    kernel32.GetProcessId.restype = wintypes.DWORD
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    rights = 0x0001 | 0x1000 | 0x00100000  # TERMINATE | QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    handle = kernel32.OpenProcess(rights, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())

    def creation_time() -> tuple[int, int]:
        created = wintypes.FILETIME()
        exited = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(
            handle, ctypes.byref(created), ctypes.byref(exited),
            ctypes.byref(kernel), ctypes.byref(user),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return created.dwHighDateTime, created.dwLowDateTime

    try:
        if kernel32.GetProcessId(handle) != pid:
            raise AssertionError("Native process handle does not match the CDP process ID")
        initial_creation = creation_time()
        image_buffer = ctypes.create_unicode_buffer(32768)
        image_length = wintypes.DWORD(len(image_buffer))
        if not kernel32.QueryFullProcessImageNameW(
            handle, 0, image_buffer, ctypes.byref(image_length),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        actual_executable = os.path.normcase(os.path.realpath(image_buffer.value))
        expected_executable = os.path.normcase(os.path.realpath(expected_executable))
        if actual_executable != expected_executable:
            raise AssertionError("CDP browser process executable does not match Playwright Chromium")

        if browser_pid() != pid or creation_time() != initial_creation:
            raise AssertionError("Browser process identity changed while opening its handle")
        if kernel32.WaitForSingleObject(handle, 0) != 0x00000102:  # WAIT_TIMEOUT
            raise AssertionError("Owned Chromium process exited before termination")
        return kernel32, handle
    except BaseException:
        kernel32.CloseHandle(handle)
        raise


@contextmanager
def _owned_chromium_crash_hook(cleanup: ExitStack, *, crash_kind: str,
                               target_path: str, observation: dict):
    """Crash its renderer or abruptly terminate its exactly owned browser process."""
    real_sync_playwright = sync_playwright
    real_launch = BrowserType.launch
    armed = {"value": True}

    @contextmanager
    def wrapped_sync_playwright():
        with real_sync_playwright() as pw:
            def wrapped_launch(browser_type, *args, **kwargs):
                launch_kwargs = kwargs
                pinned_executable_path = None
                if (browser_type is pw.chromium and crash_kind == "browser"
                        and os.name == "nt"):
                    pinned_executable_path = pw.chromium.executable_path
                    launch_kwargs = {**kwargs, "executable_path": pinned_executable_path}
                browser = real_launch(browser_type, *args, **launch_kwargs)
                if browser_type is not pw.chromium:
                    return browser
                cleanup.callback(_close_if_connected, browser)
                observation["browser_type"] = browser.browser_type.name
                observation["connected_before_crash"] = browser.is_connected()
                real_new_context = browser.new_context

                def wrapped_new_context(*c_args, **c_kwargs):
                    context = real_new_context(*c_args, **c_kwargs)
                    real_new_page = context.new_page

                    def wrapped_new_page(*p_args, **p_kwargs):
                        page = real_new_page(*p_args, **p_kwargs)
                        real_goto = page.goto

                        def wrapped_goto(url, *g_args, **g_kwargs):
                            if armed["value"] and urlsplit(url).path == target_path:
                                armed["value"] = False
                                observation["crashed_url"] = url
                                if crash_kind == "renderer":
                                    cdp = context.new_cdp_session(page)
                                    cdp.send("Page.enable")
                                    cdp.detach()
                                    observation["cdp_attached"] = True
                                    with page.expect_event("crash", timeout=5000):
                                        try:
                                            real_goto("chrome://crash")
                                        except PlaywrightError as exc:
                                            observation["cdp_error"] = type(exc).__name__
                                    observation["connected_after_crash"] = browser.is_connected()
                                elif crash_kind == "browser":
                                    observation.update({
                                        "terminate_process_succeeded": False,
                                        "process_handle_signaled": False,
                                        "disconnected_event": False,
                                        "disconnected_callback_after_handle_exit": False,
                                    })

                                    def record_disconnected(*_args):
                                        observation["disconnected_event"] = True
                                        observation["disconnected_callback_after_handle_exit"] = (
                                            observation["process_handle_signaled"]
                                        )
                                        observation["connected_after_crash"] = browser.is_connected()

                                    browser.on("disconnected", record_disconnected)
                                    kernel32, process_handle = _open_owned_chromium_process_handle(
                                        browser, pinned_executable_path,
                                    )
                                    try:
                                        if observation["disconnected_event"]:
                                            raise AssertionError(
                                                "Chromium disconnected before the owned process action",
                                            )
                                        with context.expect_event("close", timeout=5000):
                                            if not kernel32.TerminateProcess(process_handle, 1):
                                                raise ctypes.WinError(ctypes.get_last_error())
                                            observation["terminate_process_succeeded"] = True
                                            if kernel32.WaitForSingleObject(process_handle, 5000) != 0:
                                                raise AssertionError(
                                                    "Owned Chromium process handle did not signal exit",
                                                )
                                            observation["process_handle_signaled"] = True
                                    finally:
                                        kernel32.CloseHandle(process_handle)
                                    try:
                                        return real_goto(url, *g_args, **g_kwargs)
                                    except PlaywrightError as exc:
                                        observation["post_termination_goto_error"] = type(exc).__name__
                                        if not (observation["terminate_process_succeeded"]
                                                and observation["process_handle_signaled"]):
                                            raise AssertionError(
                                                "Playwright closure occurred without verified process loss",
                                            ) from exc
                                        raise
                                else:
                                    raise ValueError(f"Unsupported crash_kind: {crash_kind}")
                            return real_goto(url, *g_args, **g_kwargs)

                        page.goto = wrapped_goto
                        return page

                    context.new_page = wrapped_new_page
                    return context

                browser.new_context = wrapped_new_context
                return browser

            with patch.object(BrowserType, "launch", wrapped_launch):
                yield pw

    with patch("playwright.sync_api.sync_playwright", side_effect=wrapped_sync_playwright):
        yield


@contextmanager
def _advanced_clock(recovered_at: datetime):
    class _FixedDateTime(datetime):
        fixed = recovered_at

        @classmethod
        def now(cls, tz=None):
            return cls.fixed if tz is not None else cls.fixed.replace(tzinfo=None)

    iso_stamp = recovered_at.isoformat()
    with ExitStack() as stack:
        for target in ("workers.tasks.now", "workers.operations.now",
                       "services.discovery.sources.collect.now", "services.operations.progress.now"):
            stack.enter_context(patch(target, lambda stamp=iso_stamp: stamp))
        for target in ("workers.operations.datetime", "services.discovery.sources.collect.datetime"):
            stack.enter_context(patch(target, _FixedDateTime))
        yield


class JournalBrowserCrash008Tests(unittest.TestCase):
    """Guarded synthetic MJ-REQ-008 browser-crash and durable-checkpoint proofs."""

    def _setup(self, cleanup: ExitStack, *, tenant: str):
        root = Path(cleanup.enter_context(
            tempfile.TemporaryDirectory(prefix="mjobs-browser-crash-008-")))
        database_url = f"sqlite:///{(root / 'crash008.db').as_posix()}"
        store = Store(database_url)
        cleanup.callback(store.engine.dispose)
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(dict(PROFILE))

        journal_root = root / "journal"
        state_path, output_path = _init_journal(journal_root)

        fixture_state, fixture_origin = start_loopback_collection_fixture(cleanup)
        parsed = urlsplit(fixture_origin)
        self.assertEqual((parsed.scheme, parsed.hostname), ("http", "127.0.0.1"))
        self.assertTrue(parsed.port)

        cleanup.enter_context(patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": database_url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(root / "outputs"),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OPERATION_TIMEOUT": "30",
            "MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({tenant: fixture_origin}),
        }))
        source_id = configure_source(store, tenant, provider="browser", request_timeout=4)
        return root, database_url, store, journal_root, state_path, output_path, fixture_state, fixture_origin, source_id

    def _enqueue(self, store: Store, root: Path, source_id: str, *, request_id: str, tail_id: str) -> str:
        with TestClient(create_app(store, "http://127.0.0.1:1", root,
                                   "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
            response = client.post("/discovery", json={
                "profile_id": "fixture", "source_id": source_id, "request_id": request_id, "max_pages": 2,
                "collection_contract": {
                    "expected_count": 2, "tail_key": "id", "expected_tail": tail_id,
                    "required_item_fields": ["id", "position", "company"],
                },
            })
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["operation_id"]

    def _snapshot(self, store: Store, database_url: str, operation_id: str) -> dict:
        store.engine.dispose()
        reopened = Store(database_url)
        try:
            with reopened.engine.connect() as connection:
                operation = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id)).mappings().one())
                audits = [dict(row) for row in connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == operation_id,
                    m.audit.c.action == "OPERATION_ATTEMPT_FINISHED",
                )).mappings()]
                jobs = sorted(connection.execute(select(m.jobs.c.requisition)).scalars())
                postings = sorted(connection.execute(select(m.postings.c.source_job_id)).scalars())
                match_count = len(list(connection.execute(select(m.matches.c.id))))
            read_model = get_operation_progress(reopened, operation_id)
        finally:
            reopened.engine.dispose()
        return {"operation": operation, "audits": audits, "jobs": jobs,
                "postings": postings, "match_count": match_count, "progress": read_model}

    def _assert_completed_once(self, snapshot: dict, job_ids: list[str], *,
                               attempt_count: int, retry_count: int) -> None:
        op = snapshot["operation"]
        self.assertEqual(op["state"], "COMPLETED")
        self.assertIsNone(op["error"])
        self.assertEqual((op["attempt_count"], op["retry_count"], op["progress"]),
                         (attempt_count, retry_count, 100))
        self.assertEqual((snapshot["progress"]["state"], snapshot["progress"]["progress"]),
                         ("COMPLETED", 100))
        self.assertEqual(snapshot["jobs"], job_ids)
        self.assertEqual(snapshot["postings"], job_ids)
        self.assertEqual(snapshot["match_count"], len(job_ids))
        self.assertEqual(len(snapshot["audits"]), 1)
        budget = snapshot["audits"][0]["payload"]["collection_budget"]
        self.assertEqual(budget["stop_reason"], "SUCCESS_ARTIFACT_VERIFIED")
        self.assertEqual(budget["pages_consumed"], 2)
        self.assertEqual(budget["collection_result"],
                         {"code": "OUTPUT_VALID", "observed_count": 2, "tail_matches": True})

    def test_isolated_journal_checkpoint_resume_and_browser_config_fail_closed(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-journal-contract-008-") as directory:
            journal_root = Path(directory)
            state_path, output_path = _init_journal(journal_root)
            entry = _append_checkpoint(
                journal_root, state_path, output_path, "MJ-008-PRE-CRASH",
                "2026-12-13T00:00:00Z", "PRE_CRASH_CHECKPOINT",
                "Queued loopback browser discovery", "Non-live contract check",
            )
            output_path.write_text('{"stale": true}\n', encoding="utf-8")
            with self.assertRaises(progress.JournalDerivedConsistencyError):
                progress.resume_snapshot(journal_root)
            progress.sync_implementation_state(journal_root)
            self.assertEqual(progress.resume_snapshot(journal_root)["latest_milestone"], entry)
            with self.assertRaisesRegex(ValueError, "Duplicate milestone"):
                progress.append_milestone(state_path, entry, output_state_path=output_path)

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MJOBS_BROWSER_COLLECTION_ORIGINS", None)
            with self.assertRaises(SourceError) as err:
                DEFAULT_SOURCE_ADAPTER_REGISTRY.create({"provider": "browser", "tenant": "fixture"})
            self.assertEqual(err.exception.code, "BROWSER_COLLECTION_DISABLED")
        with patch.dict(os.environ, {"MJOBS_BROWSER_COLLECTION_ORIGINS": '{"fixture":"http://outside.invalid"}'}):
            with self.assertRaises(SourceError) as err:
                DEFAULT_SOURCE_ADAPTER_REGISTRY.create({"provider": "browser", "tenant": "fixture"})
            self.assertEqual(err.exception.code, "BROWSER_ORIGIN_INVALID")

    @unittest.skipUnless(os.environ.get(_LIVE_ENV) == "1", _LIVE_SKIP_REASON)
    def test_opt_in_owned_renderer_crash_resumes_from_durable_checkpoint(self):
        with ExitStack() as cleanup:
            root, db_url, store, j_root, s_path, o_path, fx, origin, source_id = self._setup(
                cleanup, tenant="crash-008-renderer",
            )
            job_ids = ["crash-008-renderer-1", "crash-008-renderer-2"]
            fx["root"] = build_jsonld_posting_html(
                job_ids[0], origin, next_href="/next", include_pixel=True, mutate_json_ld=True,
            )
            fx["next"] = build_jsonld_posting_html(job_ids[1], origin)
            op_id = self._enqueue(store, root, source_id, request_id="req-008-renderer", tail_id=job_ids[1])
            _append_checkpoint(j_root, s_path, o_path, "MJ-008-R1", "2026-12-13T00:00:00Z",
                               "DISCOVERY_QUEUED", "Queued browser discovery", "Host restart NOT_RUN")

            observation: dict = {}
            with _owned_chromium_crash_hook(cleanup, crash_kind="renderer",
                                            target_path="/next", observation=observation):
                crashed = execute_operation(op_id)

            self.assertEqual((observation.get("browser_type"), observation.get("connected_before_crash"),
                              observation.get("cdp_attached"), observation.get("connected_after_crash")),
                             ("chromium", True, True, True))
            self.assertEqual(urlsplit(observation.get("crashed_url", "")).path, "/next")
            self.assertEqual((crashed["status"], crashed["error_category"]),
                             ("QUEUED", BROWSER_PAGE_CRASH_CODE))
            self.assertEqual(fx["requests"], {"/": 1})

            snap = self._snapshot(store, db_url, op_id)
            queued = snap["operation"]
            self.assertEqual((queued["state"], queued["error"], queued["attempt_count"], queued["retry_count"]),
                             ("QUEUED", BROWSER_PAGE_CRASH_CODE, 1, 1))
            self.assertIsNotNone(queued["next_attempt_at"])
            self.assertEqual((snap["progress"]["state"], snap["progress"]["retry_count"],
                              snap["progress"]["recovery_summary"]),
                             ("QUEUED", 1, f"RETRY: {BROWSER_PAGE_CRASH_CODE}"))
            self.assertEqual((snap["jobs"], snap["postings"], snap["match_count"]), ([], [], 0))

            _append_checkpoint(j_root, s_path, o_path, "MJ-008-R2", "2026-12-13T00:01:00Z",
                               "CRASH_CHECKPOINT_QUEUED", "Persisted QUEUED retry after Page.crash",
                               "Renderer crash proves less than full browser-process crash")
            self.assertEqual(progress.resume_snapshot(j_root)["current_phase"], "CRASH_CHECKPOINT_QUEUED")

            with _advanced_clock(datetime.fromisoformat(queued["next_attempt_at"]) + timedelta(seconds=1)):
                resumed = execute_operation(op_id)
            self.assertEqual(resumed["status"], "COMPLETED", resumed)
            self.assertEqual(fx["requests"], {"/": 2, "/next": 1})
            self._assert_completed_once(self._snapshot(store, db_url, op_id), job_ids,
                                        attempt_count=2, retry_count=1)

            self.assertEqual(execute_operation(op_id)["status"], "ALREADY_CLAIMED_OR_CAPACITY")
            self._assert_completed_once(self._snapshot(store, db_url, op_id), job_ids,
                                        attempt_count=2, retry_count=1)
            _append_checkpoint(j_root, s_path, o_path, "MJ-008-R3", "2026-12-13T00:02:00Z",
                               "RESUMED_COMPLETED", "Resumed same operation without duplicates",
                               "Renderer crash proves less than full browser-process crash")

    @unittest.skipUnless(
        os.environ.get(_LIVE_ENV) == "1" and os.name == "nt",
        f"{_LIVE_SKIP_REASON}; requires Windows process handles",
    )
    def test_opt_in_owned_browser_process_crash_fails_closed(self):
        with ExitStack() as cleanup:
            root, db_url, store, j_root, s_path, o_path, fx, origin, source_id = self._setup(
                cleanup, tenant="crash-008-process",
            )
            job_ids = ["crash-008-process-1", "crash-008-process-2"]
            fx["root"] = build_jsonld_posting_html(job_ids[0], origin, next_href="/next", include_pixel=True)
            fx["next"] = build_jsonld_posting_html(job_ids[1], origin)
            op_id = self._enqueue(store, root, source_id, request_id="req-008-process", tail_id=job_ids[1])

            observation: dict = {}
            with _owned_chromium_crash_hook(cleanup, crash_kind="browser",
                                            target_path="/next", observation=observation):
                crashed = execute_operation(op_id)

            self.assertEqual((observation.get("browser_type"), observation.get("connected_before_crash"),
                              observation.get("terminate_process_succeeded"),
                              observation.get("process_handle_signaled"),
                              observation.get("disconnected_event"),
                              observation.get("disconnected_callback_after_handle_exit"),
                              observation.get("connected_after_crash")),
                             ("chromium", True, True, True, True, True, False))
            self.assertEqual((crashed["status"], crashed["error_category"]),
                             ("DEAD_LETTERED", "SourceCollectionBoundaryError"))
            self.assertEqual(fx["requests"], {"/": 1})

            snap = self._snapshot(store, db_url, op_id)
            dead = snap["operation"]
            self.assertEqual((dead["state"], dead["error"], dead["attempt_count"], dead["retry_count"]),
                             ("DEAD_LETTERED", "SourceCollectionBoundaryError", 1, 0))
            self.assertEqual((snap["jobs"], snap["postings"], snap["match_count"]), ([], [], 0))

            _append_checkpoint(j_root, s_path, o_path, "MJ-008-P1", "2026-12-13T00:00:00Z",
                               "BROWSER_PROCESS_CRASH_DEAD_LETTERED",
                               "Abrupt owned Chromium process termination failed closed",
                               "BrowserCollection does not auto-retry full browser-process disconnect")
            self.assertEqual(progress.resume_snapshot(j_root)["current_phase"],
                             "BROWSER_PROCESS_CRASH_DEAD_LETTERED")

            with store.engine.connect() as connection:
                last_attempt = connection.execute(select(m.job_sources.c.last_attempt).where(
                    m.job_sources.c.id == source_id)).scalar_one()
            recovery_op_id = self._enqueue(store, root, source_id,
                                           request_id="req-008-process-resume", tail_id=job_ids[1])
            with _advanced_clock(datetime.fromisoformat(last_attempt) + timedelta(seconds=301)):
                resumed = execute_operation(recovery_op_id)
            self.assertEqual(resumed["status"], "COMPLETED", resumed)
            self.assertEqual(fx["requests"], {"/": 2, "/next": 1})
            self._assert_completed_once(self._snapshot(store, db_url, recovery_op_id), job_ids,
                                        attempt_count=1, retry_count=0)


if __name__ == "__main__":
    unittest.main()
