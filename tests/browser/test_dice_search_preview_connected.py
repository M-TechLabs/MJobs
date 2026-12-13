"""Connected browser proof for the explicit Dice preview workflow."""
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE
from cli.ui_navigation import navigate_to_tab

ROOT = Path(__file__).resolve().parents[2]
DICE_PATH = "/profiles/fixture/source-previews/dice"
SYNTHETIC_JOBS = [{
    "title": "Synthetic Platform Engineer",
    "company": "Fictional Dice Preview Co",
    "url": "https://www.dice.com/job-detail/synthetic-preview-123",
}]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class DiceSearchPreviewConnectedBrowserTests(unittest.TestCase):
    def test_jobs_preview_is_explicit_scoped_and_ephemeral(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-dice-preview-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'dice-preview.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "name": "Other Fixture"})

            calls = []

            def fixed_local_search(keyword, location=None):
                calls.append((keyword, location))
                return [dict(job) for job in SYNTHETIC_JOBS]

            # The API module patch is the stable seam for the follow-up static import;
            # patch the current lazy leaf import too so no outbound call can occur.
            from apps.api import dice_preview as dice_api
            from services.discovery import dice_preview as dice_leaf
            api_patch = patch.object(dice_api, "search_dice_jobs", fixed_local_search, create=True)
            leaf_patch = patch.object(dice_leaf, "search_dice_jobs", fixed_local_search)
            api_patch.start()
            leaf_patch.start()

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(
                store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                operation_mode="PERSONAL",
            )
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", timeout_graceful_shutdown=5))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            external_requests = []
            unexpected_mutations = []
            try:
                thread.start()
                from time import monotonic, sleep
                deadline = monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or monotonic() > deadline:
                        self.fail("Isolated Dice preview API did not start")
                    sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    try:
                        context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")

                        def loopback_only(route):
                            request = route.request
                            parsed = urlsplit(request.url)
                            if (parsed.scheme, parsed.netloc) != ("http", urlsplit(origin).netloc):
                                external_requests.append(request.url)
                                route.abort()
                            elif parsed.path.lower().endswith(("/submit", "/mock-run", "/apply")):
                                unexpected_mutations.append((request.method, parsed.path))
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", loopback_only)
                        page = context.new_page()
                        page.set_default_timeout(10000)
                        page.goto(origin, wait_until="domcontentloaded")
                        expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                        expect(page.locator(".layout")).to_contain_text("External submission OFF")
                        expect(page.get_by_role("region", name="Dice job preview", exact=True)).to_be_visible()
                        self.assertEqual(calls, [], "Mounting Jobs must not call Dice")

                        # Exercise the established navigation path and reassert no auto-search.
                        navigate_to_tab(page, "Jobs")
                        expect(page.get_by_role("region", name="Dice job preview", exact=True)).to_be_visible()
                        self.assertEqual(calls, [])
                        self.assertFalse(any(urlsplit(url).path == DICE_PATH for url in external_requests))
                        self.assertEqual(unexpected_mutations, [])

                        preview = page.get_by_role("region", name="Dice job preview", exact=True)
                        preview.get_by_label("Keyword", exact=True).fill("  synthetic platform  ")
                        preview.get_by_label("Location (optional)", exact=True).fill("  Remote  ")
                        with page.expect_response(lambda response:
                                urlsplit(response.url).path == DICE_PATH
                                and response.request.method == "POST") as submitted:
                            preview.get_by_role("button", name="Preview Dice jobs", exact=True).click()
                        response = submitted.value
                        self.assertEqual(response.status, 200, response.text())
                        self.assertEqual(response.request.post_data_json, {
                            "keyword": "synthetic platform", "location": "Remote",
                        })
                        self.assertEqual(calls, [("synthetic platform", "Remote")])
                        self.assertEqual(response.json(), {"provider": "dice", "jobs": SYNTHETIC_JOBS})
                        result_link = page.get_by_role("link", name="Synthetic Platform Engineer", exact=True)
                        expect(result_link).to_have_attribute(
                            "href", "https://www.dice.com/job-detail/synthetic-preview-123")
                        expect(result_link).to_have_attribute("target", "_blank")
                        expect(preview).to_contain_text("Fictional Dice Preview Co")
                        self.assertEqual(external_requests, [])
                        self.assertEqual(unexpected_mutations, [])

                        page.reload(wait_until="domcontentloaded")
                        expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                        expect(page.get_by_role("region", name="Dice job preview", exact=True)).to_be_visible()
                        expect(page.get_by_role("link", name="Synthetic Platform Engineer", exact=True)).to_have_count(0)
                        self.assertEqual(calls, [("synthetic platform", "Remote")])
                    finally:
                        context.close()
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                api_patch.stop()
                leaf_patch.stop()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated Dice preview API did not stop")
            self.assertEqual(external_requests, [])
            self.assertEqual(unexpected_mutations, [])


if __name__ == "__main__":
    unittest.main()
