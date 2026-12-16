"""Connected Automation counts retain their selected-profile attribution."""
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from fixtures.browser_ports import bound_browser_socket
from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, now
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(), "Build apps/web before browser acceptance")
class AutomationProfileCountsBrowserTests(unittest.TestCase):
    def test_delayed_failed_and_stale_profile_refreshes_do_not_relabel_counts(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-automation-counts-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'counts.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profiles = {}
            for profile_id, count in (("fixture", 1), ("other", 2)):
                store.save_profile({**copy.deepcopy(PROFILE), "id": profile_id,
                                    "email": f"{profile_id}@example.invalid"})
                profiles[profile_id] = (store.profile(profile_id)["version"], count)
            with store.engine.begin() as connection:
                connection.execute(m.companies.insert().values(
                    id="counts-company", name="Synthetic counts company", domain="example.invalid"))
                for profile_id, (version, count) in profiles.items():
                    for index in range(count):
                        identifier = f"{profile_id}-{index}"
                        connection.execute(m.jobs.insert().values(
                            id=identifier, company_id="counts-company", requisition=identifier,
                            title="Synthetic role", description="Synthetic fixture", skills=[],
                            location="Remote", remote_type="REMOTE", attributes={}))
                        connection.execute(m.routes.insert().values(
                            id=identifier, job_id=identifier, company_id="counts-company",
                            provider="greenhouse", tenant="synthetic", requisition=identifier,
                            url=f"https://example.invalid/apply/{identifier}"))
                        connection.execute(m.applications.insert().values(
                            id=identifier, job_id=identifier, route_id=identifier,
                            profile_id=profile_id, profile_version=version, state="PREPARED",
                            target="MOCK", fact_ids=[], trace=[], document_version=1, created_at=now()))
                    for index in range(count + 1):
                        connection.execute(m.operations.insert().values(
                            id=f"queue-{profile_id}-{index}", kind="DISCOVER", entity_id=profile_id,
                            params={}, state="QUEUED", error=None, updated_at=now()))
                recent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
                for app_id, profile_id, target, state, confirmation in (
                    ("confirmed-real-fixture", "fixture", "REAL", "CONFIRMED",
                     {"receipt": "synthetic-real-receipt"}),
                    ("confirmed-mock-other", "other", "MOCK", "CONFIRMED",
                     {"receipt": "MOCK-synthetic-receipt"}),
                    ("manual-reported-other", "other", "EXTERNAL_REPORTED",
                     "EXTERNALLY_APPLIED", None),
                ):
                    job_id = f"job-{app_id}"
                    connection.execute(m.jobs.insert().values(
                        id=job_id, company_id="counts-company", requisition=job_id,
                        title="Synthetic receipt-count role", description="Synthetic fixture",
                        skills=[], location="Remote", remote_type="REMOTE", attributes={}))
                    connection.execute(m.routes.insert().values(
                        id=f"route-{app_id}", job_id=job_id, company_id="counts-company",
                        provider="greenhouse", tenant="synthetic", requisition=job_id,
                        url=f"https://example.invalid/apply/{app_id}"))
                    connection.execute(m.applications.insert().values(
                        id=app_id, job_id=job_id, route_id=f"route-{app_id}",
                        profile_id=profile_id, profile_version=profiles[profile_id][0],
                        state=state, target=target, fact_ids=[], trace=[], document_version=1,
                        confirmation=confirmation, created_at=now(), submitted_at=recent))

            app = create_app(store, "http://127.0.0.1:1", ROOT,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated Automation API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    external = []

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.get_by_label("Active profile", exact=True).select_option("fixture")
                    page.get_by_role("button", name="Automation", exact=True).click()
                    overview = page.get_by_role("region", name="Automation overview")
                    queue = overview.get_by_text("Durable queue depth", exact=True).locator("..").locator("dd")
                    pending = overview.get_by_text("Pending applications", exact=True).locator("..").locator("dd")
                    daily = overview.get_by_text(
                        "Daily submission count (rolling 24 hours, UTC)", exact=True
                    ).locator("..").locator("dd")
                    expect(queue).to_have_text("2 (2 queued, 0 running)")
                    expect(pending).to_have_text("1")
                    expect(daily).to_have_text("1")
                    expect(overview.get_by_text("External application submission", exact=True).locator("..").locator("dd")).to_have_text("OFF")
                    default_readback = page.request.get(
                        f"{origin}/applications?profile_id=fixture").json()
                    self.assertEqual(set(default_readback), {"applications", "pending_count"})
                    profile_readback = page.request.get(
                        f"{origin}/applications?profile_id=fixture&include_daily_submission_count=true").json()
                    self.assertEqual(profile_readback["daily_submission_count"], 1)
                    self.assertEqual(profile_readback["daily_submission_count_window"],
                                     "ROLLING_24H_UTC")
                    self.assertEqual(profile_readback["daily_submission_count_scope"], "PROFILE")
                    workspace_readback = page.request.get(
                        f"{origin}/applications?include_daily_submission_count=true").json()
                    self.assertEqual(workspace_readback["daily_submission_count"], 1)
                    self.assertEqual(workspace_readback["daily_submission_count_scope"], "WORKSPACE")
                    workspace_pending_readback = page.request.get(f"{origin}/applications").json()
                    self.assertEqual(set(workspace_pending_readback), {"applications", "pending_count"})
                    self.assertEqual(workspace_pending_readback["pending_count"], 3)

                    held = []

                    def hold_response(route):
                        held.append((route, route.fetch()))

                    other_url = f"{origin}/applications?profile_id=other&include_daily_submission_count=true"
                    context.route(other_url, hold_response)
                    with page.expect_request(lambda request: request.url == other_url):
                        page.get_by_label("Active profile", exact=True).select_option("other")
                    deadline = time.monotonic() + 5
                    while not held and time.monotonic() < deadline:
                        page.wait_for_timeout(10)
                    self.assertEqual(len(held), 1)
                    expect(queue).to_have_text("Unavailable")
                    expect(pending).to_have_text("Unavailable")
                    expect(daily).to_have_text("Unavailable")

                    with page.expect_response(lambda response: response.url == other_url
                                               and response.status == 503):
                        held[0][0].fulfill(status=503, content_type="application/json",
                                           body='{"detail":"Synthetic refresh failure"}')
                    page.evaluate("() => new Promise(resolve => requestAnimationFrame("
                                  "() => requestAnimationFrame(resolve)))")
                    expect(queue).to_have_text("Unavailable")
                    expect(pending).to_have_text("Unavailable")
                    context.unroute(other_url, hold_response)
                    with page.expect_response(lambda response: response.url == other_url):
                        page.get_by_role("button", name="Refresh automation status", exact=True).click()
                    expect(queue).to_have_text("3 (3 queued, 0 running)")
                    expect(pending).to_have_text("2")
                    expect(daily).to_have_text("0")

                    held.clear()
                    fixture_url = f"{origin}/applications?profile_id=fixture&include_daily_submission_count=true"
                    context.route(fixture_url, hold_response)
                    with page.expect_request(lambda request: request.url == fixture_url):
                        page.get_by_label("Active profile", exact=True).select_option("fixture")
                    deadline = time.monotonic() + 5
                    while not held and time.monotonic() < deadline:
                        page.wait_for_timeout(10)
                    self.assertEqual(len(held), 1)
                    expect(queue).to_have_text("Unavailable")
                    expect(pending).to_have_text("Unavailable")
                    with page.expect_response(lambda response: response.url == other_url):
                        page.get_by_label("Active profile", exact=True).select_option("other")
                    expect(queue).to_have_text("3 (3 queued, 0 running)")
                    expect(pending).to_have_text("2")
                    expect(daily).to_have_text("0")
                    # Return to the original profile with a newer durable snapshot.
                    # Its first, still-pending response must not replace the newer read.
                    context.unroute(fixture_url, hold_response)
                    with store.engine.begin() as connection:
                        connection.execute(m.operations.update().where(
                            m.operations.c.entity_id == "fixture").values(state="CANCELLED"))
                    with page.expect_response(lambda response: response.url == fixture_url):
                        page.get_by_label("Active profile", exact=True).select_option("fixture")
                    expect(queue).to_have_text("0 (0 queued, 0 running)")
                    expect(pending).to_have_text("1")
                    with page.expect_response(lambda response: response.url == fixture_url):
                        held[0][0].fulfill(response=held[0][1])
                    page.evaluate("() => new Promise(resolve => requestAnimationFrame("
                                  "() => requestAnimationFrame(resolve)))")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                    expect(queue).to_have_text("0 (0 queued, 0 running)")
                    expect(pending).to_have_text("1")
                    expect(daily).to_have_text("1")

                    # A real in-window unresolved attempt makes the exact actual
                    # submission count unavailable without affecting queue depth.
                    with store.engine.begin() as connection:
                        connection.execute(m.applications.update().where(
                            m.applications.c.id == "other-0").values(
                                target="REAL", state="SUBMISSION_UNCONFIRMED",
                                submitted_at=now(), confirmation=None))
                    with page.expect_response(lambda response: response.url == other_url):
                        page.get_by_label("Active profile", exact=True).select_option("other")
                    expect(queue).to_have_text("3 (3 queued, 0 running)")
                    expect(pending).to_have_text("2")
                    expect(daily).to_have_text("Unavailable")
                    # A terminal CONFIRMED label without a retained receipt is
                    # also inconclusive; it must not turn into a false count.
                    with store.engine.begin() as connection:
                        connection.execute(m.applications.update().where(
                            m.applications.c.id == "other-0").values(
                                state="CONFIRMED", confirmation=None))
                    with page.expect_response(lambda response: response.url == other_url):
                        page.get_by_role("button", name="Refresh automation status", exact=True).click()
                    expect(daily).to_have_text("Unavailable")
                    with store.engine.begin() as connection:
                        connection.execute(m.applications.update().where(
                            m.applications.c.id == "other-0").values(
                                confirmation={"receipt": "synthetic-receipt"},
                                submitted_at="not-an-ISO-timestamp"))
                    with page.expect_response(lambda response: response.url == other_url):
                        page.get_by_role("button", name="Refresh automation status", exact=True).click()
                    expect(daily).to_have_text("Unavailable")
                    with store.engine.begin() as connection:
                        connection.execute(m.applications.update().where(
                            m.applications.c.id == "other-0").values(
                                confirmation={"receipt": "\t\r\n"},
                                submitted_at=now()))
                    with page.expect_response(lambda response: response.url == other_url):
                        page.get_by_role("button", name="Refresh automation status", exact=True).click()
                    expect(daily).to_have_text("Unavailable")
                    self.assertEqual(external, [])
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "Owned Automation API must stop")
