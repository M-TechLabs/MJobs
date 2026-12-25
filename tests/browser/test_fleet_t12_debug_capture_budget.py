"""Native Chromium debug-capture budget and privacy regressions."""
from concurrent.futures import CancelledError
import json
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from PIL import Image
from playwright.sync_api import sync_playwright

from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.applications import debug_capture as debug_capture_module
from services.applications.mock_adapter import apply_mock
from services.applications.debug_capture import (
    capture_browser_failure, MAX_DOM_BYTES, MAX_DOM_NODES, MAX_DOM_DEPTH,
)
from services.applications.attempt_history import read_attempt_history
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


_HTML = """<!doctype html><html><body><main><h1>Synthetic fixture</h1>
<input name="synthetic" value="SYNTHETIC_PRIVATE_VALUE"></main></body></html>"""


class _BudgetCheck:
    """Caller-owned deadline and cooperative cancellation oracle."""
    def __init__(self, seconds, *, cancelled=False):
        self.started = time.monotonic()
        self.seconds = seconds
        self.cancelled = cancelled
        self.calls = 0
        self.remaining_calls = 0

    def _remaining(self):
        return max(0.0, self.seconds - (time.monotonic() - self.started))

    def remaining_seconds(self):
        self.remaining_calls += 1
        return self._remaining()

    def __call__(self):
        self.calls += 1
        if self.cancelled:
            raise CancelledError("synthetic cancellation")
        if self._remaining() <= 0:
            raise TimeoutError("synthetic caller deadline exhausted")


class DebugCaptureBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.context = self.browser.new_context()
        self.page = self.context.new_page()
        self.page.set_content(_HTML)

    def tearDown(self):
        self.context.close()

    @staticmethod
    def capture(page, root, attempt_id, check, error):
        return capture_browser_failure(
            page, root, attempt_id=attempt_id, step="DETECT_FORM",
            configured_url="https://fixture.invalid/apply/synthetic",
            error=error, check=check,
        )

    @staticmethod
    def assert_dom_captured(test, capture_path):
        raw = (capture_path / "dom.json").read_bytes()
        dom = json.loads(raw)
        test.assertEqual(dom["status"], "CAPTURED")
        test.assertEqual(dom["element_counts"], {
            "html": 1, "head": 1, "body": 1, "main": 1, "h1": 1, "input": 1})
        test.assertEqual(dom["role_counts"], {})
        test.assertFalse(dom["truncated"])
        test.assertLessEqual(len(raw), MAX_DOM_BYTES)
        test.assertLessEqual(len(dom["nodes"]), MAX_DOM_NODES)
        test.assertEqual(dom["depth_limit"], MAX_DOM_DEPTH)
        test.assertTrue(dom["text_omitted"])
        test.assertTrue(dom["attributes_omitted"])
        test.assertTrue(dom["control_values_omitted"])
        for index, node in enumerate(dom["nodes"]):
            test.assertTrue(node["parent"] is None or 0 <= node["parent"] < index)
        test.assertNotIn("SYNTHETIC_PRIVATE_VALUE", raw.decode())

    def test_real_renderer_stall_is_bounded_then_independent_capture_reads_back(self):
        original_screenshot = self.page.screenshot
        original_dom = debug_capture_module._dom_snapshot
        observed_screenshots = []
        observed_dom = []

        def capture_screenshot(*args, **kwargs):
            observed_screenshots.append({
                "timeout": kwargs["timeout"], "started": time.monotonic()})
            return original_screenshot(*args, **kwargs)

        def capture_dom(*args, **kwargs):
            observed_dom.append({
                "deadline": kwargs["deadline"], "started": time.monotonic()})
            return original_dom(*args, **kwargs)

        with tempfile.TemporaryDirectory(prefix="mjobs-t12-renderer-stall-") as directory:
            root = Path(directory) / "captures"
            root.mkdir()
            # Schedule, but do not wait for, a finite renderer stall after
            # filesystem fixture setup. Only this fixture may use page-world
            # evaluate; diagnostics must use the bounded isolated-world path.
            self.page.evaluate("""() => setTimeout(() => {
              const end = performance.now() + 1000;
              while (performance.now() < end) {}
            }, 0)""")
            with patch.object(self.page, "evaluate", side_effect=AssertionError(
                    "diagnostics must not evaluate in the page world")) as diagnostic_evaluate, \
                    patch.object(self.page, "screenshot", side_effect=capture_screenshot), \
                    patch.object(debug_capture_module, "_dom_snapshot", side_effect=capture_dom):
                check = _BudgetCheck(0.12)
                started = time.monotonic()
                stalled = self.capture(self.page, root, "a" * 32, check,
                                       RuntimeError("SYNTHETIC_ORIGINAL_FAILURE"))
            elapsed = time.monotonic() - started

            self.assertIsNone(stalled)
            self.assertLess(elapsed, 0.75)
            self.assertEqual(len(observed_dom), 1)
            deadline = observed_dom[0]["deadline"]
            self.assertLessEqual(deadline, check.started + check.seconds)
            self.assertLess(observed_dom[0]["started"], deadline)
            # DOM runs first and may exhaust the shared deadline. A screenshot
            # is required only when admitted before expiry, never after it.
            self.assertLessEqual(len(observed_screenshots), 1)
            for screenshot in observed_screenshots:
                self.assertGreater(screenshot["timeout"], 0)
                self.assertLessEqual(screenshot["timeout"], 120)
                self.assertLess(screenshot["started"], deadline)
                self.assertGreaterEqual(
                    screenshot["started"], observed_dom[0]["started"])
            if not observed_screenshots:
                self.assertLess(check._remaining(), 0.001)
            diagnostic_evaluate.assert_not_called()
            self.assertEqual(check.remaining_calls, 1)
            self.assertGreaterEqual(check.calls, 2)
            self.assertFalse((root / ("a" * 32) / "metadata.json").exists())

            # Let the scheduled renderer work finish, then verify a separate
            # synthetic page can produce a complete package and durable readback.
            time.sleep(max(0, 1.0 - elapsed) + 0.05)
            healthy_context = self.browser.new_context()
            try:
                healthy_page = healthy_context.new_page()
                healthy_page.set_content(_HTML)
                healthy_check = _BudgetCheck(5.0)
                healthy_phases = []
                healthy_started = time.monotonic()

                def observe(phase, operation):
                    def measured(*args, **kwargs):
                        began = time.monotonic()
                        record = {"phase": phase}
                        try:
                            result = operation(*args, **kwargs)
                            if phase == "dom" and isinstance(result, dict):
                                record["status"] = result.get("status")
                            return result
                        except Exception as error:
                            # Fixed phase/class/timing only: never publish paths,
                            # DOM content, exception messages, or caller values.
                            record["error_class"] = type(error).__name__
                            raise
                        finally:
                            record["elapsed_ms"] = round((time.monotonic() - began) * 1000, 3)
                            healthy_phases.append(record)
                    return measured

                with patch.object(healthy_page, "evaluate", side_effect=AssertionError(
                        "diagnostics must not evaluate in the page world")) as healthy_evaluate, \
                        patch.object(debug_capture_module, "_dom_snapshot",
                            observe("dom", debug_capture_module._dom_snapshot)), \
                        patch.object(debug_capture_module, "capture_redacted_screenshot",
                            observe("screenshot", debug_capture_module.capture_redacted_screenshot)), \
                        patch.object(debug_capture_module, "prune_debug_captures",
                            observe("retention", debug_capture_module.prune_debug_captures)), \
                        patch.object(debug_capture_module, "_atomic_json",
                            observe("publish", debug_capture_module._atomic_json)):
                    healthy = self.capture(healthy_page, root, "b" * 32, healthy_check,
                                           ValueError("SYNTHETIC_PRIMARY_ERROR"))
                healthy_evaluate.assert_not_called()

                self.assertIsNotNone(healthy, json.dumps({
                    "healthy_capture_elapsed_ms": round((time.monotonic() - healthy_started) * 1000, 3),
                    "checkpoints": healthy_check.calls, "remaining_reads": healthy_check.remaining_calls,
                    "phases": healthy_phases}, sort_keys=True))
                screenshot = healthy / "screenshot.png"
                with Image.open(screenshot) as image:
                    image.verify()
                metadata = json.loads((healthy / "metadata.json").read_text(encoding="utf-8"))
                self.assertEqual(metadata["screenshot"], {
                    "file": "screenshot.png", "status": "CAPTURED"})
                self.assert_dom_captured(self, healthy)
                self.assertGreaterEqual(healthy_check.calls, 3)
                self.assertEqual(healthy_check.remaining_calls, 1)
                serialized = ((healthy / "metadata.json").read_text(encoding="utf-8")
                              + (healthy / "dom.json").read_text(encoding="utf-8"))
                self.assertNotIn("SYNTHETIC_PRIVATE_VALUE", serialized)
                self.assertNotIn("SYNTHETIC_PRIMARY_ERROR", serialized)
            finally:
                healthy_context.close()


    def test_expired_and_precancelled_checks_do_no_browser_work(self):
        cases = (("expired", _BudgetCheck(0)),
                 ("cancelled", _BudgetCheck(5, cancelled=True)))
        for index, (label, check) in enumerate(cases):
            with self.subTest(label=label), tempfile.TemporaryDirectory(
                    prefix=f"mjobs-t12-{label}-") as directory:
                page = self.context.new_page()
                page.set_content(_HTML)
                with patch.object(page, "evaluate", side_effect=AssertionError(
                        "expired capture must not evaluate")) as evaluate, \
                        patch.object(page, "locator", side_effect=AssertionError(
                            "expired capture must not inspect locators")) as locator, \
                        patch.object(page, "screenshot", side_effect=AssertionError(
                            "expired capture must not screenshot")) as screenshot:
                    result = self.capture(page, Path(directory) / "captures",
                                          f"{index:032x}", check,
                                          RuntimeError("SYNTHETIC_FAILURE"))
                self.assertIsNone(result)
                evaluate.assert_not_called()
                locator.assert_not_called()
                screenshot.assert_not_called()
                self.assertEqual(check.calls, 1)
                page.close()

    def test_controlled_screenshot_failure_keeps_primary_error_and_private_values_out(self):
        check = _BudgetCheck(5.0)
        original_error = ValueError("SYNTHETIC_ORIGINAL_PRIVATE_VALUE")
        screenshot_error = "SYNTHETIC_SCREENSHOT_PRIVATE_VALUE"
        with tempfile.TemporaryDirectory(prefix="mjobs-t12-primary-error-") as directory:
            with patch.object(self.page, "evaluate", side_effect=AssertionError(
                    "diagnostics must not evaluate in the page world")) as evaluate, \
                    patch.object(self.page, "screenshot", side_effect=RuntimeError(
                        screenshot_error)):
                result = self.capture(self.page, Path(directory) / "captures",
                                      "c" * 32, check, original_error)

            evaluate.assert_not_called()
            self.assertIsNotNone(result)
            metadata_path = result / "metadata.json"
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            self.assertEqual(metadata["error"]["type"], "ValueError")
            self.assertEqual(metadata["error"]["message_length"],
                             len("SYNTHETIC_ORIGINAL_PRIVATE_VALUE"))
            self.assertEqual(metadata["screenshot"], {"file": None, "status": "FAILED"})
            self.assert_dom_captured(self, result)
            serialized = metadata_path.read_text(encoding="utf-8")
            serialized += (result / "dom.json").read_text(encoding="utf-8")
            self.assertNotIn("SYNTHETIC_ORIGINAL_PRIVATE_VALUE", serialized)
            self.assertNotIn(screenshot_error, serialized)
            self.assertEqual(str(original_error), "SYNTHETIC_ORIGINAL_PRIVATE_VALUE")
            self.assertGreaterEqual(check.calls, 3)
            self.assertEqual(check.remaining_calls, 1)

    def test_unsupported_collector_omits_dom_without_page_world_fallback(self):
        # Keep the real screenshot API, but deliberately expose no supported
        # native CDP bridge. The helper must retain an explicit omission and
        # cannot substitute an unbounded evaluation in the page's own world.
        unsupported = SimpleNamespace(
            url=self.page.url, locator=self.page.locator, screenshot=self.page.screenshot,
            evaluate=self.page.evaluate)
        with tempfile.TemporaryDirectory(prefix="mjobs-t12-unsupported-") as directory:
            with patch.object(unsupported, "evaluate", side_effect=AssertionError(
                    "unsupported diagnostics must not evaluate")) as evaluate:
                result = self.capture(unsupported, Path(directory), "d" * 32,
                                      _BudgetCheck(5.0), ValueError("PRIVATE_ORIGINAL"))
            evaluate.assert_not_called()
            self.assertIsNotNone(result)
            dom = json.loads((result / "dom.json").read_text(encoding="utf-8"))
            self.assertEqual(dom, {
                "status": "OMITTED_UNSUPPORTED_TRANSPORT", "element_counts": {},
                "role_counts": {}, "text_omitted": True, "attributes_omitted": True,
                "control_values_omitted": True})
            metadata = json.loads((result / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["screenshot"], {"file": "screenshot.png", "status": "CAPTURED"})
            self.assertEqual(metadata["dom_snapshot"]["status"], dom["status"])
            serialized = json.dumps(metadata) + json.dumps(dom)
            self.assertNotIn("PRIVATE_ORIGINAL", serialized)
            self.assertNotIn("SYNTHETIC_PRIVATE_VALUE", serialized)

class ConsumedDebugCaptureCallTests(unittest.TestCase):
    def test_apply_mock_forwards_budget_and_finishes_cancelled_diagnostics(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-t12-consumed-capture-") as directory, \
                fixture_server() as origin:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'fixture.db').as_posix()}"
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profile = dict(PROFILE, id="fixture", name="SYNTHETIC_NAME",
                           email="SYNTHETIC_EMAIL@example.invalid")
            store.save_profile(profile)
            try:
                discover(store, origin, "fixture")
                job = next(row for row in store.jobs()
                           if row["requisition"] == "B")
                application_id = prepare(store, job["id"], "fixture", root)
                budget = _BudgetCheck(30.0)
                observed_checks = []
                from playwright.sync_api import Locator
                with patch.object(Locator, "fill",
                                  side_effect=AssertionError("browser fill must not run")), \
                        patch.object(mock_adapter, "sync_playwright") as browser, \
                        patch.object(mock_adapter, "capture_browser_failure") as capture:
                    result = apply_mock(store, application_id, origin, root,
                                        submit=False, debug_capture=True, check=budget)
                browser.assert_not_called()
                capture.assert_not_called()
                observed_checks = capture.call_args_list
                from tests.review_required_fixtures import assert_review_required_application
                report = assert_review_required_application(
                    result, store, application_id, question_id="country",
                    reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
                self.assertIs(report["answer_review"][0]["review_required"], True)
                self.assertEqual(observed_checks, [])
                self.assertGreater(budget.calls, 0)
                self.assertEqual(result["state"], "REVIEW_REQUIRED")
                self.assertEqual(list((root / application_id / "debug-captures").glob(
                    "*/metadata.json")), [])
                self.assertEqual(store.application(application_id)["state"],
                                 "REVIEW_REQUIRED")
                self.assertEqual(httpx.get(
                    origin + "/ats/receipts/" + application_id).json(),
                    {"status": "not_found"})
                self.assertEqual(store.count("application_attempts"), 0)
                serialized = json.dumps(result) + repr(store.application(application_id))
                self.assertNotIn("SYNTHETIC_CONTROL_FAILURE_PRIVATE", serialized)
                self.assertNotIn("SYNTHETIC_EMAIL@example.invalid", serialized)
                self.assertNotIn("SYNTHETIC_NAME", serialized)

                store.engine.dispose()
                store = Store(database_url)
                history = read_attempt_history(store, "fixture", application_id)["attempts"]
                self.assertEqual(history, [])
            finally:
                store.engine.dispose()

if __name__ == "__main__":
    unittest.main()
