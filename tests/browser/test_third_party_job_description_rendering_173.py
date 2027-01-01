"""Connected synthetic proof for third-party job-description text handling."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
import unittest

import httpx
from playwright.sync_api import expect, sync_playwright
import uvicorn
from sqlalchemy import update

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.collect import collect_source, configure_source
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
EXPECTED_PREFIX = (
    "Role summary\nBuild reliable services.\n- Keep the fixture readable.\n"
    "Visible label tail\nAlias kept alias label tail\nCalc label\n"
    "Visible nested calc label\nExponent label\n"
    "Invalid calc visible invalid calc label\nVisible auto wrapper label\n"
    "Unary visible unary label ok\nUnary ok\nFlex basis label\n"
    "Flex grow visible flex grow label\nGrid track label\nGrid auto visible\n"
    "valid invalid flex calc visible label"
)


@contextmanager
def collected_lever_job():
    with tempfile.TemporaryDirectory(prefix="mjobs-job-description-173-") as directory:
        root = Path(directory)
        store = Store(f"sqlite:///{(root / 'description.db').as_posix()}")
        try:
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            source_id = configure_source(store, "global:description-fixture", provider="lever")
            description = (
                "<h2>Role summary</h2><p>Build reliable services.</p>"
                "<ul><li>Keep the fixture readable.</li></ul>"
                "<p>Visible label <span style='width:0; overflow:hidden'>"
                "<span style='width:inherit; overflow:hidden; height:10px'>"
                "Inherited clipped sentinel</span></span> tail</p>"
                "<p>Alias <span style='-webkit-clip-path: inset(50%); clip-path: none'>"
                "kept alias label</span> "
                "<span style='clip-path: none; -webkit-clip-path: inset(50%)'>"
                "hidden alias sentinel</span>tail</p>"
                "<p>Calc <span style='width:calc(0px); overflow:hidden'>"
                "hidden calc sentinel</span> label</p>"
                "<div style='width:calc(0px + 0px)'><div style='width:inherit'>"
                "<div style='width:100%; overflow-x:hidden; height:10px'>"
                "nested calc clipped sentinel</div></div></div>"
                "<div style='width:calc(200px)'><div style='width:inherit'>"
                "<div style='width:100%; overflow-x:visible; height:10px'>"
                "Visible nested calc label</div></div></div>"
                "<p>Exponent <span style='width:0e0px; overflow-x:hidden'>"
                "exponent clipped sentinel</span> label</p>"
                "<p>Invalid calc <span style='width:calc(0px+0px); overflow-x:hidden'>"
                "visible invalid calc</span> label</p>"
                "<div style='width:calc(0px)'><div>"
                "<div style='width:100%; overflow-x:hidden; height:10px'>"
                "auto wrapper clipped sentinel</div>Visible auto wrapper label</div></div>"
                "<p>Unary <span style='width:calc(- 0px); overflow-x:hidden'>"
                "visible unary label</span> ok</p>"
                "<p>Unary <span style='width:calc(-0px); overflow-x:hidden'>"
                "valid unary clipped sentinel</span> ok</p>"
                "<div style='display:flex'><span style='flex:0 0 0px; "
                "overflow:hidden'>flex basis clipped sentinel</span>"
                "<span>Flex basis label</span></div>"
                "<div style='display:flex; width:200px'>"
                "<span style='width:0; flex:1 1 auto; overflow:hidden'>"
                "Flex grow visible</span><span> flex grow label</span></div>"
                "<div style='display:grid; grid-template-columns:0px 1fr; "
                "width:200px'><span style='overflow:hidden'>"
                "grid track clipped sentinel</span>"
                "<span>Grid track label</span></div>"
                "<div style='display:grid; width:calc(0px)'><div>"
                "<div style='width:100%; overflow-x:hidden; height:20px'>"
                "Grid auto visible</div></div></div>"
                "<div style='display:flex; width:calc(0px)'>"
                "<div style='overflow:hidden'><div style='width:100%; "
                "overflow-x:hidden; height:20px'>"
                "flex auto clipped sentinel</div></div></div>"
                "<p style='display:flex'><span style='flex:0 0 "
                "calc(0px+0px); overflow:hidden'>"
                "valid invalid flex calc visible</span><span> label</span></p><p>"
                + "Routine role note. " * 3_000
                + "</p>"
            )

            def fixture_response(request):
                if (request.url.host != "api.lever.co" or request.method != "GET"
                        or request.url.path != "/v0/postings/description-fixture"
                        or dict(request.url.params) != {
                            "mode": "json", "skip": "0", "limit": "100",
                        }):
                    raise AssertionError("Unexpected synthetic adapter request")
                return httpx.Response(200, json=[{
                    "id": "00000000-0000-4000-8000-000000000173",
                    "text": "Synthetic Description Role",
                    "description": description,
                    "categories": {"location": "Remote, United States"},
                    "workplaceType": "remote",
                    "hostedUrl": "https://jobs.lever.co/description-fixture/00000000-0000-4000-8000-000000000173",
                    "applyUrl": "https://jobs.lever.co/description-fixture/00000000-0000-4000-8000-000000000173/apply",
                }])

            collect_source(
                store, source_id, "fixture", transport=httpx.MockTransport(fixture_response),
            )
            job = store.jobs(profile_id="fixture", limit=10)[0]
            yield store, root, job
        finally:
            store.engine.dispose()


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class ThirdPartyJobDescriptionRendering173Tests(unittest.TestCase):
    def test_normalized_description_is_text_through_storage_api_and_mounted_detail(self):
        with collected_lever_job() as (store, root, job):
            self.assertEqual(len(job["description"]), 50_000)
            self.assertTrue(job["description"].startswith(EXPECTED_PREFIX))
            for sentinel in (
                "Inherited clipped sentinel",
                "hidden alias sentinel",
                "hidden calc sentinel",
                "nested calc clipped sentinel",
                "exponent clipped sentinel",
                "auto wrapper clipped sentinel",
                "valid unary clipped sentinel",
                "flex basis clipped sentinel",
                "grid track clipped sentinel",
                "flex auto clipped sentinel",
            ):
                self.assertNotIn(sentinel, job["description"])

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = thread = None
            thread_started = False
            external_requests = []
            try:
                app = create_app(
                    store, "http://127.0.0.1:1", root,
                    "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
                )
                server = uvicorn.Server(uvicorn.Config(
                    app, log_level="error", timeout_graceful_shutdown=3,
                ))
                thread = threading.Thread(
                    target=server.run, kwargs={"sockets": [sock]}, daemon=True,
                )
                thread.start()
                thread_started = True
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated description API did not start")
                    time.sleep(0.02)

                api_response = httpx.get(
                    f"{origin}/jobs/{job['id']}?profile_id=fixture", timeout=5,
                )
                self.assertEqual(api_response.status_code, 200)
                self.assertEqual(api_response.json()["description"], job["description"])
                self.assertEqual(len(api_response.json()["description"]), 50_000)

                with sync_playwright() as playwright:
                    with ExitStack() as cleanup:
                        browser = playwright.chromium.launch(headless=True)
                        cleanup.callback(browser.close)
                        context = browser.new_context()
                        cleanup.callback(context.close)

                        def local_only(route):
                            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                external_requests.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.set_default_timeout(8000)
                        page.goto(origin, wait_until="domcontentloaded")
                        active_profile = page.get_by_label("Active profile", exact=True)
                        expect(active_profile.locator("option[value='fixture']")).to_have_count(1)
                        active_profile.select_option("fixture")
                        expect(active_profile).to_have_value("fixture")

                        card = page.locator(".job-card").filter(
                            has_text="Synthetic Description Role",
                        )
                        expect(card).to_be_visible()
                        with page.expect_response(lambda response:
                                urlsplit(response.url).path == f"/jobs/{job['id']}"
                                and parse_qs(urlsplit(response.url).query).get("profile_id")
                                == ["fixture"]):
                            card.click()
                        description = page.locator(".job-detail pre.description")
                        expect(description).to_have_text(job["description"])
                        self.assertEqual(description.locator("*").count(), 0)

                        # Legacy literal markup remains text in React's normal text context.
                        legacy_text = "<strong>Historical literal marker</strong>"
                        with store.engine.begin() as connection:
                            connection.execute(update(m.jobs).where(
                                m.jobs.c.id == job["id"],
                            ).values(description=legacy_text))
                        legacy_api_response = httpx.get(
                            f"{origin}/jobs/{job['id']}?profile_id=fixture", timeout=5,
                        )
                        self.assertEqual(legacy_api_response.status_code, 200)
                        self.assertEqual(legacy_api_response.json()["description"], legacy_text)
                        page.reload(wait_until="domcontentloaded")
                        active_profile = page.get_by_label("Active profile", exact=True)
                        expect(active_profile).to_have_value("fixture")
                        card = page.locator(".job-card").filter(
                            has_text="Synthetic Description Role",
                        )
                        expect(card).to_be_visible()
                        card.click()
                        description = page.locator(".job-detail pre.description")
                        expect(description).to_have_text(legacy_text)
                        self.assertEqual(description.locator("strong").count(), 0)
                    self.assertEqual(external_requests, [])
            finally:
                try:
                    if server is not None and thread_started:
                        server.should_exit = True
                finally:
                    try:
                        if thread is not None and thread_started:
                            thread.join(timeout=15)
                    finally:
                        sock.close()
                if thread is not None and thread_started and thread.is_alive():
                    raise AssertionError("Isolated description API did not stop")
