"""Synthetic browser-to-package privacy checks for failure diagnostics."""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image
from playwright.sync_api import sync_playwright

from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.applications import debug_capture as debug_capture_module
from services.applications.mock_adapter import apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


class DebugCapturePackagePrivacyTests(unittest.TestCase):
    def test_fixture_browser_failure_package_redacts_visual_and_serialized_canaries(self):
        canaries = (
            "SYNTHETIC_CONTACT@example.invalid",
            "SYNTHETIC_TOKEN_81f1a9",
            "SYNTHETIC_NAME_3a8f2d",
            "SYNTHETIC_FORM_VALUE_2c71b4",
            "SYNTHETIC_CANVAS_619fd0",
            "SYNTHETIC_IMAGE_04ad22",
            "SYNTHETIC_FAILURE_783ac4",
        )
        with tempfile.TemporaryDirectory() as directory, fixture_server() as origin:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'fixture.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profile = dict(PROFILE, id="fixture", name="SYNTHETIC_NAME_3a8f2d",
                           email="SYNTHETIC_FORM_VALUE_2c71b4@example.invalid")
            store.save_profile(profile)
            try:
                discover(store, origin, "fixture")
                job = next(row for row in store.jobs() if row["requisition"] == "B")
                app_id = prepare(store, job["id"], "fixture", root)
                from playwright.sync_api import Locator

                with patch.object(Locator, "fill",
                                  side_effect=AssertionError("browser fill must not run")), \
                        patch.object(mock_adapter, "sync_playwright") as browser, \
                        patch.object(mock_adapter, "capture_browser_failure") as capture:
                    result = apply_mock(store, app_id, origin, root, debug_capture=True)
                browser.assert_not_called()
                capture.assert_not_called()
                from tests.review_required_fixtures import assert_review_required_application
                report = assert_review_required_application(
                    result, store, app_id, question_id="country",
                    reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
                self.assertIs(report["answer_review"][0]["review_required"], True)
                self.assertEqual(result["state"], "REVIEW_REQUIRED")
                self.assertEqual(result["trace"][-1], "QUESTION_PREFLIGHT_UNKNOWN")
                self.assertEqual(store.count("application_attempts"), 0)
                self.assertEqual(httpx.get(origin + "/ats/receipts/" + app_id).json(),
                                 {"status": "not_found"})
                self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                                 {"review": 0, "submit": 0})
                captures = list((root / app_id / "debug-captures").glob("*/metadata.json"))
                self.assertEqual(captures, [])
                serialized = json.dumps(report) + json.dumps(result) + repr(
                    store.application(app_id))
                with store.engine.connect() as connection:
                    from packages.persistence import models as m
                    from sqlalchemy import select
                    audit_payloads = list(connection.execute(select(m.audit.c.payload).where(
                        m.audit.c.entity_id == app_id)).scalars())
                serialized += json.dumps(audit_payloads)
                for canary in canaries:
                    self.assertNotIn(canary, serialized)
            finally:
                store.engine.dispose()

    def test_native_dom_snapshot_has_bounded_topology_without_private_attributes(self):
        marker = "SYNTHETIC_PRIVATE_DOM_72b1"
        html = f'''<main role="main"><form id="{marker}" action="/{marker}?token={marker}">
          <input name="{marker}" value="{marker}" type="password" role="textbox">
          <textarea>{marker}</textarea><x-private-dom-72b1 role="{marker}">{marker}</x-private-dom-72b1>
          </form>{'<section role="progressbar"></section>' * 1000}</main>'''
        with tempfile.TemporaryDirectory() as directory, sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--disable-gpu"])
            try:
                page = browser.new_page()
                page.set_content(html)
                capture = debug_capture_module.capture_browser_failure(
                    page, Path(directory), attempt_id="2" * 32, step="VALIDATE",
                    configured_url="https://fixture.invalid/apply", error=RuntimeError(marker))
                self.assertIsNotNone(capture)
                raw = (capture / "dom.json").read_bytes()
                dom = json.loads(raw)
                self.assertEqual(dom["status"], "CAPTURED")
                self.assertTrue(dom["truncated"])
                self.assertLessEqual(len(raw), debug_capture_module.MAX_DOM_BYTES)
                self.assertLessEqual(len(dom["nodes"]), debug_capture_module.MAX_DOM_NODES)
                self.assertEqual(dom["role_counts"].get("textbox"), 1)
                self.assertNotIn(marker, raw.decode())
                self.assertNotIn("x-private-dom-72b1", raw.decode())
                self.assertNotIn("password", raw.decode())
                self.assertEqual(sum(dom["element_counts"].values()), len(dom["nodes"]))
                for index, node in enumerate(dom["nodes"]):
                    self.assertTrue(node["parent"] is None or 0 <= node["parent"] < index)
            finally:
                browser.close()

    def test_unacknowledged_native_dom_abort_is_bounded_and_transport_recovers(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--disable-gpu"])
            try:
                page = browser.new_page()
                page.set_content("<main><form><input role='textbox'></form></main>")
                connection = page._impl_obj._connection
                transport = connection._transport
                original_send = transport.send
                blocked = []
                aborts = []
                guards = []

                def release_callback(identity):
                    callback = connection._callbacks.get(identity)
                    if callback is not None and not callback.future.done():
                        callback.future.cancel()

                def withhold_owned_dom_reply(message):
                    params = message.get("params", {})
                    if message.get("method") == "send" and params.get("method") == "Runtime.evaluate":
                        blocked.append(message["id"])
                        # Fail promptly under the old unbounded abort behavior.
                        guards.append(connection._loop.call_later(1.5, release_callback, message["id"]))
                        return
                    if message.get("method") == "__abort__" and params.get("id") in blocked:
                        aborts.append(params["id"])
                        return
                    original_send(message)

                try:
                    with patch.object(transport, "send", side_effect=withhold_owned_dom_reply):
                        started = time.monotonic()
                        dom = debug_capture_module._dom_snapshot(
                            page, deadline=started + .6, checkpoint=lambda: None)
                        elapsed = time.monotonic() - started
                finally:
                    for guard in guards:
                        guard.cancel()
                self.assertEqual(dom["status"], "OMITTED_TIMEOUT")
                self.assertLess(elapsed, 1)
                self.assertEqual(len(blocked), 1)
                self.assertEqual(aborts, blocked)
                self.assertTrue(connection._callbacks[blocked[0]].future.cancelled())
                self.assertFalse(transport.on_error_future.done())

                async def remaining_owned_tasks():
                    return sum(task.get_name() == "mjobs-debug-dom-operation" for task in asyncio.all_tasks())

                self.assertEqual(page._sync(remaining_owned_tasks()), 0)
                recovered = debug_capture_module._dom_snapshot(
                    page, deadline=time.monotonic() + .6, checkpoint=lambda: None)
                self.assertEqual(recovered["status"], "CAPTURED")
            finally:
                browser.close()

    def test_isolated_collector_bounds_document_reply_before_driver_decode(self):
        from playwright._impl._cdp_session import CDPSession

        marker = "RAW_DOM_PRIVATE_b3d2"
        large = marker * 20000
        html = (f'<main role="main"><form><input role="textbox" value="{large}">'
                f'<div role="{large}" data-secret="{large}">{large}</div></form>'
                + '<section role="progressbar"></section>' * 5000 + '</main>')
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--disable-gpu"])
            try:
                page = browser.new_page()
                page.set_content(html)
                # The same collector in the page world would throw or return
                # attacker values. The fresh isolated world must use its own
                # native prototypes and omit private DOM content before CDP.
                page.evaluate("""() => {
                  Object.defineProperty(Node.prototype, 'firstChild', {get() { throw new Error('page getter'); }});
                  Object.defineProperty(Node.prototype, 'nextSibling', {get() { throw new Error('page getter'); }});
                  Element.prototype.getAttribute = () => { throw new Error('page getter'); };
                }""")
                replies, methods = [], []
                original_send = CDPSession.send

                async def observe(session, method, *args, **kwargs):
                    methods.append(method)
                    result = await original_send(session, method, *args, **kwargs)
                    if method == "Runtime.evaluate":
                        replies.append(result)
                    return result

                with patch.object(CDPSession, "send", new=observe):
                    dom = debug_capture_module._dom_snapshot(
                        page, deadline=time.monotonic() + 2, checkpoint=lambda: None)
                self.assertEqual(dom["status"], "CAPTURED")
                self.assertTrue(dom["truncated"])
                self.assertEqual(dom["role_counts"].get("textbox"), 1)
                self.assertNotIn("DOM.getDocument", methods)
                self.assertNotIn("Page.getFrameTree", methods)
                self.assertEqual(len(replies), 1)
                encoded = replies[0]["result"]["value"]
                self.assertLessEqual(len(encoded.encode("ascii")), debug_capture_module.MAX_DOM_REPLY_BYTES)
                self.assertNotIn(marker, json.dumps(replies))
                self.assertLessEqual(len((json.dumps(dom, indent=2) + "\n").encode()),
                                     debug_capture_module.MAX_DOM_BYTES)
            finally:
                browser.close()

    @staticmethod
    def _uniformly_redacted_or_blank(image):
        pixels = set(image.get_flattened_data())
        return pixels.issubset({(0, 0, 0), (255, 255, 255)})

    @staticmethod
    def _contains_visible_content(image):
        return any(0 < max(pixel) < 255 for pixel in image.get_flattened_data())

    @staticmethod
    def _fully_masked_black(image):
        return image.width > 0 and image.height > 0 and all(
            pixel == (0, 0, 0) for pixel in image.get_flattened_data()
        )


if __name__ == "__main__":
    unittest.main()
