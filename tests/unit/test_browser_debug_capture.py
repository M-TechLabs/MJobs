import asyncio
import inspect
import json
import os
import stat
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from services.applications import debug_capture as debug_capture_module
from services.applications.debug_capture import (
    append_diagnostic_event,
    append_console_error,
    capture_browser_failure,
    prune_debug_captures,
    sanitize_debug_url,
)


class BrowserDebugCaptureTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX mode assertions")
    def test_capture_migrates_existing_broad_tree_without_removing_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "captures"
            legacy = root / ("d" * 32)
            legacy.mkdir(parents=True, mode=0o755)
            root.chmod(0o755)
            marker = legacy / "metadata.json"
            marker.write_bytes(b'{"legacy":"preserved"}\n')
            marker.chmod(0o644)
            external = Path(directory) / "external-marker"
            external.write_bytes(b"outside capture root")
            external.chmod(0o644)
            link = root / "external-link"
            link.symlink_to(external)

            target = capture_browser_failure(
                None, root, attempt_id="e" * 32, step="DETECT_FORM",
                configured_url="https://example.test/apply",
                error=RuntimeError("SYNTHETIC_PRIVATE_FAILURE"),
            )

            self.assertIsNotNone(target)
            self.assertEqual(marker.read_bytes(), b'{"legacy":"preserved"}\n')
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(legacy.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o600)
            self.assertTrue(link.is_symlink())
            self.assertEqual(stat.S_IMODE(external.stat().st_mode), 0o644)

    @unittest.skipIf(os.name == "nt", "POSIX mode assertions")
    def test_capture_directories_and_files_are_restricted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "captures"
            root.mkdir(mode=0o755)
            root.chmod(0o755)
            target = capture_browser_failure(
                None, root, attempt_id="b" * 32, step="DETECT_FORM",
                configured_url="https://example.test/apply",
                error=RuntimeError("SYNTHETIC_PRIVATE_FAILURE"),
            )

            self.assertIsNotNone(target)
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
            for artifact in target.iterdir():
                self.assertEqual(stat.S_IMODE(artifact.stat().st_mode), 0o600)

    def test_supported_upload_and_manual_auth_failure_phases_are_preserved(self):
        for step in ('UPLOAD_SUPPORTING_DOCUMENTS', 'MANUAL_AUTH_NAVIGATE', 'MANUAL_AUTH_WAIT'):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as directory:
                target = capture_browser_failure(None, Path(directory) / 'captures',
                    attempt_id='a' * 32, step=step, configured_url='https://example.test/login',
                    error=RuntimeError('SYNTHETIC_PRIVATE_FAILURE'))
                self.assertIsNotNone(target)
                metadata = json.loads((target / 'metadata.json').read_text())
                self.assertEqual(metadata['current_step'], step)

    def test_duplicate_attempt_preserves_existing_capture_package(self):
        attempt_id = "e" * 32
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "debug-captures"
            existing = root / attempt_id
            existing.mkdir(parents=True)
            marker = existing / "metadata.json"
            marker.write_text('{"status":"existing"}\n', encoding="utf-8")

            capture = capture_browser_failure(
                None,
                root,
                attempt_id=attempt_id,
                step="DETECT_FORM",
                configured_url="https://example.test/apply/existing",
                error=RuntimeError("SYNTHETIC_DUPLICATE_ATTEMPT"),
            )

            self.assertIsNone(capture)
            self.assertEqual(
                marker.read_text(encoding="utf-8"),
                '{"status":"existing"}\n',
            )

    def test_failed_metadata_publication_removes_incomplete_capture(self):
        attempt_id = "f" * 32
        original_atomic_json = debug_capture_module._atomic_json

        def fail_metadata_publication(path, value):
            if path.name == "metadata.json":
                raise OSError("synthetic metadata publication failure")
            return original_atomic_json(path, value)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "debug-captures"
            with mock.patch.object(
                debug_capture_module,
                "_atomic_json",
                side_effect=fail_metadata_publication,
            ):
                capture = capture_browser_failure(
                    None,
                    root,
                    attempt_id=attempt_id,
                    step="DETECT_FORM",
                    configured_url="https://example.test/apply/private-id?token=secret",
                    error=RuntimeError("PRIVATE_EXCEPTION_MESSAGE"),
                )

            self.assertIsNone(capture)
            self.assertFalse((root / attempt_id).exists())

    def test_restriction_failure_cleans_unpublished_package(self):
        attempt_id = "9" * 32
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "debug-captures"
            with mock.patch.object(
                debug_capture_module,
                "_restrict_capture_descriptor",
                side_effect=OSError("PRIVATE_SYNTHETIC_ACL_FAILURE"),
            ):
                capture = capture_browser_failure(
                    None,
                    root,
                    attempt_id=attempt_id,
                    step="DETECT_FORM",
                    configured_url="https://example.test/apply",
                    error=RuntimeError("PRIVATE_EXCEPTION_MESSAGE"),
                )

            self.assertIsNone(capture)
            self.assertTrue(root.is_dir())
            self.assertEqual(list(root.iterdir()), [])

    def test_hardlinked_existing_tree_file_fails_migration_without_removing_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "captures"
            legacy = root / ("d" * 32)
            legacy.mkdir(parents=True)
            marker = legacy / "metadata.json"
            marker.write_bytes(b'{"legacy":"preserved"}\n')
            external = Path(directory) / "external-shared.bin"
            external.write_bytes(b"OUTSIDE_TARGET")
            shared = legacy / "shared.bin"
            os.link(external, shared)

            target = capture_browser_failure(
                None,
                root,
                attempt_id="e" * 32,
                step="DETECT_FORM",
                configured_url="https://example.test/apply",
                error=RuntimeError("SYNTHETIC_PRIVATE_FAILURE"),
            )

            self.assertIsNone(target)
            self.assertFalse((root / ("e" * 32)).exists())
            self.assertEqual(marker.read_bytes(), b'{"legacy":"preserved"}\n')
            self.assertEqual(external.read_bytes(), b"OUTSIDE_TARGET")
            self.assertTrue(shared.exists())

    def test_fixed_application_trace_phases_are_allowed_in_failure_metadata(self):
        phases = ("FILL_LOCATION", "ANSWER_STANDARD", "ANSWER_CUSTOM")
        with tempfile.TemporaryDirectory() as directory:
            for index, phase in enumerate(phases):
                with self.subTest(phase=phase):
                    capture = capture_browser_failure(
                        None,
                        Path(directory) / phase,
                        attempt_id=f"{index:032x}",
                        step=phase,
                        configured_url="http://127.0.0.1:8090/ats/apply/B",
                        error=RuntimeError("SYNTHETIC_FAILURE"),
                    )
                    self.assertIsNotNone(capture)
                    metadata = json.loads(
                        (capture / "metadata.json").read_text(encoding="utf-8"))
                    self.assertEqual(metadata["current_step"], phase)

    def test_failure_capture_contains_only_bounded_structural_and_hashed_data(self):
        class Page:
            url = "http://user:password@127.0.0.1:8090/ats/apply/private-id?token=secret#answer"

            def __init__(self):
                self.screenshots = []
                self.evaluations = 0

            def evaluate(self, script):
                self.evaluations += 1
                raise AssertionError("Unbounded diagnostic evaluation is forbidden")

            def locator(self, selector):
                return selector

            def screenshot(self, **kwargs):
                self.screenshots.append(kwargs)
                assert "path" not in kwargs
                return b"synthetic-redacted-png"

        now = datetime(2026, 10, 7, 15, tzinfo=timezone.utc)
        page = Page()
        events = []
        append_diagnostic_event(events, "console", page.url, "PRIVATE_CONSOLE_MESSAGE")
        append_diagnostic_event(events, "requestfailed", page.url, "PRIVATE_NETWORK_ERROR")
        with tempfile.TemporaryDirectory() as directory:
            capture = capture_browser_failure(
                page,
                Path(directory) / "debug-captures",
                attempt_id="a" * 32,
                step="DETECT_FORM",
                configured_url=page.url,
                error=RuntimeError("PRIVATE_EXCEPTION_MESSAGE"),
                events=events,
                now=now,
            )

            self.assertIsNotNone(capture)
            metadata = json.loads((capture / "metadata.json").read_text(encoding="utf-8"))
            dom = json.loads((capture / "dom.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["current_step"], "DETECT_FORM")
            self.assertEqual(metadata["current_url"], "http://127.0.0.1:8090/:redacted/:redacted/:redacted")
            self.assertEqual(metadata["error"]["type"], "RuntimeError")
            self.assertNotIn("message", metadata["error"])
            self.assertEqual(len(metadata["diagnostics"]), 2)
            self.assertTrue(all("message_fingerprint" in event for event in metadata["diagnostics"]))
            self.assertTrue(all("message_sha256" not in event for event in metadata["diagnostics"]))
            self.assertEqual(page.evaluations, 0)
            self.assertEqual(dom["element_counts"], {})
            self.assertEqual(dom["role_counts"], {})
            self.assertEqual(dom["status"], "OMITTED_UNSUPPORTED_TRANSPORT")
            self.assertEqual(metadata["dom_snapshot"]["status"], dom["status"])
            for flag in ("text_omitted", "attributes_omitted", "control_values_omitted"):
                self.assertTrue(dom[flag])
            self.assertFalse((capture / "screenshot.png").read_bytes().find(b"PRIVATE") >= 0)
            serialized = (capture / "metadata.json").read_text(encoding="utf-8")
            serialized += (capture / "dom.json").read_text(encoding="utf-8")
            self.assertNotIn("PRIVATE", serialized)
            self.assertNotIn("secret", serialized)
            self.assertNotIn("message_sha256", serialized)
            self.assertIn("message_fingerprint", metadata["error"])
            self.assertTrue((capture / "screenshot.png").is_file())
            self.assertEqual(page.screenshots[0]["full_page"], False)
            self.assertLessEqual(page.screenshots[0]["timeout"], 2000)

    def test_debug_url_drops_credentials_query_fragment_and_identifiers(self):
        self.assertEqual(
            sanitize_debug_url("https://user:pass@example.test/jobs/secret-id?token=private#section"),
            "https://example.test/:redacted/:redacted",
        )
        self.assertEqual(sanitize_debug_url("file:///private/resume.pdf"), "")

    def test_console_capture_ignores_non_error_messages(self):
        class ConsoleMessage:
            def __init__(self, message_type, text):
                self.type = message_type
                self.text = text

        events = []
        append_console_error(events, ConsoleMessage("log", "PRIVATE_NORMAL_LOG"), "https://example.test")
        append_console_error(events, ConsoleMessage("error", "PRIVATE_CONSOLE_ERROR"), "https://example.test")

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["source"], "console")
        self.assertNotIn("PRIVATE", json.dumps(events))

    def test_event_buffer_and_capture_retention_are_bounded(self):
        now = datetime(2026, 10, 7, 15, tzinfo=timezone.utc)
        events = []
        for index in range(75):
            append_diagnostic_event(events, "console", "https://example.test/form?token=x", str(index))
        self.assertEqual(len(events), 50)
        self.assertNotIn("token=x", json.dumps(events))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "debug-captures"
            root.mkdir()
            for index in range(25):
                child = root / f"{index:032x}"
                child.mkdir()
                (child / "marker").write_text("synthetic", encoding="utf-8")
                timestamp = (now - timedelta(days=40) if index == 0
                             else now - timedelta(minutes=25-index))
                epoch = timestamp.timestamp()
                os.utime(child, (epoch, epoch))
            unknown = root / "manual-notes"
            unknown.mkdir()
            (unknown / "keep.txt").write_text("preserve", encoding="utf-8")

            removed = prune_debug_captures(root, now=now)

            self.assertIn("00000000000000000000000000000000", removed)
            self.assertEqual(len([path for path in root.iterdir() if path.name != "manual-notes"]), 20)
            self.assertEqual((unknown / "keep.txt").read_text(encoding="utf-8"), "preserve")


class _CdpPage:
    url = "https://fixture.invalid/apply?token=PRIVATE"

    def __init__(self, root, *, stall=None, phase_hook=None, target_id=None, context_id=12,
                 response=None):
        self.root = root
        self.stall = stall
        self.phase_hook = phase_hook
        self.target_id = "a" * 32 if target_id is None else target_id
        self.context_id = context_id
        self.response = response
        self.calls = []
        self.cancelled = []
        self.pending_tasks = None
        self._impl_obj = SimpleNamespace(context=SimpleNamespace(new_cdp_session=self.create))

    async def phase(self, name):
        self.calls.append(name)
        if self.phase_hook:
            self.phase_hook(name)
        if name == self.stall:
            try:
                await asyncio.Future()
            finally:
                self.cancelled.append(name)

    async def create(self, implementation):
        assert implementation is self._impl_obj
        await self.phase("create")
        return self

    async def send(self, method, params):
        if method == "Target.getTargetInfo":
            assert params == {}
            await self.phase("target")
            return {"targetInfo": {"targetId": self.target_id, "type": "page"}}
        if method == "Page.createIsolatedWorld":
            assert params["frameId"] == self.target_id
            assert params["worldName"].startswith("mjobs-debug-dom-")
            assert set(params) == {"frameId", "worldName"}
            await self.phase("world")
            return {"executionContextId": self.context_id}
        assert method == "Runtime.evaluate"
        assert params["contextId"] == self.context_id
        assert params["expression"] == debug_capture_module._DOM_CAPTURE_SCRIPT
        assert params["returnByValue"] is True
        assert params["generatePreview"] is False
        assert params["silent"] is True
        assert params["disableBreaks"] is True
        assert 0 < params["timeout"] <= debug_capture_module.DOM_TIMEOUT_MS
        await self.phase("send")
        return self.response if self.response is not None else {
            "result": {"type": "string", "value": json.dumps({"root": self.root})}}

    async def detach(self):
        await self.phase("detach")

    def _sync(self, coroutine):
        async def run():
            try:
                return await coroutine
            finally:
                self.pending_tasks = len(asyncio.all_tasks() - {asyncio.current_task()})
        return asyncio.run(run())

    def evaluate(self, *_args):
        raise AssertionError("Page JavaScript must not be evaluated")


def _document(children):
    return {"nodeType": 9, "nodeName": "#document", "children": children,
            "documentURL": "https://PRIVATE.invalid/token=PRIVATE"}


class _PhaseBudgetClock:
    """Start the capture clock at the phase under test, not during fixture setup.

    asyncio waits and cancellation still use the real event-loop clock. Separate
    tests cover exhaustion of the shared total budget before a phase is entered.
    """
    def __init__(self, phase):
        self.phase = phase
        self.started = None

    def enter(self, phase):
        if phase == self.phase and self.started is None:
            self.started = time.monotonic()

    def monotonic(self):
        elapsed = 0.0 if self.started is None else time.monotonic() - self.started
        return 100.0 + elapsed


class NativeDomCaptureTests(unittest.TestCase):
    def snapshot(self, page, *, deadline=None, checkpoint=lambda: None):
        return debug_capture_module._dom_snapshot(
            page, deadline=time.monotonic() + 2 if deadline is None else deadline,
            checkpoint=checkpoint)

    def test_sync_bridge_rejection_closes_unstarted_capture(self):
        for error in (RuntimeError("PRIVATE bridge failure"), asyncio.CancelledError()):
            with self.subTest(error=type(error).__name__):
                page = _CdpPage(_document([]))
                received = []

                def reject(coroutine):
                    received.append(coroutine)
                    raise error

                page._sync = reject
                try:
                    dom = self.snapshot(page)
                    self.assertEqual(dom["status"], "OMITTED_CAPTURE_FAILED")
                    self.assertEqual(page.calls, [])
                    self.assertNotIn("PRIVATE", json.dumps(dom))
                    self.assertEqual(len(received), 1)
                    self.assertEqual(inspect.getcoroutinestate(received[0]), inspect.CORO_CLOSED)
                finally:
                    # Keep the intentionally failing baseline from leaking a warning.
                    for coroutine in received:
                        coroutine.close()

    def test_native_structure_omits_content_values_urls_and_custom_names(self):
        root = _document([{"nodeType": 1, "nodeName": "FORM", "attributes": ["id", "PRIVATE"],
            "children": [
                {"nodeType": 1, "nodeName": "INPUT", "attributes": [
                    "type", "password", "value", "PRIVATE", "role", "textbox", "name", "PRIVATE"]},
                {"nodeType": 1, "nodeName": "X-PRIVATE", "attributes": ["role", "PRIVATE"]},
                {"nodeType": 3, "nodeValue": "PRIVATE text"},
                {"nodeType": 1, "nodeName": "IFRAME", "attributes": ["src", "https://PRIVATE.invalid"],
                 "contentDocument": _document([{"nodeType": 1, "nodeName": "PRIVATE"}])},
                {"nodeType": 1, "nodeName": "DIV", "attributes": ["role", "PRIVATE" * 1000]},
            ]}])
        page = _CdpPage(root)
        dom = self.snapshot(page)
        self.assertEqual(dom["status"], "CAPTURED")
        self.assertEqual(dom["nodes"], [
            {"parent": None, "tag": "form"}, {"parent": 0, "tag": "input", "role": "textbox"},
            {"parent": 0, "tag": "other"}, {"parent": 0, "tag": "iframe"},
            {"parent": 0, "tag": "div"},
        ])
        self.assertEqual(dom["role_counts"], {"textbox": 1})
        self.assertTrue(dom["text_omitted"])
        self.assertTrue(dom["attributes_omitted"])
        self.assertTrue(dom["control_values_omitted"])
        self.assertLessEqual(len((json.dumps(dom, indent=2) + "\n").encode()),
                             debug_capture_module.MAX_DOM_BYTES)
        self.assertNotIn("PRIVATE", json.dumps(dom))
        self.assertNotIn("password", json.dumps(dom))
        self.assertEqual(page.calls, ["create", "target", "world", "send", "detach"])
        self.assertEqual(page.pending_tasks, 0)

    def test_controlled_dom_does_not_poll_durable_authority_for_each_local_node(self):
        # Simulate the cost of controlled dry-run database checks on Windows.
        clock = [100.0]
        page = _CdpPage(_document([{"nodeType": 1, "nodeName": "INPUT"} for _ in range(32)]))
        checked = []

        def check():
            checked.append(tuple(page.calls))
            clock[0] += .012

        with mock.patch.object(debug_capture_module, "time",
                               SimpleNamespace(monotonic=lambda: clock[0])):
            dom = self.snapshot(page, deadline=102.0, checkpoint=check)
        self.assertEqual(dom["status"], "CAPTURED")
        self.assertEqual(dom["element_counts"], {"input": 32})
        for index in range(len(page.calls) + 1):
            self.assertIn(tuple(page.calls[:index]), checked)
        self.assertLess(clock[0] - 100, .3)

    def test_wide_and_deep_documents_obey_retained_node_byte_and_depth_caps(self):
        wide = _document([{"nodeType": 1, "nodeName": "SECTION", "attributes": ["role", "progressbar"]}
                          for _ in range(1000)])
        deep = {"nodeType": 1, "nodeName": "DIV"}
        for _ in range(100):
            deep = {"nodeType": 1, "nodeName": "DIV", "children": [deep]}
        for root in (wide, _document([deep])):
            with self.subTest(kind="wide" if root is wide else "deep"):
                dom = debug_capture_module._sanitize_dom(root, lambda: None)
                self.assertEqual(dom["status"], "CAPTURED")
                self.assertTrue(dom["truncated"])
                self.assertLessEqual(len(dom["nodes"]), debug_capture_module.MAX_DOM_NODES)
                self.assertLessEqual(len((json.dumps(dom, indent=2) + "\n").encode()),
                                     debug_capture_module.MAX_DOM_BYTES)
                self.assertEqual(sum(dom["element_counts"].values()), len(dom["nodes"]))
                for index, node in enumerate(dom["nodes"]):
                    self.assertTrue(node["parent"] is None or 0 <= node["parent"] < index)
        self.assertLessEqual(len(dom["nodes"]), debug_capture_module.MAX_DOM_DEPTH)

    def test_publication_uses_lf_bytes_within_the_same_serialized_limit(self):
        wide = _document([{"nodeType": 1, "nodeName": "SECTION", "attributes": ["role", "progressbar"]}
                          for _ in range(1000)])
        dom = debug_capture_module._sanitize_dom(wide, lambda: None)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dom.json"
            debug_capture_module._atomic_json(path, dom)
            written = path.read_bytes()
        self.assertEqual(written, (json.dumps(dom, indent=2) + "\n").encode("utf-8"))
        self.assertNotIn(b"\r\n", written)
        self.assertLessEqual(len(written), debug_capture_module.MAX_DOM_BYTES)

    def test_each_stalled_protocol_phase_is_cancelled_without_background_tasks(self):
        for phase in ("create", "target", "world", "send", "detach"):
            clock = _PhaseBudgetClock(phase)
            with self.subTest(phase=phase), mock.patch.object(debug_capture_module, "DOM_TIMEOUT_MS", 40), \
                    mock.patch.object(debug_capture_module, "time", SimpleNamespace(monotonic=clock.monotonic)):
                page = _CdpPage(_document([]), stall=phase, phase_hook=clock.enter)
                started = time.monotonic()
                dom = self.snapshot(page, deadline=102.0)
                self.assertIsNotNone(clock.started)
                self.assertEqual(dom["status"], "OMITTED_TIMEOUT")
                self.assertLess(time.monotonic() - started, 10)
                self.assertEqual(page.cancelled, [phase])
                self.assertEqual(page.pending_tasks, 0)
                self.assertLessEqual(page.calls.count("detach"), 1)
                if phase == "create":
                    self.assertEqual(page.calls, ["create"])

    def test_expired_total_budget_starts_no_protocol_operation(self):
        page = _CdpPage(_document([]))
        dom = self.snapshot(page, deadline=time.monotonic() - 1)
        self.assertEqual(dom["status"], "OMITTED_TIMEOUT")
        self.assertEqual(page.calls, [])
        self.assertEqual(page.pending_tasks, 0)

    def test_installed_protocol_abort_wait_is_bounded_in_each_native_phase(self):
        try:
            from playwright._impl._connection import Channel, Connection, ProtocolCallback
        except ModuleNotFoundError:
            self.skipTest("Installed Playwright is required to verify its actual cancellation path")

        class NativeProtocolPage(_CdpPage):
            async def phase(self, name):
                self.calls.append(name)
                if self.phase_hook:
                    self.phase_hook(name)
                if name != self.stall:
                    return
                loop = asyncio.get_running_loop()
                self.sent = []
                self.transport_error = loop.create_future()
                self.callback = ProtocolCallback(loop, 1)
                transport = SimpleNamespace(on_error_future=self.transport_error, send=self.sent.append)
                connection = SimpleNamespace(_error=None, _transport=transport,
                    _send_message_to_server=lambda *_: self.callback)
                connection._abort = lambda *args: Connection._abort(connection, *args)
                channel = SimpleNamespace(_connection=connection, _object=SimpleNamespace(_guid="synthetic-cdp"))

                def release_stalled_callback():
                    if not self.callback.future.done():
                        self.callback.future.cancel()

                # A regression must fail promptly rather than hang the suite.
                guard = loop.call_later(30, release_stalled_callback)
                try:
                    await Channel._inner_send(channel, "send", None, {}, False)
                finally:
                    guard.cancel()

        for phase in ("create", "target", "world", "send", "detach"):
            clock = _PhaseBudgetClock(phase)
            with self.subTest(phase=phase), mock.patch.object(debug_capture_module, "DOM_TIMEOUT_MS", 50), \
                    mock.patch.object(debug_capture_module, "time", SimpleNamespace(monotonic=clock.monotonic)):
                page = NativeProtocolPage(_document([]), stall=phase, phase_hook=clock.enter)
                started = time.monotonic()
                dom = self.snapshot(page, deadline=102.0)
                self.assertIsNotNone(clock.started)
                self.assertEqual(dom["status"], "OMITTED_TIMEOUT")
                self.assertLess(time.monotonic() - started, 10)
                self.assertTrue(page.callback.future.cancelled())
                self.assertFalse(page.transport_error.done())
                self.assertEqual([message["method"] for message in page.sent], ["__abort__"])
                self.assertEqual(page.pending_tasks, 0)

    def test_elapsed_create_and_send_share_one_budget_and_cannot_start_late_detach(self):
        clock = [100.0]

        def advance(phase):
            clock[0] += .2 if phase == "create" else .15

        page = _CdpPage(_document([]), phase_hook=advance)
        with mock.patch.object(debug_capture_module, "time", SimpleNamespace(monotonic=lambda: clock[0])):
            dom = self.snapshot(page, deadline=102)
        self.assertEqual(dom["status"], "OMITTED_TIMEOUT")
        self.assertEqual(page.calls, ["create", "target"])
        self.assertEqual(page.pending_tasks, 0)

    def test_one_shot_caller_cancellation_during_dom_stops_capture_without_continuation(self):
        class Check:
            calls = 0
            cancelled_at = None
            pending = False

            def __call__(self):
                self.calls += 1
                if self.pending:
                    self.pending = False
                    self.cancelled_at = self.calls
                    raise RuntimeError("PRIVATE caller cancellation")

        check = Check()
        page = _CdpPage(_document([]), phase_hook=lambda phase: setattr(check, "pending", phase == "send"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "captures"
            result = capture_browser_failure(page, root, attempt_id="1" * 32,
                step="DETECT_FORM", configured_url=page.url, error=ValueError("primary"), check=check)
            self.assertIsNone(result)
            self.assertFalse((root / ("1" * 32)).exists())
        self.assertEqual(page.calls, ["create", "target", "world", "send"])
        self.assertEqual(check.calls, check.cancelled_at)
        self.assertEqual(page.pending_tasks, 0)

    def test_invalid_world_or_target_fails_closed_without_evaluation(self):
        for options in ({"target_id": "PRIVATE"}, {"context_id": True},
                        {"context_id": -1}, {"context_id": 2**53}):
            with self.subTest(options=options):
                page = _CdpPage(_document([]), **options)
                self.assertEqual(self.snapshot(page)["status"], "OMITTED_CAPTURE_FAILED")
                self.assertNotIn("send", page.calls)
                self.assertEqual(page.calls[-1], "detach")
                self.assertEqual(page.pending_tasks, 0)

    @mock.patch.object(debug_capture_module, "time", SimpleNamespace(monotonic=lambda: 100.0))
    def test_oversized_or_invalid_native_values_never_reach_json_decode(self):
        # Isolate reply validation from host scheduling. Only the capture clock
        # is fixed; asyncio waits and cleanup still use the real event-loop clock.
        for value in ("x" * (debug_capture_module.MAX_DOM_REPLY_BYTES + 1), "private-\u2603", ""):
            with self.subTest(length=len(value)), mock.patch.object(
                    debug_capture_module.json, "loads", side_effect=AssertionError("must not decode")) as decode:
                page = _CdpPage(None, response={"result": {"type": "string", "value": value}})
                dom = self.snapshot(page, deadline=102.0)
                self.assertEqual(dom["status"], "OMITTED_CAPTURE_FAILED")
                decode.assert_not_called()
                self.assertEqual(page.calls, ["create", "target", "world", "send", "detach"])
                self.assertEqual(page.pending_tasks, 0)
                self.assertNotIn("private", json.dumps(dom).lower())
        for response in ({"exceptionDetails": {"text": "PRIVATE"}},
                         {"result": {"type": "object", "value": {"root": {}}}},
                         {"result": {"type": "string", "value": '{"PRIVATE":1}'}},
                         {"result": {"type": "string", "value": 'invalid'}}):
            with self.subTest(response=response):
                page = _CdpPage(None, response=response)
                dom = self.snapshot(page, deadline=102.0)
                self.assertEqual(dom["status"], "OMITTED_CAPTURE_FAILED")
                self.assertNotIn("PRIVATE", json.dumps(dom))
                self.assertEqual(page.calls, ["create", "target", "world", "send", "detach"])
                self.assertEqual(page.pending_tasks, 0)

    def test_malformed_native_reply_obeys_deadline_after_sync_bridge_returns(self):
        dom_deadline = 100.0 + debug_capture_module.DOM_TIMEOUT_MS / 1000
        for returned_at, expected_status in (
                (dom_deadline - .001, "OMITTED_CAPTURE_FAILED"),
                (dom_deadline, "OMITTED_TIMEOUT")):
            clock = [100.0]
            page = _CdpPage(None, response={"result": {"type": "string", "value": ""}})

            def return_after_loop(coroutine, bridge=page._sync, clock=clock, returned_at=returned_at):
                result = bridge(coroutine)
                # All native work and cleanup finished; model time spent before
                # the sync bridge hands its malformed reply back to the caller.
                clock[0] = returned_at
                return result

            page._sync = return_after_loop
            with self.subTest(returned_at=returned_at), mock.patch.object(
                    debug_capture_module, "time", SimpleNamespace(monotonic=lambda clock=clock: clock[0])), \
                    mock.patch.object(debug_capture_module.json, "loads",
                        side_effect=AssertionError("must not decode")) as decode:
                dom = self.snapshot(page, deadline=102.0)
                self.assertEqual(dom["status"], expected_status)
                decode.assert_not_called()
                self.assertEqual(page.calls, ["create", "target", "world", "send", "detach"])
                self.assertEqual(page.pending_tasks, 0)



class NativeDomPackageRecoveryTests(unittest.TestCase):
    def test_native_dom_timeout_preserves_primary_error_in_saved_package(self):
        primary = RuntimeError("PRIMARY_BROWSER_ERROR")
        clock = _PhaseBudgetClock("send")
        page = _CdpPage(_document([]), stall="send", phase_hook=clock.enter)
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(debug_capture_module, "DOM_TIMEOUT_MS", 50), \
                mock.patch.object(debug_capture_module, "time",
                                  SimpleNamespace(monotonic=clock.monotonic)):
            capture = capture_browser_failure(
                page, Path(directory) / "captures", attempt_id="c" * 32, step="VALIDATE",
                configured_url=page.url, error=primary,
            )
            self.assertIsNotNone(capture)
            metadata_bytes = (capture / "metadata.json").read_bytes()
            metadata = json.loads(metadata_bytes)
            dom = json.loads((capture / "dom.json").read_bytes())
            self.assertEqual(dom["status"], "OMITTED_TIMEOUT")
            self.assertEqual(metadata["dom_snapshot"]["status"], "OMITTED_TIMEOUT")
            self.assertEqual(metadata["error"]["type"], "RuntimeError")
            self.assertEqual(metadata["error"]["message_length"], len(str(primary).encode()))
            self.assertRegex(metadata["error"]["message_fingerprint"], r"^[a-f0-9]{64}$")
            self.assertEqual(metadata["attempt_id"], "c" * 32)
            self.assertEqual(metadata["current_step"], "VALIDATE")
            self.assertNotIn("PRIMARY_BROWSER_ERROR", metadata_bytes.decode())
            self.assertNotIn("PRIVATE", json.dumps(dom))
            self.assertEqual(primary.args, ("PRIMARY_BROWSER_ERROR",))
            self.assertEqual(page.cancelled, ["send"])
            self.assertEqual(page.pending_tasks, 0)
            self.assertFalse((capture / "screenshot.png").exists())


if __name__ == "__main__":
    unittest.main()
