"""Connected loopback browser test for bounded public-source contact proposals (MJ-REF-046 / #457)."""
from contextlib import ExitStack
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.contact_proposals import create_contact_proposals_router
from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.public_contact_source_client import FixturePublicSourceFactory
from packages.persistence import models as m
from packages.persistence.store import Store, now
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
PUBLIC_TEAM_URL = "https://careers.example.test/team"
BLOCKED_SOCIAL_URL = "https://www.linkedin.com/in/synthetic-person"
DISABLED_PEOPLE_URL = "https://careers.example.test/people"


def _public_proposals_assets_ready() -> bool:
    """Require the mounted API/UI and a built web bundle with public-source controls."""
    main = (ROOT / "apps/web/src/main.tsx").read_text(encoding="utf-8")
    api = (ROOT / "apps/api/main.py").read_text(encoding="utf-8")
    index = ROOT / "apps/web/dist/index.html"
    bundles = list((ROOT / "apps/web/dist/assets").glob("*.js"))
    return (
        index.is_file()
        and bool(bundles)
        and "ContactProposals" in main
        and "create_contact_proposals_router" in api
        and any("Propose from public sources" in bundle.read_text(
            encoding="utf-8", errors="ignore") for bundle in bundles)
    )


def _parsed_origin(value: str):
    parsed = urlsplit(value)
    if parsed.username is not None or parsed.password is not None or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return None
    return (scheme, parsed.hostname.lower(),
            port if port is not None else (443 if scheme == "https" else 80))


def _replace_contact_proposals_router(app, store, factory):
    """Swap only the contact-proposals router so public reads stay strictly fixture-backed."""
    contact_paths = {
        "/profiles/{profile_id}/contact-proposals",
        "/profiles/{profile_id}/contact-proposals/public-sources",
        "/profiles/{profile_id}/contact-proposals/{proposal_id}",
        "/profiles/{profile_id}/contact-proposals/{proposal_id}/review",
        "/profiles/{profile_id}/contact-proposals/{proposal_id}/dismiss",
    }
    app.router.routes[:] = [
        route for route in app.router.routes
        if getattr(route, "path", None) not in contact_paths
    ]
    fixture_router = create_contact_proposals_router(store, public_client_factory=factory)
    app.router.routes[:0] = list(fixture_router.routes)


