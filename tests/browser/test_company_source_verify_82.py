"""Guarded browser proof for the profile-scoped company-source Verify action."""
import copy
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from urllib.parse import parse_qs, quote, urlsplit
import unittest
from unittest.mock import patch

import httpx
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.audit_history import record_company_source_enrolled
from services.company_discovery.domains import record_company_domain
from services.company_discovery.monitoring import configure_monitoring, source_version
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation

ROOT = Path(__file__).resolve().parents[2]
_SLOT = os.environ.get("MJOBS_COMPANY_SOURCE_VERIFY_82_BROWSER_SLOT") == "1"
_BUILT = (ROOT / "apps/web/dist/index.html").is_file()
PROFILE_ID = " fixture "
OTHER_PROFILE_ID = "verify-foreign"
SOURCE_HOST = "verify.example"
SOURCE_URLS = {
    "https://verify.example/robots.txt": "User-agent: *\nAllow: /",
    "https://verify.example/careers": (
        '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
    ),
    "https://verify.example/jobs.json": json.dumps({
        "version": "https://jsonfeed.org/version/1.1", "items": [{
            "id": "synthetic-verify-role", "title": "Synthetic Verification Engineer",
            "content_text": "Synthetic fixture content only.",
            "url": "https://verify.example/jobs/synthetic-verify-role",
        }],
    }),
}


