"""Targeted Contacts presentation checks for UI/UX item 67.

Uses an isolated temporary SQLite fixture, built apps/web/dist, loopback-only
headless Chromium and synthetic fictional contact and proposal data. No
persistent server, external request, outbound action, or real profile data is
used.
"""
from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.contact_proposals import create_contact_proposals
from services.tracking.professional_contacts import (
    add_professional_contact_interaction,
    add_professional_contact_link,
    create_professional_contact,
)
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


def _contacts_layout_assets_ready() -> bool:
    """Require the mounted Contacts presentation source and a fresh bundle."""
    main = (ROOT / "apps/web/src/main.tsx").read_text(encoding="utf-8")
    index = ROOT / "apps/web/dist/index.html"
    bundles = list((ROOT / "apps/web/dist/assets").glob("*.js"))
    return (
        index.is_file()
        and bool(bundles)
        and "ProfessionalContacts" in main
        and "ContactProposals" in main
        and any("Linked companies, jobs, and applications" in bundle.read_text(
            encoding="utf-8", errors="ignore") for bundle in bundles)
        and any("contact-disclosure" in bundle.read_text(
            encoding="utf-8", errors="ignore") for bundle in bundles)
    )


@unittest.skipUnless(
    _contacts_layout_assets_ready(),
    "Build apps/web from the mounted Contacts presentation source before browser checks",
)
class ContactsLayout67BrowserTests(unittest.TestCase):
    def _seed(self, root: Path):
        store = Store(f"sqlite:///{(root / 'contacts-layout-67.db').as_posix()}")
        try:
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profile = dict(PROFILE)
            profile["name"] = "Alex Fixture"
            profile["email"] = "alex@example.test"
            store.save_profile(profile)
            with store.engine.begin() as connection:
                connection.execute(m.companies.insert().values(
                    id="company-northstar", name="Northstar Metrics", domain="northstar.example.test",
                ))
                for job_id, requisition, title in (
                    ("job-platform", "REQ-SYNTHETIC-101", "Staff Platform Engineer"),
                    ("job-reliability", "REQ-SYNTHETIC-102", "Reliability Engineer"),
                ):
                    connection.execute(m.jobs.insert().values(
                        id=job_id, company_id="company-northstar", requisition=requisition,
                        title=title, description="Synthetic fixture role.", skills=[],
                        location="Remote", remote_type="REMOTE", attributes={},
                    ))
                connection.execute(m.matches.insert().values(
                    id="fixture-job-match", profile_id="fixture", job_id="job-platform",
                    profile_version="fixture-v1", score=90.0, missing=[], components={},
                ))
            riley = create_professional_contact(store, "fixture", {
                "name": "Riley Sample", "role": "Data team lead",
                "organization": "Northstar Metrics", "email": "riley.sample@example.invalid",
                "source_type": "CITED_SOURCE",
                "source_url": "https://careers.example.invalid/people/riley-sample",
                "follow_up_at": "2026-12-22T15:00:00Z", "follow_up_state": "PLANNED",
            }, "layout-contact-1")
            create_professional_contact(store, "fixture", {
                "name": "Casey Demo", "role": "Engineering peer",
                "organization": "Cedar Labs", "email": "casey.demo@example.invalid",
                "source_type": "USER_ENTERED", "source_url": "",
                "follow_up_at": "2026-12-23T16:30:00Z", "follow_up_state": "PLANNED",
            }, "layout-contact-2")
            add_professional_contact_link(store, "fixture", riley["id"], {
                "type": "company", "entity_id": "company-northstar", "label": "Northstar Metrics",
            }, "layout-link-1")
            add_professional_contact_link(store, "fixture", riley["id"], {
                "type": "job", "entity_id": "job-platform", "label": "Staff Platform Engineer",
            }, "layout-link-2")
            add_professional_contact_interaction(store, "fixture", riley["id"], {
                "kind": "MEETING", "occurred_at": "2026-12-18T14:30:00Z",
                "text": "Introductory chat about synthetic platform architecture goals.",
            }, "layout-interaction-1")
            add_professional_contact_interaction(store, "fixture", riley["id"], {
                "kind": "NOTE", "occurred_at": "2026-12-19T09:15:00Z",
                "text": "Shared synthetic role context locally. No outreach was sent.",
            }, "layout-interaction-2")
            create_contact_proposals(store, "fixture", {
                "company_id": "company-northstar", "company_purpose": "Hiring team review",
                "job_id": "job-platform", "job_role": "Staff Platform Engineer",
                "evidence": [{
                    "profile_id": "fixture", "company_id": "company-northstar",
                    "company_purpose": "Hiring team review", "job_id": "job-platform",
                    "job_role": "Staff Platform Engineer",
                    "source_reference": "https://careers.example.invalid/jobs/req-101",
                    "observed_at": "2026-12-19T18:00:00Z", "attributed_name": "Jordan Example",
                    "role_excerpt": "Hiring manager listed on the fictional job description.",
                }],
                "request_id": "layout-proposal-1",
            })
            create_contact_proposals(store, "fixture", {
                "company_id": "company-northstar", "company_purpose": "Hiring team review",
                "job_id": "job-reliability", "job_role": "Reliability Engineer",
                "evidence": [{
                    "profile_id": "fixture", "company_id": "company-northstar",
                    "company_purpose": "Hiring team review", "job_id": "job-reliability",
                    "job_role": "Reliability Engineer", "source_reference": None,
                    "observed_at": None, "attributed_name": "Taylor Example",
                    "role_excerpt": "Role evidence recorded without a source URL or observation time.",
                }],
                "request_id": "layout-proposal-2",
            })
            return store
        except Exception:
            store.engine.dispose()
            raise

    def _start(self, store, root: Path):
        app = create_app(
            store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE",
        )
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(
            app, log_level="error", access_log=False, timeout_graceful_shutdown=3,
        ))
        thread = threading.Thread(
            target=run_owned_browser_server, args=(server,),
            kwargs={"sockets": [sock]}, daemon=True,
        )
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                server.should_exit = True
                self.fail("Isolated Contacts layout API did not start")
            time.sleep(0.02)
        return server, thread, sock, origin

    def _open_contacts(self, page, origin: str, width: int):
        page.goto(origin, wait_until="domcontentloaded")
        page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
        page.reload(wait_until="domcontentloaded")
        expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
        setup_later = page.get_by_role("button", name="Set up later", exact=True)
        if setup_later.count() and setup_later.first.is_visible():
            setup_later.first.click()
        if width <= 780:
            page.locator(".mobile-bottom-nav button").last.click()
            page.locator('.more-sheet-item[data-navigation-destination="Contacts"]').click()
        else:
            workspace_tools = page.get_by_text("Workspace tools", exact=True)
            if workspace_tools.count() and workspace_tools.first.is_visible():
                workspace_tools.first.click()
            page.get_by_role("navigation", name="Workspace tools").get_by_role(
                "button", name="Contacts", exact=False,
            ).click()
        contacts = page.get_by_role("region", name="Professional contacts", exact=True)
        proposals = page.get_by_role("region", name="Recruiter and hiring-manager proposals", exact=True)
        expect(contacts).to_be_visible()
        expect(contacts.get_by_role("article", name="Contact Riley Sample", exact=True)).to_be_visible()
        expect(proposals).to_be_visible()
        expect(proposals).to_contain_text("Jordan Example")
        return contacts, proposals

    def test_contacts_disclosures_evidence_keyboard_mobile_and_reduced_motion(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-contacts-layout-67-") as directory:
            root = Path(directory)
            store = self._seed(root)
            server, thread, sock, origin = self._start(store, root)
            external_requests: list[str] = []
            blocked_actions: list[str] = []
            page_errors: list[str] = []
            try:
                def guard(route):
                    request = route.request
                    parsed = urlsplit(request.url)
                    if parsed.hostname not in {"127.0.0.1", "localhost"}:
                        external_requests.append(request.url)
                        route.abort()
                        return
                    if request.method not in {"GET", "HEAD", "OPTIONS"}:
                        blocked_actions.append(f"{request.method} {parsed.path}")
                        route.abort()
                        return
                    route.continue_()

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for width, height in ((1440, 900), (390, 844)):
                            context = browser.new_context(
                                viewport={"width": width, "height": height},
                                device_scale_factor=1, color_scheme="light",
                            )
                            context.route("**/*", guard)
                            try:
                                page = context.new_page()
                                page.set_default_timeout(10000)
                                page.on("pageerror", lambda error: page_errors.append(str(error)))
                                contacts, proposals = self._open_contacts(page, origin, width)

                                self.assertFalse(page.evaluate(
                                    "document.documentElement.scrollWidth > window.innerWidth"),
                                    f"horizontal overflow at {width}px")
                                self.assertLessEqual(page.evaluate(
                                    "document.documentElement.scrollWidth"), width)

                                for name in ("Add contact", "Export contacts and history"):
                                    expect(contacts.get_by_role(
                                        "button", name=name, exact=True).first).to_be_visible()
                                for name in ("Add evidence proposal", "Propose from public sources"):
                                    expect(proposals.get_by_role(
                                        "button", name=name, exact=True).first).to_be_visible()

                                expect(contacts.get_by_role("article", name="Contact Riley Sample", exact=True)).to_contain_text(
                                    "Riley Sample")
                                expect(contacts).to_contain_text("Data team lead at Northstar Metrics")
                                expect(contacts).to_contain_text(
                                    "https://careers.example.invalid/people/riley-sample")
                                expect(contacts).to_contain_text("Follow-up scheduled")
                                expect(contacts).to_contain_text(
                                    "Contacts and their linked notes/history are stored locally")

                                expect(proposals).to_contain_text("Hiring manager listed on the fictional job description.")
                                expect(proposals).to_contain_text("User-provided evidence")
                                expect(proposals).to_contain_text(
                                    "https://careers.example.invalid/jobs/req-101")
                                expect(proposals).to_contain_text("Awaiting review")
                                expect(proposals).to_contain_text("Review and save CRM candidate")
                                expect(proposals).to_contain_text("Dismiss proposal")
                                expect(proposals).to_contain_text("Missing source URL")
                                expect(proposals).to_contain_text("Missing observation time")
                                expect(proposals).to_contain_text("Review required")
                                expect(proposals).to_contain_text("saving never sends outreach")

                                links = contacts.locator("details.contact-links-disclosure")
                                history = contacts.locator("details.contact-history-disclosure")
                                for details, label, hidden_label in (
                                    (links, "Linked companies, jobs, and applications", "Linked record ID"),
                                    (history, "Interaction history", "Note or interaction summary"),
                                ):
                                    summary = details.locator(":scope > summary")
                                    expect(summary).to_be_visible()
                                    expect(summary).to_contain_text(label)
                                    expect(summary).to_contain_text("2")
                                    self.assertFalse(details.evaluate("node => node.open"))
                                    expect(details.get_by_label(hidden_label, exact=True)).to_be_hidden()
                                    summary_height = summary.evaluate(
                                        "node => node.getBoundingClientRect().height")
                                    self.assertGreaterEqual(
                                        summary_height, 44 if width <= 780 else 40,
                                        f"touch target at {width}px for {label}")
                                    summary.focus()
                                    self.assertTrue(summary.evaluate(
                                        "node => node === document.activeElement"))
                                    page.keyboard.press("Enter")
                                    self.assertTrue(details.evaluate("node => node.open"))
                                    expect(details.get_by_label(hidden_label, exact=True)).to_be_visible()
                                    focus = summary.evaluate(
                                        """node => {
                                          const style = getComputedStyle(node);
                                          return {outlineStyle: style.outlineStyle,
                                                  outlineWidth: style.outlineWidth};
                                        }""")
                                    self.assertEqual(focus["outlineStyle"], "solid")
                                    self.assertEqual(focus["outlineWidth"], "3px")
                                    page.keyboard.press("Enter")
                                    self.assertFalse(details.evaluate("node => node.open"))
                                    expect(details.get_by_label(hidden_label, exact=True)).to_be_hidden()
                            finally:
                                context.close()

                        reduced = browser.new_context(
                            viewport={"width": 1440, "height": 900},
                            reduced_motion="reduce", color_scheme="light",
                        )
                        reduced.route("**/*", guard)
                        try:
                            page = reduced.new_page()
                            page.set_default_timeout(10000)
                            page.on("pageerror", lambda error: page_errors.append(str(error)))
                            contacts, _ = self._open_contacts(page, origin, 1440)
                            motion = page.evaluate("""() => {
                              const summary = document.querySelector('.contact-disclosure-summary');
                              const chevron = document.querySelector('.contact-disclosure-chevron');
                              return {
                                summaryTransition: getComputedStyle(summary).transitionDuration,
                                chevronTransition: getComputedStyle(chevron).transitionDuration,
                                rootScrollBehavior: getComputedStyle(document.documentElement).scrollBehavior,
                              };
                            }""")
                            self.assertEqual(motion["rootScrollBehavior"], "auto")
                            for value in (motion["summaryTransition"], motion["chevronTransition"]):
                                seconds = [float(part.strip().removesuffix("s"))
                                           for part in value.split(",") if part.strip()]
                                self.assertTrue(seconds and max(seconds) <= 0.001,
                                                f"unexpected reduced motion transition {value}")
                            links = contacts.locator("details.contact-links-disclosure")
                            links.locator(":scope > summary").focus()
                            page.keyboard.press("Enter")
                            self.assertTrue(links.evaluate("node => node.open"))
                        finally:
                            reduced.close()
                    finally:
                        browser.close()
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
            self.assertFalse(thread.is_alive(), "Isolated Contacts layout API did not stop")
            self.assertEqual(external_requests, [])
            self.assertEqual(blocked_actions, [])
            self.assertEqual(page_errors, [])


if __name__ == "__main__":
    unittest.main()