@unittest.skipUnless(
    _public_proposals_assets_ready(),
    "Build apps/web from the mounted ContactProposals source before browser acceptance",
)
class PublicContactProposalsBrowserTests(unittest.TestCase):
    def test_explicit_public_source_proposal_review_to_crm_without_live_fetch(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-public-contact-proposals-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'public-proposals.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({
                **PROFILE,
                "id": "contacts-other",
                "name": "Other Synthetic Profile",
                "email": "other@example.test",
            })
            with store.engine.begin() as connection:
                connection.execute(m.companies.insert().values(
                    id="company-synthetic",
                    name="Synthetic Hiring Company",
                    domain="careers.example.test",
                ))
                connection.execute(m.jobs.insert().values(
                    id="job-synthetic",
                    company_id="company-synthetic",
                    requisition="REQ-SYNTHETIC",
                    title="Reliability Engineer",
                    description="Synthetic reliability role.",
                    skills=[],
                    location="Remote",
                    remote_type="REMOTE",
                    attributes={},
                ))
                connection.execute(m.matches.insert().values(
                    id="fixture-job-match",
                    profile_id="fixture",
                    job_id="job-synthetic",
                    profile_version="fixture-v1",
                    score=90.0,
                    missing=[],
                    components={},
                ))

            factory = FixturePublicSourceFactory({PUBLIC_TEAM_URL: "team_page_complete.html"})
            app = create_app(
                store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                operation_mode="FIXTURE",
            )
            _replace_contact_proposals_router(app, store, factory)

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", access_log=False, timeout_graceful_shutdown=3,
            ))
            thread = threading.Thread(
                target=run_owned_browser_server, args=(server,),
                kwargs={"sockets": [sock]}, daemon=True,
            )
            external_requests = []
            blocked_external_actions = []

            def guarded_local_only(route):
                request = route.request
                parsed = urlsplit(request.url)
                path = parsed.path.lower()
                if _parsed_origin(request.url) is None or _parsed_origin(request.url) != _parsed_origin(origin):
                    external_requests.append((request.method, request.url))
                    route.abort()
                    return
                if any(token in path for token in ("outreach", "/send", "/submit", "/apply")):
                    blocked_external_actions.append((request.method, path))
                    route.abort()
                    return
                if "/contact-proposals" in path or request.method in {"GET", "HEAD", "OPTIONS"}:
                    route.continue_()
                else:
                    blocked_external_actions.append((request.method, path))
                    route.abort()

            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated ContactProposals API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright, ExitStack() as owned_browser:
                    browser = playwright.chromium.launch(headless=True)
                    owned_browser.callback(browser.close)
                    context = browser.new_context()
                    owned_browser.callback(context.close)
                    context.route("**/*", guarded_local_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)

                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("id => localStorage.setItem('mjobs-profile', id)", "fixture")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")

                    page.get_by_text("Workspace tools", exact=True).click()
                    page.get_by_role("navigation", name="Workspace tools").get_by_role(
                        "button", name="Contacts", exact=False,
                    ).click()

                    proposals = page.get_by_role(
                        "region", name="Recruiter and hiring-manager proposals", exact=True,
                    )
                    expect(proposals).to_be_visible()
                    proposals.get_by_role("button", name="Propose from public sources", exact=True).click()

                    dialog = page.get_by_role("dialog", name="Propose from public sources", exact=True)
                    expect(dialog).to_be_visible()
                    dialog.get_by_label("Company ID", exact=True).fill("company-synthetic")
                    dialog.get_by_label("Company purpose", exact=True).fill("Synthetic hiring company")
                    dialog.get_by_label("Job ID", exact=True).fill("job-synthetic")
                    dialog.get_by_label("Job role", exact=True).fill("Reliability Engineer")

                    source_1 = dialog.get_by_role("group", name="Public source 1", exact=True)
                    source_1.get_by_label("Source ID", exact=True).fill("careers-team")
                    source_1.get_by_label("Source URL", exact=True).fill(PUBLIC_TEAM_URL)
                    submit = dialog.get_by_role("button", name="Propose from enabled sources", exact=True)
                    expect(source_1.get_by_label("Enable this source", exact=True)).not_to_be_checked()
                    expect(submit).to_be_disabled()
                    source_1.get_by_label("Enable this source", exact=True).check()

                    dialog.get_by_role("button", name="Add another source", exact=True).click()
                    source_2 = dialog.get_by_role("group", name="Public source 2", exact=True)
                    source_2.get_by_label("Source ID", exact=True).fill("social")
                    source_2.get_by_label("Source type", exact=True).select_option("EMPLOYER_PUBLIC_PAGE")
                    source_2.get_by_label("Source URL", exact=True).fill(BLOCKED_SOCIAL_URL)
                    source_2.get_by_label("Enable this source", exact=True).check()

                    dialog.get_by_role("button", name="Add another source", exact=True).click()
                    source_3 = dialog.get_by_role("group", name="Public source 3", exact=True)
                    source_3.get_by_label("Source ID", exact=True).fill("careers-people")
                    source_3.get_by_label("Source URL", exact=True).fill(DISABLED_PEOPLE_URL)
                    expect(source_3.get_by_label("Enable this source", exact=True)).not_to_be_checked()
                    expect(submit).to_be_enabled()

                    with page.expect_response(lambda response:
                        response.request.method == "POST"
                        and urlsplit(response.url).path == "/profiles/fixture/contact-proposals/public-sources"
                    ) as created:
                        submit.click()
                    self.assertEqual(created.value.status, 201, created.value.text())
                    payload = created.value.json()
                    self.assertEqual(payload["outbound_action"], "NONE")
                    self.assertEqual(len(payload["proposals"]), 1, payload)
                    proposal_id = payload["proposals"][0]["id"]
                    self.assertEqual(len(factory.client_creations), 1)
                    self.assertEqual(len(factory.get_calls), 1)
                    self.assertEqual(factory.closed, [PUBLIC_TEAM_URL])

                    expect(dialog).to_be_hidden()
                    results_disclosure = proposals.locator("details.proposal-source-results-disclosure")
                    self.assertFalse(results_disclosure.evaluate("details => details.open"))
                    expect(proposals).to_contain_text("Riley Example")
                    expect(proposals).to_contain_text(PUBLIC_TEAM_URL)
                    expect(proposals).to_contain_text("Public source: careers-team")
                    expect(proposals).to_contain_text("Uncertainty: LOW")
                    expect(proposals).to_contain_text("Awaiting review")
                    results_summary = results_disclosure.locator(":scope > summary")
                    expect(results_summary).to_contain_text("Public source results")
                    expect(results_summary).to_contain_text("3")
                    results_summary.focus()
                    page.keyboard.press("Enter")
                    self.assertTrue(results_disclosure.evaluate("details => details.open"))
                    focus = results_summary.evaluate(
                        "node => ({outlineStyle: getComputedStyle(node).outlineStyle, "
                        "outlineWidth: getComputedStyle(node).outlineWidth})")
                    self.assertEqual(focus, {"outlineStyle": "solid", "outlineWidth": "3px"})
                    source_results = proposals.get_by_role("region", name="Public source results", exact=True)
                    expect(source_results).to_be_visible()
                    expect(source_results).to_contain_text("careers-team")
                    expect(source_results).to_contain_text("Fetched")
                    expect(source_results).to_contain_text("SOURCE_HOST_BLOCKED")
                    expect(source_results).to_contain_text("SOURCE_NOT_ENABLED")

                    with page.expect_response(lambda response:
                        response.request.method == "POST"
                        and urlsplit(response.url).path
                        == f"/profiles/fixture/contact-proposals/{proposal_id}/review"
                    ) as reviewed:
                        proposals.get_by_role(
                            "button", name="Review and save CRM candidate", exact=True,
                        ).click()
                    self.assertEqual(reviewed.value.status, 200, reviewed.value.text())
                    reviewed_payload = reviewed.value.json()
                    crm_contact_id = reviewed_payload["crm_contact_id"]
                    self.assertTrue(crm_contact_id)
                    expect(proposals).to_contain_text("Reviewed")
                    expect(proposals).to_contain_text(crm_contact_id)
                    expect(proposals).to_contain_text("No outreach was performed.")

                    contacts_api = page.request.get(origin + "/profiles/fixture/professional-contacts")
                    self.assertEqual(contacts_api.status, 200)
                    saved_contacts = contacts_api.json()["contacts"]
                    self.assertEqual([c["id"] for c in saved_contacts], [crm_contact_id])

                    page.get_by_label("Active profile", exact=True).select_option("contacts-other")
                    expect(proposals).to_contain_text("No evidence proposals yet")
                    page.get_by_label("Active profile", exact=True).select_option("fixture")
                    expect(proposals).to_contain_text("Riley Example")
                    expect(proposals).to_contain_text(crm_contact_id)

                    self.assertEqual(external_requests, [])
                    self.assertEqual(blocked_external_actions, [])
            finally:
                server.should_exit = True
                try:
                    if thread.ident is not None:
                        thread.join(timeout=15)
                finally:
                    try:
                        sock.close()
                    finally:
                        store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated ContactProposals API did not stop")
