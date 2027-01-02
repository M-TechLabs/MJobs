"""Connected loopback browser proof for profile-scoped professional contacts."""
from contextlib import ExitStack
from pathlib import Path
import json
import re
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
from packages.persistence.store import Store, now
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


def _contacts_browser_assets_ready() -> bool:
    """Require the mounted source and a bundle built from the Contacts UI."""
    main = (ROOT / "apps/web/src/main.tsx").read_text(encoding="utf-8")
    api = (ROOT / "apps/api/main.py").read_text(encoding="utf-8")
    index = ROOT / "apps/web/dist/index.html"
    bundles = list((ROOT / "apps/web/dist/assets").glob("*.js"))
    return (
        index.is_file()
        and bool(bundles)
        and "ProfessionalContacts" in main
        and "create_professional_contacts_router" in api
        and any("Professional contacts" in bundle.read_text(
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


@unittest.skipUnless(
    _contacts_browser_assets_ready(),
    "Build apps/web from the mounted Contacts source before browser acceptance",
)
class ProfessionalContactsConnectedBrowserTests(unittest.TestCase):
    def test_contact_crud_link_history_export_delete_is_profile_scoped(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-professional-contacts-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'contacts.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({
                **PROFILE,
                "id": "contacts-other",
                "name": "Other Synthetic Profile",
                "email": "other@example.test",
            })
            versions = {
                profile_id: store.profile(profile_id)["version"]
                for profile_id in ("fixture", "contacts-other")
            }
            with store.engine.begin() as connection:
                for profile_id, suffix in (("fixture", "primary"), ("contacts-other", "other")):
                    company_id = f"contacts-company-{suffix}"
                    job_id = f"contacts-job-{suffix}"
                    route_id = f"contacts-route-{suffix}"
                    connection.execute(m.companies.insert().values(
                        id=company_id, name=f"Synthetic {suffix} employer", domain="example.test"))
                    connection.execute(m.jobs.insert().values(
                        id=job_id, company_id=company_id, requisition=job_id,
                        title=f"Synthetic {suffix} role", description="Fixture only.", skills=[],
                        location="Remote", remote_type="REMOTE", attributes={}))
                    connection.execute(m.routes.insert().values(
                        id=route_id, job_id=job_id, company_id=company_id, provider="greenhouse",
                        tenant=f"contacts-{suffix}", requisition=job_id,
                        url=f"https://example.test/apply/{suffix}"))
                    connection.execute(m.applications.insert().values(
                        id=f"contacts-application-{suffix}", job_id=job_id, route_id=route_id,
                        profile_id=profile_id, profile_version=versions[profile_id],
                        state="PREPARED", target="MOCK", fact_ids=[], trace=[],
                        document_version=1, created_at=now()))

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
            external_requests = []
            blocked_external_actions = []

            def guarded_local_contacts(route):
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
                if "/professional-contacts" in path:
                    route.continue_()
                elif request.method in {"GET", "HEAD", "OPTIONS"}:
                    route.continue_()
                else:
                    blocked_external_actions.append((request.method, path))
                    route.abort()

            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated Contacts API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright, ExitStack() as owned_browser:
                    browser = playwright.chromium.launch(headless=True)
                    owned_browser.callback(browser.close)
                    context = browser.new_context(accept_downloads=True)
                    owned_browser.callback(context.close)
                    context.route("**/*", guarded_local_contacts)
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
                    contacts = page.get_by_role("region", name="Professional contacts", exact=True)
                    expect(contacts).to_be_visible()

                    contacts.locator(".contacts-header-actions").get_by_role(
                        "button", name="Add contact", exact=True,
                    ).click()
                    contacts.get_by_label("Name", exact=True).fill("Taylor Fixture")
                    contacts.get_by_label("Role", exact=True).fill("Synthetic recruiter")
                    contacts.get_by_label("Organization", exact=True).fill("Example Works")
                    with page.expect_response(lambda response:
                        response.request.method == "POST"
                        and urlsplit(response.url).path == "/profiles/fixture/professional-contacts"
                    ) as created:
                        contacts.get_by_role("button", name="Save contact", exact=True).click()
                    self.assertEqual(created.value.status, 201, created.value.text())
                    contact = created.value.json()
                    contact_id = contact["id"]
                    self.assertEqual(contact["profile_id"], "fixture")
                    card = contacts.get_by_role("article", name="Contact Taylor Fixture", exact=True)
                    expect(card).to_contain_text("Synthetic recruiter")

                    card.get_by_role("button", name="Edit contact", exact=True).click()
                    contacts.get_by_label("Name", exact=True).fill("Taylor Updated")
                    with page.expect_response(lambda response:
                        response.request.method == "PUT"
                        and urlsplit(response.url).path == f"/profiles/fixture/professional-contacts/{contact_id}"
                    ) as updated:
                        contacts.get_by_role("button", name="Save contact changes", exact=True).click()
                    self.assertEqual(updated.value.status, 200, updated.value.text())
                    card = contacts.get_by_role("article", name="Contact Taylor Updated", exact=True)
                    expect(card).to_contain_text("Revision 2")

                    links_details = card.locator("details.contact-links-disclosure")
                    expect(card.get_by_label("Linked record ID", exact=True)).to_be_hidden()
                    links_details.locator(":scope > summary").click()
                    expect(card.get_by_label("Linked record ID", exact=True)).to_be_visible()

                    card.get_by_role("combobox", name=re.compile(r"^Link type\b")).select_option(
                        "application",
                    )
                    card.get_by_label("Linked record ID", exact=True).fill("contacts-application-other")
                    card.get_by_label("Link label", exact=True).fill("Wrong profile application")
                    link_path = f"/profiles/fixture/professional-contacts/{contact_id}/links"
                    with page.expect_response(lambda response:
                        response.request.method == "POST"
                        and urlsplit(response.url).path == link_path
                    ) as rejected_link:
                        card.get_by_role("button", name="Save link", exact=True).click()
                    self.assertEqual(rejected_link.value.status, 404, rejected_link.value.text())
                    expect(card.get_by_text("contacts-application-other", exact=True)).to_have_count(0)

                    for link_type, entity_id, label in (
                        ("company", "contacts-company-primary", "Primary company"),
                        ("job", "contacts-job-primary", "Primary job"),
                        ("application", "contacts-application-primary", "Fixture application"),
                    ):
                        card.get_by_role("combobox", name=re.compile(r"^Link type\b")).select_option(
                            link_type,
                        )
                        card.get_by_label("Linked record ID", exact=True).fill(entity_id)
                        card.get_by_label("Link label", exact=True).fill(label)
                        with page.expect_response(lambda response:
                            response.request.method == "POST"
                            and urlsplit(response.url).path == link_path
                        ) as linked:
                            card.get_by_role("button", name="Save link", exact=True).click()
                        self.assertEqual(linked.value.status, 200, linked.value.text())
                        card = contacts.get_by_role("article", name="Contact Taylor Updated", exact=True)
                        expect(card).to_contain_text(f"{link_type}: {label}")
                        expect(card).to_contain_text(entity_id)

                    history_details = card.locator("details.contact-history-disclosure")
                    expect(card.get_by_label("Note or interaction summary", exact=True)).to_be_hidden()
                    history_details.locator(":scope > summary").click()
                    expect(card.get_by_label("Note or interaction summary", exact=True)).to_be_visible()
                    history = card.get_by_role("list", name="Interaction history for Taylor Updated", exact=True)
                    for when, note in (
                        ("2026-12-10T09:30", "First synthetic follow-up"),
                        ("2026-12-11T10:45", "Second synthetic follow-up"),
                    ):
                        card.get_by_label("When", exact=True).fill(when)
                        card.get_by_label("Note or interaction summary", exact=True).fill(note)
                        with page.expect_response(lambda response:
                            response.request.method == "POST"
                            and urlsplit(response.url).path == (
                                f"/profiles/fixture/professional-contacts/{contact_id}/interactions")
                        ) as interaction:
                            card.get_by_role("button", name="Add to history", exact=True).click()
                        self.assertEqual(interaction.value.status, 200, interaction.value.text())
                    rows = history.locator("li")
                    expect(rows).to_have_count(2)
                    history_rows = rows.all_text_contents()
                    self.assertIn("First synthetic follow-up", history_rows[0])
                    self.assertIn("Second synthetic follow-up", history_rows[1])
                    timestamps = history.locator("time").evaluate_all(
                        "nodes => nodes.map(node => node.dateTime)")
                    self.assertEqual(timestamps, sorted(timestamps))

                    export_path = "/profiles/fixture/professional-contacts/export"
                    with page.expect_response(lambda response:
                        response.request.method == "GET"
                        and urlsplit(response.url).path == export_path
                    ) as export_response, page.expect_download() as exported:
                        contacts.get_by_role("button", name="Export contacts and history", exact=True).click()
                    self.assertEqual(export_response.value.status, 200, export_response.value.text())
                    response_payload = export_response.value.json()
                    self.assertEqual(response_payload["profile_id"], "fixture")
                    download = exported.value
                    self.assertEqual(download.suggested_filename, "professional-contacts.json")
                    exported_path = download.path()
                    self.assertIsNotNone(exported_path)
                    payload = json.loads(Path(exported_path).read_text(encoding="utf-8"))
                    self.assertEqual(payload, response_payload)
                    self.assertEqual(payload["profile_id"], "fixture")
                    self.assertEqual([row["id"] for row in payload["contacts"]], [contact_id])
                    exported_contact = payload["contacts"][0]
                    self.assertEqual(exported_contact["profile_id"], "fixture")
                    self.assertEqual(
                        {row["entity_id"] for row in exported_contact["links"]},
                        {
                            "contacts-company-primary",
                            "contacts-job-primary",
                            "contacts-application-primary",
                        },
                    )
                    self.assertEqual([row["text"] for row in exported_contact["interactions"]],
                                     ["First synthetic follow-up", "Second synthetic follow-up"])

                    page.get_by_label("Active profile", exact=True).select_option("contacts-other")
                    expect(page.get_by_role("region", name="Professional contacts", exact=True)).to_contain_text(
                        "No professional contacts are saved for this profile.")
                    page.get_by_label("Active profile", exact=True).select_option("fixture")
                    contacts = page.get_by_role("region", name="Professional contacts", exact=True)
                    card = contacts.get_by_role("article", name="Contact Taylor Updated", exact=True)
                    page.once("dialog", lambda dialog: dialog.accept())
                    with page.expect_response(lambda response:
                        response.request.method == "DELETE"
                        and urlsplit(response.url).path == f"/profiles/fixture/professional-contacts/{contact_id}"
                    ) as deleted:
                        card.get_by_role("button", name="Delete contact and history", exact=True).click()
                    self.assertEqual(deleted.value.status, 200, deleted.value.text())
                    expect(contacts.get_by_role("article", name="Contact Taylor Updated", exact=True)).to_have_count(0)
                    self.assertEqual(
                        page.request.get(origin + f"/profiles/fixture/professional-contacts/{contact_id}").status,
                        404,
                    )
                    self.assertEqual(
                        page.request.get(origin + "/profiles/contacts-other/professional-contacts").json()["contacts"],
                        [],
                    )
                    self.assertEqual(store.count(m.professional_contact_links.name), 0)
                    self.assertEqual(store.count(m.professional_contact_interactions.name), 0)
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
            self.assertFalse(thread.is_alive(), "Isolated Contacts API did not stop")