@unittest.skipUnless(
    _SLOT and _BUILT,
    "Set MJOBS_COMPANY_SOURCE_VERIFY_82_BROWSER_SLOT=1 and build apps/web before this browser proof",
)
class CompanySourceVerify82BrowserTests(unittest.TestCase):
    def test_verify_is_explicit_profile_scoped_read_only_and_durable_after_reload(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-company-source-verify-82-") as directory:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'company-source-verify.db').as_posix()}"
            store = Store(database_url)
            sock = None
            server = None
            server_thread = None
            provider_requests = []
            verification_posts = []
            verify_readbacks = []
            refresh_posts = []
            external_requests = []
            page_errors = []
            try:
                store.migrate()
                store.bind_workspace_mode("PERSONAL")
                spaced_profile = copy.deepcopy(PROFILE)
                spaced_profile.update(id=PROFILE_ID, name="Synthetic Verify Profile", email="verify@example.invalid")
                other_profile = copy.deepcopy(PROFILE)
                other_profile.update(id=OTHER_PROFILE_ID, name="Synthetic Foreign Profile",
                                     email="other-verify@example.invalid")
                store.save_profile(spaced_profile)
                store.save_profile(other_profile)
                save_search_profile(store, {
                    "id": "company-verify-search", "profile_id": PROFILE_ID,
                    "name": "Synthetic Verify Search", "source_ids": [],
                })

                company_id = identity("verify-browser-company", f"https://{SOURCE_HOST}")
                with store.engine.begin() as connection:
                    upsert(connection, m.companies, {
                        "id": company_id, "name": "Synthetic Verify Employer", "domain": "",
                    })
                source = upsert_company_job_source(
                    store, company_id=company_id, provider="json_feed", tenant_identifier=company_id,
                    career_url=f"https://{SOURCE_HOST}/careers",
                    public_api_url=f"https://{SOURCE_HOST}/jobs.json",
                    collection_strategy="PUBLIC_JSON", enabled=True,
                    discovered_automatically=True, confidence=0.45,
                )
                with store.engine.begin() as connection:
                    record_company_source_enrolled(connection, PROFILE_ID, company_id, source["id"])
                record_company_domain(
                    store, company_id, SOURCE_HOST, "VERIFIED_EXISTING_DOMAIN",
                    ["Synthetic browser verification authority"],
                )
                source_version_value = source_version(source)
                initial_monitoring = configure_monitoring(
                    store, source["id"], source_version_value, 0, 3600,
                )

                source_fields = (
                    "id", "company_id", "provider", "tenant", "endpoint", "career_url",
                    "public_api_url", "collection_strategy", "enabled", "identity_authorization",
                    "last_validation", "last_success",
                )
                health_fields = (
                    "revision", "enabled", "authorization", "poll_interval", "status", "last_attempt",
                    "next_due", "last_error", "failure_count", "operation_id",
                    "rediscovery_operation_id", "completed_operation_id",
                    "last_collection_duration_ms", "last_collection_new_postings",
                    "last_collection_duplicates",
                )

                def persisted_snapshot():
                    with store.engine.connect() as connection:
                        saved_source = dict(connection.execute(select(m.company_sources).where(
                            m.company_sources.c.id == source["id"])).mappings().one())
                        domains = [dict(row) for row in connection.execute(select(m.company_domains).where(
                            m.company_domains.c.company_id == company_id).order_by(m.company_domains.c.id)).mappings()]
                        monitoring = dict(connection.execute(select(m.company_source_monitoring).where(
                            m.company_source_monitoring.c.source_id == source["id"])).mappings().one())
                        jobs = [dict(row) for row in connection.execute(
                            select(m.jobs).order_by(m.jobs.c.id)).mappings()]
                        postings = [dict(row) for row in connection.execute(
                            select(m.postings).order_by(m.postings.c.id)).mappings()]
                    return {
                        "source_authority": {field: saved_source[field] for field in source_fields},
                        "domains": domains,
                        "monitor_health": {field: monitoring[field] for field in health_fields},
                        "jobs": jobs,
                        "postings": postings,
                    }

                before = persisted_snapshot()
                env = {
                    "MJOBS_DATABASE_URL": database_url,
                    "MJOBS_OPERATION_MODE": "PERSONAL",
                    "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                    "MJOBS_OUTPUT_DIR": str(root / "outputs"),
                }
                app = create_app(
                    store, "http://127.0.0.1:1", root / "outputs",
                    redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL",
                )
                verify_route = "/company-sources/{source_id}/verify"
                status_route = "/profiles/{profile_id}/company-sources/{source_id}/verifications/{request_id}"
                api_paths = {getattr(route, "path", None) for route in app.router.routes}
                self.assertIn(verify_route, api_paths)
                self.assertIn(status_route, api_paths)

                sock = bound_browser_socket()
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                origin_parts = urlsplit(origin)
                server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
                server_thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)

                def synthetic_fetch(_client, url, _deadline):
                    parsed = urlsplit(url)
                    if url not in SOURCE_URLS:
                        raise AssertionError(f"Unexpected synthetic Verify request: {url}")
                    provider_requests.append(url)
                    content_type = (
                        "application/feed+json" if parsed.path.endswith(".json") else "text/html; charset=utf-8"
                    )
                    request = httpx.Request("GET", url)
                    return httpx.Response(200, text=SOURCE_URLS[url], request=request,
                                          headers={"content-type": content_type})

                with patch.dict(os.environ, env), patch.object(
                    PublicCompanyClient, "_request_once", synthetic_fetch,
                ):
                    server_thread.start()
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not server_thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated Verify API did not start within its deadline")
                        time.sleep(0.02)
                    with sync_playwright() as playwright, ExitStack() as resources:
                        browser = playwright.chromium.launch(headless=True)
                        resources.callback(browser.close)
                        context = browser.new_context(viewport={"width": 1365, "height": 1000})
                        resources.callback(context.close)

                        def local_only(route):
                            parsed = urlsplit(route.request.url)
                            if (parsed.scheme, parsed.netloc) != (origin_parts.scheme, origin_parts.netloc):
                                external_requests.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.on("pageerror", lambda error: page_errors.append(str(error)))

                        def track_request(request):
                            path = urlsplit(request.url).path
                            if request.method == "POST" and path.endswith(f"/company-sources/{source['id']}/verify"):
                                verification_posts.append(request)
                            elif (request.method == "POST"
                                  and path.endswith(f"/company-sources/{source['id']}/refresh")):
                                refresh_posts.append(request)
                            elif request.method == "GET" and "/verifications/" in path:
                                verify_readbacks.append(request)

                        page.on("request", track_request)
                        with page.expect_response(lambda response:
                            response.request.method == "GET"
                            and urlsplit(response.url).path == "/company-discovery/requests"
                            and parse_qs(urlsplit(response.url).query).get("profile_id") == [PROFILE_ID]
                        ) as scoped_discovery:
                            page.goto(origin, wait_until="domcontentloaded")
                            page.locator("#active-profile").select_option(PROFILE_ID)
                        self.assertEqual(scoped_discovery.value.status, 200)
                        self.assertNotIn("x-profile-id", scoped_discovery.value.request.headers)
                        page.get_by_role("button", name="Sources", exact=True).click()
                        card = page.locator(f'.company-source-card[data-source-id="{source["id"]}"]')
                        expect(card).to_be_visible()
                        self.assertEqual(verification_posts, [], "Verify must never POST on mount")

                        with page.expect_response(lambda response:
                            response.request.method == "GET"
                            and urlsplit(response.url).path == "/company-sources/view"
                            and parse_qs(urlsplit(response.url).query).get("profile_id") == [OTHER_PROFILE_ID]
                        ) as foreign_view:
                            page.locator("#active-profile").select_option(OTHER_PROFILE_ID)
                        foreign_row = next(row for row in foreign_view.value.json()["company_sources"]
                                           if row["id"] == source["id"])
                        self.assertEqual(foreign_row["profile_id"], OTHER_PROFILE_ID)
                        self.assertIs(foreign_row["profile_company_associated"], False)
                        card = page.locator(f'.company-source-card[data-source-id="{source["id"]}"]')
                        foreign_verify = card.get_by_role("button", name="Verify — unavailable", exact=True)
                        expect(foreign_verify).to_be_disabled()
                        expect(card).not_to_contain_text("endpoint is available")
                        self.assertEqual(verification_posts, [], "Foreign profile must have no Verify capability")

                        with page.expect_response(lambda response:
                            response.request.method == "GET"
                            and urlsplit(response.url).path == "/company-sources/view"
                            and parse_qs(urlsplit(response.url).query).get("profile_id") == [PROFILE_ID]
                        ) as owned_view:
                            page.locator("#active-profile").select_option(PROFILE_ID)
                        owned_row = next(row for row in owned_view.value.json()["company_sources"]
                                         if row["id"] == source["id"])
                        self.assertEqual(owned_row["profile_id"], PROFILE_ID)
                        self.assertIs(owned_row["profile_company_associated"], True)
                        self.assertEqual(owned_row["source_version"], source_version_value)
                        self.assertEqual(owned_row["monitoring"]["revision"], initial_monitoring["revision"])
                        self.assertIs(owned_row["monitoring"]["enabled"], True)
                        card = page.locator(f'.company-source-card[data-source-id="{source["id"]}"]')
                        card.get_by_text("Monitoring and automatic collection", exact=True).click()
                        verify_button = card.get_by_role("button", name="Verify", exact=True)
                        disclosure = card.locator(".company-source-verify")
                        expect(disclosure).to_contain_text("https://verify.example")
                        expect(disclosure).to_contain_text(
                            "Employer-site requests do not include your profile, résumé, or application answers."
                        )
                        expect(verify_button).to_be_enabled()
                        run_now = card.get_by_role("button", name="Run now", exact=True)
                        expect(run_now).to_be_enabled()
                        self.assertEqual(verify_button.inner_text(), "Verify")
                        self.assertEqual(run_now.inner_text(), "Run now")
                        self.assertEqual(verification_posts, [], "Verify must be click-triggered")
                        self.assertEqual(provider_requests, [], "No employer request before explicit Verify click")

                        with page.expect_response(lambda response:
                            response.request.method == "POST"
                            and urlsplit(response.url).path == f'/company-sources/{source["id"]}/verify'
                        ) as queued_response, page.expect_response(lambda response:
                            response.request.method == "GET"
                            and "/verifications/" in urlsplit(response.url).path
                        ) as queued_readback:
                            verify_button.click()
                        queued = queued_response.value
                        self.assertEqual(queued.status, 202, queued.text())
                        queue_body = queued.json()
                        self.assertEqual(set(queue_body), {
                            "profile_id", "source_id", "request_id", "operation_id", "status",
                        })
                        self.assertEqual(queue_body["profile_id"], PROFILE_ID)
                        self.assertEqual(queue_body["source_id"], source["id"])
                        self.assertEqual(queue_body["status"], "QUEUED")
                        self.assertIsInstance(queue_body["request_id"], str)
                        self.assertTrue(queue_body["request_id"])
                        self.assertTrue(queue_body["operation_id"])
                        self.assertEqual(queued.request.post_data_json, {
                            "profile_id": PROFILE_ID,
                            "source_version": source_version_value,
                            "monitoring_revision": initial_monitoring["revision"],
                            "request_id": queue_body["request_id"],
                        })
                        self.assertEqual(len(verification_posts), 1)
                        self.assertEqual(refresh_posts, [], "Verify click must not invoke Run Now")

                        queued_status = queued_readback.value.json()
                        self.assertEqual(queued_status, {
                            "profile_id": PROFILE_ID, "source_id": source["id"],
                            "request_id": queue_body["request_id"],
                            "operation_id": queue_body["operation_id"],
                            "operation_status": "QUEUED",
                            "verification_status": None, "error_category": None,
                        })
                        self.assertEqual(
                            urlsplit(queued_readback.value.url).path.split("/")[2], quote(PROFILE_ID, safe=""),
                        )

                        worker_result = execute_operation(queue_body["operation_id"])
                        self.assertEqual(worker_result.get("status"), "COMPLETED", worker_result)
                        self.assertEqual(provider_requests, [
                            "https://verify.example/robots.txt",
                            "https://verify.example/careers",
                            "https://verify.example/jobs.json",
                        ])
                        with page.expect_response(lambda response:
                            response.request.method == "GET"
                            and "/verifications/" in urlsplit(response.url).path
                        ) as refreshed_readback:
                            card.get_by_role("button", name="Refresh verification status", exact=True).click()
                        completed = refreshed_readback.value.json()
                        self.assertEqual(completed, {
                            "profile_id": PROFILE_ID, "source_id": source["id"],
                            "request_id": queue_body["request_id"],
                            "operation_id": queue_body["operation_id"],
                            "operation_status": "COMPLETED",
                            "verification_status": "ENDPOINT_AVAILABLE", "error_category": None,
                        })
                        verification_result = card.locator(".company-source-verify").get_by_role("status")
                        expect(verification_result).to_have_text("The saved endpoint is available.")

                        readbacks_before_foreign = len(verify_readbacks)
                        page.locator("#active-profile").select_option(OTHER_PROFILE_ID)
                        foreign_card = page.locator(f'.company-source-card[data-source-id="{source["id"]}"]')
                        expect(foreign_card.get_by_role(
                            "button", name="Verify — unavailable", exact=True,
                        )).to_be_disabled()
                        expect(foreign_card).not_to_contain_text("The saved endpoint is available.")
                        self.assertEqual(len(verification_posts), 1, "Foreign profile must not replay the request")
                        self.assertEqual(len(verify_readbacks), readbacks_before_foreign,
                                         "Foreign profile must not read the owned profile result")

                        with page.expect_response(lambda response:
                            response.request.method == "GET"
                            and "/verifications/" in urlsplit(response.url).path
                        ) as returned_profile_readback:
                            page.locator("#active-profile").select_option(PROFILE_ID)
                        returned = returned_profile_readback.value.json()
                        self.assertEqual(returned["verification_status"], "ENDPOINT_AVAILABLE")
                        with page.expect_response(lambda response:
                            response.request.method == "GET"
                            and "/verifications/" in urlsplit(response.url).path
                        ) as reload_readback:
                            page.reload(wait_until="domcontentloaded")
                            expect(page.locator("#active-profile")).to_have_value(PROFILE_ID)
                            page.get_by_role("button", name="Sources", exact=True).click()
                        reloaded = reload_readback.value.json()
                        self.assertEqual(reloaded, {
                            "profile_id": PROFILE_ID, "source_id": source["id"],
                            "request_id": queue_body["request_id"],
                            "operation_id": queue_body["operation_id"],
                            "operation_status": "COMPLETED",
                            "verification_status": "ENDPOINT_AVAILABLE", "error_category": None,
                        })
                        reload_profile_segment = urlsplit(reload_readback.value.url).path.split("/")[2]
                        self.assertEqual(reload_profile_segment, quote(PROFILE_ID, safe=""))
                        expect(page.locator(f'.company-source-card[data-source-id="{source["id"]}"]')) \
                            .to_contain_text("The saved endpoint is available.")
                        self.assertEqual(len(verification_posts), 1, "Reload must read back, never Verify again")
                        self.assertEqual(refresh_posts, [])
                        self.assertEqual(page_errors, [])
                        self.assertEqual(
                            external_requests, [], "Browser requests must remain on the owned loopback origin",
                        )

                after = persisted_snapshot()
                self.assertEqual(after, before, "Verify must not import jobs or mutate source authority or health")
                self.assertEqual(after["jobs"], [])
                self.assertEqual(after["postings"], [])
            finally:
                if server is not None:
                    server.should_exit = True
                if server_thread is not None and server_thread.ident is not None:
                    server_thread.join(timeout=10)
                if sock is not None:
                    sock.close()
                store.engine.dispose()
                self.assertFalse(
                    server_thread and server_thread.is_alive(),
                    "Isolated Verify API must stop within its shutdown bound",
                )


if __name__ == "__main__":
    unittest.main()
