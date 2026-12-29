"""Headless chart reconciliation using worker-created SQLite records and fake HTTP."""
import os
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from tests.integration.test_campaign_analytics_worker_460 import SOURCE_LABEL, run_campaign_fixture


def test_worker_campaign_versions_reconcile_in_chart_drillthrough(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'browser-campaign.db').as_posix()}")
    try:
        _, first, second = run_campaign_fixture(store, tmp_path)
        with bound_browser_socket() as sock:
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", tmp_path,
                           "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
                log_level="error", timeout_graceful_shutdown=3,
            ))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    assert thread.is_alive() and time.monotonic() < deadline
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        page = browser.new_page(viewport={"width": 1280, "height": 900})
                        external = []

                        def local_only(route):
                            if urlsplit(route.request.url).netloc == urlsplit(origin).netloc:
                                route.continue_()
                            else:
                                external.append(route.request.url)
                                route.abort()

                        page.route("**/*", local_only)
                        page.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")
                        page.goto(origin, wait_until="domcontentloaded")
                        expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                        page.get_by_role("button", name="Sources", exact=True).click()
                        region = page.get_by_role("region", name="Campaign analytics")
                        card = region.locator("article").filter(has_text=SOURCE_LABEL)
                        daily = card.get_by_role("region", name="Daily campaign event totals")
                        expect(daily).to_be_visible()
                        artifact = os.environ.get("MJOBS_460_SCREENSHOT")
                        disclosure = daily.get_by_text("Search run records", exact=True)
                        if artifact and not disclosure.count():
                            daily.screenshot(path=Path(artifact))

                        expect(region.locator("article")).to_have_count(1)
                        expect(card.get_by_text("Discovered jobs: 2.", exact=False)).to_be_visible()
                        disclosure.click()
                        runs = daily.get_by_role("list", name="Search runs")
                        expect(runs.get_by_role("listitem")).to_have_count(2)
                        for operation, _, version in (first, second):
                            run = runs.get_by_role("listitem").filter(has_text=f"{operation}:1")
                            expect(run.get_by_title(version)).to_be_visible()
                            expect(run).to_contain_text("1 new job")
                        if artifact:
                            daily.screenshot(path=Path(artifact))

                        card.get_by_role("button", name="Responses", exact=False).click()
                        funnel = card.get_by_role("region", name="Funnel drill-through")
                        expect(funnel).to_contain_text("Showing 1 of 1 deduplicated record for responses.")
                        response = funnel.get_by_role("listitem")
                        expect(response).to_contain_text(first[1])
                        expect(response.get_by_title(first[2])).to_be_visible()
                        assert external == []
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                assert not thread.is_alive()
    finally:
        store.engine.dispose()
