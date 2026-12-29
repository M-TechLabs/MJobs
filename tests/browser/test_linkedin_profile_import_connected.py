"""Mounted synthetic LinkedIn export review stays local and profile-scoped."""

from contextlib import ExitStack
from io import BytesIO
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fixtures.browser_ports import bound_browser_socket
from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from packages.persistence.store import Store


ROOT = Path(__file__).resolve().parents[2]
CONTACTS_REVISION = "20261214pc01"
LINKEDIN_IMPORT_REVISION = "20261214le01"
CLAIM_TEXT = "Synthetic systems testing"


def _synthetic_export() -> bytes:
    """Make deterministic, fictional ZIP bytes without reading a real export."""
    output = BytesIO()
    member = ZipInfo("Skills.csv", date_time=(1980, 1, 1, 0, 0, 0))
    member.compress_type = ZIP_STORED
    with ZipFile(output, "w", compression=ZIP_STORED) as archive:
        archive.writestr(member, f"Name\n{CLAIM_TEXT}\n".encode("utf-8"))
    return output.getvalue()


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class LinkedInProfileImportConnectedBrowserTests(unittest.TestCase):
    def test_documents_import_requires_review_and_approved_fact_is_durable_and_scoped(self):
        unexpected_requests = []
        with ExitStack() as cleanup:
            directory = cleanup.enter_context(
                tempfile.TemporaryDirectory(prefix="mjobs-linkedin-import-browser-"))
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'import.sqlite').as_posix()}"
            output = root / "private-output"

            migration_config = Config(str(ROOT / "alembic.ini"))
            migration_config.set_main_option("script_location", str(ROOT / "migrations"))
            migration_config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
            graph = ScriptDirectory.from_config(migration_config)
            contacts = graph.get_revision(CONTACTS_REVISION)
            importer = graph.get_revision(LINKEDIN_IMPORT_REVISION)
            self.assertEqual(importer.down_revision, contacts.revision)
            with patch.dict(os.environ, {"MJOBS_DATABASE_URL": database_url}):
                command.upgrade(migration_config, CONTACTS_REVISION)
                command.upgrade(migration_config, LINKEDIN_IMPORT_REVISION)
                command.upgrade(migration_config, "heads")

            store = Store(database_url)
            cleanup.callback(store.engine.dispose)
            app = create_app(store, "http://127.0.0.1:1", output,
                             operation_mode="PERSONAL")
            store.save_profile({
                "id": "linkedin-owner", "name": "Synthetic Owner",
                "email": "owner@example.test", "facts": [], "answers": [],
            })
            store.save_profile({
                "id": "linkedin-other", "name": "Synthetic Other",
                "email": "other@example.test", "facts": [], "answers": [],
            })

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)

            def stop_server():
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=5)
                sock.close()
                if thread.is_alive():
                    thread.join(timeout=2)
                if thread.is_alive():
                    self.fail("Isolated LinkedIn import API server did not stop")

            cleanup.callback(stop_server)

            def local_documents_import_only(route):
                request = route.request
                parsed = urlsplit(request.url)
                same_origin = parsed.scheme == "http" and parsed.netloc == urlsplit(origin).netloc
                parts = parsed.path.strip("/").split("/")
                upload = (parts == ["profiles", "linkedin-owner", "linkedin-exports"]
                          and request.method == "POST")
                review = (len(parts) == 7 and parts[:3] == [
                    "profiles", "linkedin-owner", "linkedin-exports"]
                    and parts[4] == "claims" and parts[6] == "review"
                    and request.method == "POST")
                if not same_origin or not (request.method == "GET" or upload or review):
                    unexpected_requests.append((request.method, parsed.netloc, parsed.path))
                    route.abort()
                    return
                route.continue_()

            env = {
                "MJOBS_DATABASE_URL": database_url,
                "MJOBS_OPERATION_MODE": "PERSONAL",
                "MJOBS_OUTPUT_DIR": str(output),
            }
            with patch.dict(os.environ, env):
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated LinkedIn import API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright, ExitStack() as browser_cleanup:
                    browser = playwright.chromium.launch(headless=True)
                    browser_cleanup.callback(browser.close)
                    context = browser.new_context(viewport={"width": 1365, "height": 1000})
                    browser_cleanup.callback(context.close)
                    context.route("**/*", local_documents_import_only)
                    page = context.new_page()
                    page.goto(origin, wait_until="domcontentloaded")

                    def open_documents(profile_id):
                        page.locator("#active-profile").select_option(profile_id)
                        page.get_by_role("button", name="Documents", exact=True).click()
                        expect(page.get_by_role(
                            "heading", name="LinkedIn profile export", exact=True)).to_be_visible()

                    open_documents("linkedin-owner")
                    import_panel = page.get_by_role(
                        "region", name="LinkedIn profile export review", exact=True)
                    page.get_by_label("Profile export ZIP (up to 10 MiB)").set_input_files({
                        "name": "synthetic-profile.zip",
                        "mimeType": "application/zip",
                        "buffer": _synthetic_export(),
                    })
                    page.get_by_role("button", name="Import export", exact=True).click()
                    expect(import_panel.locator(".documents-notice")).to_have_text(
                        "Export saved locally. Every extracted claim is pending until you review it.")
                    page.get_by_role("button", name="Review claims", exact=True).click()
                    review_region = page.get_by_role("region", name="Imported claim review", exact=True)
                    pending_claim = review_region.locator('[data-claim-state="PENDING"]')
                    expect(pending_claim).to_be_visible()
                    expect(pending_claim).to_contain_text(CLAIM_TEXT)
                    expect(pending_claim).to_contain_text("Unverified claim")

                    # Read only a bounded synthetic projection: the pending text must not yet
                    # appear among approved profile facts.
                    pending_profile = page.evaluate("""async ([profileId, claimText]) => {
                      const response=await fetch('/profiles/'+encodeURIComponent(profileId));
                      const value=await response.json();
                      const facts=Array.isArray(value.facts)?value.facts:[];
                      return {status:response.status, factCount:facts.length,
                        containsPendingClaim:facts.some(fact=>fact.text===claimText)};
                    }""", ["linkedin-owner", CLAIM_TEXT])
                    self.assertEqual(pending_profile, {
                        "status": 200, "factCount": 0, "containsPendingClaim": False,
                    })

                    pending_claim.get_by_role(
                        "button", name="Approve claim", exact=True).click()
                    expect(review_region.locator('[data-claim-state="APPROVED"]')).to_contain_text(
                        "Approved and linked to a career fact.")
                    approved_profile = page.evaluate("""async ([profileId, claimText]) => {
                      const response=await fetch('/profiles/'+encodeURIComponent(profileId));
                      const value=await response.json();
                      const facts=Array.isArray(value.facts)?value.facts:[];
                      const fact=facts.find(item=>item.text===claimText);
                      return {status:response.status, factCount:facts.length,
                        approved:!!fact&&fact.verified===true&&fact.user_approved===true,
                        kind:fact?.kind||null};
                    }""", ["linkedin-owner", CLAIM_TEXT])
                    self.assertEqual(approved_profile, {
                        "status": 200, "factCount": 1, "approved": True, "kind": "skill",
                    })

                    # Reload and re-open the saved export through Documents to prove durable
                    # claim state and prevent a different profile from seeing it.
                    page.reload(wait_until="domcontentloaded")
                    open_documents("linkedin-owner")
                    page.get_by_role("button", name="Review claims", exact=True).click()
                    durable_region = page.get_by_role(
                        "region", name="Imported claim review", exact=True)
                    expect(durable_region.locator('[data-claim-state="APPROVED"]')).to_be_visible()
                    expect(durable_region).not_to_contain_text(CLAIM_TEXT)
                    expect(durable_region).to_contain_text("Approved and linked to a career fact.")

                    open_documents("linkedin-other")
                    other_imports = page.get_by_role(
                        "region", name="LinkedIn profile export review", exact=True)
                    expect(other_imports).to_contain_text("No saved profile exports.")
                    expect(page.get_by_role("region", name="Imported claim review")).to_have_count(0)
                    expect(other_imports).not_to_contain_text(CLAIM_TEXT)

                    open_documents("linkedin-owner")
                    page.get_by_role("button", name="Review claims", exact=True).click()
                    final_region = page.get_by_role(
                        "region", name="Imported claim review", exact=True)
                    expect(final_region.locator('[data-claim-state="APPROVED"]')).to_be_visible()
                    expect(final_region).not_to_contain_text(CLAIM_TEXT)
                    expect(final_region).to_contain_text("Approved and linked to a career fact.")
                    durable_fact = page.evaluate("""async ([profileId, claimText]) => {
                      const response=await fetch('/profiles/'+encodeURIComponent(profileId));
                      if (!response.ok) return false;
                      const {facts}=await response.json();
                      return Array.isArray(facts) && facts.length===1 && facts.some(fact=>
                        fact.text===claimText && fact.verified===true && fact.user_approved===true);
                    }""", ["linkedin-owner", CLAIM_TEXT])
                    self.assertTrue(durable_fact)
                    self.assertEqual(unexpected_requests, [])


if __name__ == "__main__":
    unittest.main()
