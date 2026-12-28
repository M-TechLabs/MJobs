"""Deterministic host-load regression for bounded native DOM diagnostics."""
import asyncio
import json
import time
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from services.applications import debug_capture as debug_capture_module


class DebugCaptureDomDeadlineTests(unittest.TestCase):
    def test_host_load_delayed_protocol_phases_within_deadline_still_capture_dom(self):
        from playwright._impl._cdp_session import CDPSession

        marker = "SYNTHETIC_HOST_LOAD_DOM_58c1"
        html = (f"<main role='main'><form><input name='email' value='{marker}'>"
                f"<p>{marker}</p></form></main>")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--disable-gpu"])
            try:
                page = browser.new_page()
                page.set_content(html)
                original_send = CDPSession.send
                delayed_methods = []

                async def delayed_send(session, method, *args, **kwargs):
                    delayed_methods.append(method)
                    # Deterministic model of host-load latency: each healthy
                    # native phase completes inside its 300 ms stall bound while
                    # the aggregate exceeds the old single 300 ms slice.
                    await asyncio.sleep(0.12)
                    return await original_send(session, method, *args, **kwargs)

                with patch.object(CDPSession, "send", new=delayed_send):
                    dom = debug_capture_module._dom_snapshot(
                        page, deadline=time.monotonic() + 2, checkpoint=lambda: None)
                self.assertEqual(dom["status"], "CAPTURED")
                self.assertEqual(dom["element_counts"].get("form"), 1)
                self.assertEqual(dom["element_counts"].get("input"), 1)
                self.assertEqual(delayed_methods, [
                    "Target.getTargetInfo", "Page.createIsolatedWorld", "Runtime.evaluate"])
                raw = json.dumps(dom)
                self.assertNotIn(marker, raw)
                self.assertLessEqual(len((json.dumps(dom, indent=2) + "\n").encode()),
                                     debug_capture_module.MAX_DOM_BYTES)
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
