"""Mounted #460 readback of synthetic targets in a read-only SQLite fixture."""

from contextlib import contextmanager
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
import pytest

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE


DIST = Path(__file__).resolve().parents[2] / "apps/web/dist"
# Chromium needs a secure context for startup UUIDs. Playwright still intercepts browser requests.
BROWSER_ORIGIN = "http://127.0.0.1:49152"
TEST_CLIENT_ORIGIN = "http://127.0.0.1"
PROFILE_ID = PROFILE["id"]
CAMPAIGN_ID = "mixed-targets"
CAMPAIGN_NAME = "Synthetic mixed-target campaign"
ANALYTICS_PATH = f"/profiles/{PROFILE_ID}/campaign-analytics"
READBACK_PATHS = {
    "/", "/applications", "/company-discovery/requests", "/company-sources/view",
    "/health", "/jobs", "/operations", "/profiles", "/search-profiles", "/search-skills",
    "/settings", "/source-candidates", "/sources", f"/profiles/{PROFILE_ID}", ANALYTICS_PATH,
    f"/profiles/{PROFILE_ID}/search-profile-suggestions",
}
STARTUP_PROBE = """
if (window === window.top) {
  console.debug('mjobs-460-context ' + Number(window.isSecureContext) +
    Number(typeof window.crypto?.randomUUID === 'function'));
  document.addEventListener('DOMContentLoaded', () => {
    const root = document.getElementById('root');
    console.debug('mjobs-460-dom ' + Number(Boolean(root)) +
      Number(Boolean(root?.firstElementChild)) +
      Number(Boolean(document.getElementById('active-profile'))));
  }, {once: true});
}
"""


@contextmanager
def _diagnostic_receipt(tmp_path):
    receipt = {
        "startup": {}, "page_errors": {}, "failed_requests": {}, "responses": {}, "blocked": {},
        "checks": dict.fromkeys(("navigation", "active_profile", "analytics", "no_submission"), "NOT_REACHED"),
    }
    try:
        yield receipt
    finally:
        try:
            (tmp_path / "startup-diagnostics.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        except OSError:
            # An unavailable diagnostic sink must not mask the fixture result.
            pass


def _increment(counts, kind):
    counts[kind] = min(counts.get(kind, 0) + 1, 255)


def _observe_startup(page, receipt):
    def request_kind(request):
        url = urlsplit(request.url)
        if f"{url.scheme}://{url.netloc}" != BROWSER_ORIGIN:
            return "off_origin"
        if url.path == ANALYTICS_PATH:
            return "analytics"
        if url.path == "/":
            return "document"
        if url.path.startswith("/assets/"):
            return {"script": "script", "stylesheet": "stylesheet"}.get(request.resource_type, "other_asset")
        return "other_readback"

    def observe_console(message):
        if message.type != "debug":
            return
        text = message.text
        context = re.fullmatch(r"mjobs-460-context ([01])([01])", text)
        if context:
            receipt["startup"]["secure_context"] = context[1] == "1"
            receipt["startup"]["uuid_available"] = context[2] == "1"
        dom = re.fullmatch(r"mjobs-460-dom ([01])([01])([01])", text)
        if dom:
            receipt["startup"]["domcontentloaded"] = {
                "root_present": dom[1] == "1", "root_has_child": dom[2] == "1", "active_profile_present": dom[3] == "1",
            }

    def observe_error(error):
        message = str(error)[:256]
        kind = "uuid_unavailable" if "randomUUID is not a function" in message else "other"
        _increment(receipt["page_errors"], kind)

    def observe_response(response):
        kind = request_kind(response.request)
        facts = receipt["responses"].setdefault(kind, {})
        _increment(facts, "count")
        facts["last_status"] = response.status
        if response.status >= 400:
            _increment(facts, "http_errors")

    page.on("console", observe_console)
    page.on("pageerror", observe_error)
    page.on("requestfailed", lambda request: _increment(receipt["failed_requests"], request_kind(request)))
    page.on("response", observe_response)
    page.add_init_script(STARTUP_PROBE)


def _record_prepared_applications(store):
    store.save_profile(PROFILE)
    save_search_profile(store, {
        "id": CAMPAIGN_ID, "profile_id": PROFILE_ID, "name": CAMPAIGN_NAME,
        "enabled": False, "source_ids": [],
    })
    profile_version = store.profile(PROFILE_ID)["version"]
    prepared_at = "2026-10-08T12:00:00Z"
    with store.engine.begin() as connection:
        connection.execute(m.companies.insert().values(
            id="fixture-employer", name="Synthetic fixture employer", domain="",
        ))
        for target in ("MOCK", "REAL"):
            suffix = target.lower()
            application_id, job_id, route_id = f"app-{suffix}", f"job-{suffix}", f"route-{suffix}"
            application_context = {
                "profile_id": PROFILE_ID, "application_id": application_id, "target": target,
            }
            connection.execute(m.jobs.insert().values(
                id=job_id, company_id="fixture-employer", requisition=job_id,
                title="Synthetic role", description="Fixture record", skills=[],
                location="Remote", remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.routes.insert().values(
                id=route_id, job_id=job_id, company_id="fixture-employer", provider="mock",
                tenant="fixture", requisition=job_id, url=f"https://employer.example.test/{job_id}",
            ))
            connection.execute(m.applications.insert().values(
                id=application_id, job_id=job_id, route_id=route_id, profile_id=PROFILE_ID,
                profile_version=profile_version, state="PREPARED", target=target,
                fact_ids=[], trace=[], document_version=1, created_at=prepared_at,
            ))
            connection.execute(m.audit.insert().values(
                id=f"prepare-{suffix}", entity_id=application_id, action="DOCUMENTS_PREPARED",
                timestamp=prepared_at, payload={
                    "document_version": 1, "profile_version": profile_version,
                    "preparation_config": {"campaign_id": CAMPAIGN_ID},
                    "application_context": application_context,
                },
            ))
            connection.execute(m.audit.insert().values(
                id=identity("application-tracking-event", PROFILE_ID, application_id, "response"),
                entity_id=identity("application-tracking", PROFILE_ID, application_id),
                action="APPLICATION_PIPELINE_STATUS", timestamp="2026-10-09T09:00:00Z",
                payload={
                    "status": "RECRUITER_CONTACT", "attribution": "USER_REPORTED", "sequence": 1,
                    "application_context": application_context,
                },
            ))


@contextmanager
def _campaign_readback(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'campaign.db').as_posix()}")
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        _record_prepared_applications(store)
        app = create_app(store, "http://127.0.0.1:1", tmp_path, operation_mode="FIXTURE")
        with TestClient(app, base_url=TEST_CLIENT_ORIGIN, follow_redirects=False) as client:
            yield store, client
    finally:
        store.engine.dispose()


def test_loopback_readback_returns_exact_synthetic_campaign_records(tmp_path):
    with _campaign_readback(tmp_path) as (_, client):
        assert client.get("/settings", headers={"Host": "mjobs-fixture.test"}).status_code == 400
        settings = client.get("/settings").raise_for_status().json()
        assert settings["operation_mode"] == "FIXTURE"
        assert settings["external_submission_enabled"] is False

        report = client.get(ANALYTICS_PATH).raise_for_status().json()
        assert report["profile_id"] == PROFILE_ID
        campaign, = report["campaigns"]
        assert campaign["campaign_id"] == CAMPAIGN_ID
        assert campaign["local_only"] == {
            "applications": 1, "responses": 1, "interviews": 0,
            "outcomes": {"offers": 0, "rejections": 0, "withdrawals": 0, "unknown": 1},
        }
        drilldown = campaign["drilldown"]
        assert sorted((row["application_id"], row["job_id"], row["target"])
                      for row in drilldown["applications"]) == [
            ("app-mock", "job-mock", "MOCK"), ("app-real", "job-real", "REAL"),
        ]
        assert sorted((row["application_id"], row["target"]) for row in drilldown["responses"]) == [
            ("app-mock", "MOCK"), ("app-real", "REAL"),
        ]


@pytest.mark.skipif(not (DIST / "index.html").is_file(), reason="Build apps/web before browser acceptance")
def test_mounted_campaign_distinguishes_synthetic_mock_from_real_target(tmp_path):
    with _diagnostic_receipt(tmp_path) as receipt, _campaign_readback(tmp_path) as (store, client):
        blocked_requests = []
        checks = receipt["checks"]

        with sync_playwright() as playwright:
            assert client.get("/settings").raise_for_status().json()["external_submission_enabled"] is False

            def serve_readback(route):
                request = route.request
                url = urlsplit(request.url)
                off_origin = f"{url.scheme}://{url.netloc}" != BROWSER_ORIGIN
                if off_origin or request.method != "GET":
                    kind = "off_origin" if off_origin else "write"
                    if kind not in blocked_requests:
                        blocked_requests.append(kind)
                    _increment(receipt["blocked"], kind)
                    route.abort()
                elif url.path in {"/ready", "/readiness"}:
                    # Keep readiness from probing Redis or an employer fixture.
                    route.fulfill(json={"status": "ready", "checks": {}, "db_backend": "sqlite"})
                elif url.path in READBACK_PATHS or url.path.startswith("/assets/"):
                    response = client.get(url.path, params=url.query)
                    route.fulfill(status=response.status_code, body=response.content,
                                  content_type=response.headers.get("content-type"))
                else:
                    route.fulfill(status=404, json={"detail": "Outside fixture readback routes"})

            browser = playwright.chromium.launch(headless=True, args=["--disable-background-networking"])
            try:
                context = browser.new_context(service_workers="block")
                context.route("**/*", serve_readback)
                page = context.new_page()
                page.add_init_script(f"localStorage.setItem('mjobs-profile', '{PROFILE_ID}')")
                _observe_startup(page, receipt)
                checks["navigation"] = "STARTED"
                page.goto(BROWSER_ORIGIN, wait_until="domcontentloaded")
                checks["navigation"] = "PASS"
                checks["active_profile"] = "STARTED"
                expect(page.get_by_label("Active profile", exact=True)).to_have_value(PROFILE_ID)
                checks["active_profile"] = "PASS"
                checks["analytics"] = "STARTED"
                page.get_by_role("button", name="Sources", exact=True).click()
                mount = page.locator("section.ledger-section").filter(has=page.get_by_role(
                    "heading", name="Scheduled search profiles", exact=True,
                ))
                card = mount.get_by_role("region", name="Campaign analytics").locator("article").filter(
                    has=page.get_by_role("heading", name=CAMPAIGN_NAME, exact=True),
                )
                expect(card.get_by_text(
                    "Local-only mock records included in these totals and rates (not real employer outcomes): "
                    "1 application, 1 response, 0 interviews, 0 offers, 0 rejections, 0 withdrawals, 1 unknown outcome.",
                    exact=True,
                )).to_be_visible()
                chart = card.get_by_role("region", name="Funnel chart")
                drill = card.get_by_role("region", name="Funnel drill-through")
                for stage, label in (("applications", "Application"), ("responses", "Response"),
                                     ("unknown", "Unknown outcome")):
                    button = chart.locator(f"[data-stage='{stage}']")
                    expect(button).to_have_attribute("data-count", "2")
                    expect(button.get_by_text("· 1 local-only mock", exact=True)).to_be_visible()
                    button.click()
                    rows = drill.get_by_role("listitem")
                    expect(rows).to_have_count(2)
                    mock = rows.filter(has_text=re.compile(rf"^{label} · app-mock ·"))
                    real = rows.filter(has_text=re.compile(rf"^{label} · app-real ·"))
                    expect(mock.get_by_text("Local-only mock", exact=True)).to_be_visible()
                    expect(real).to_be_visible()
                    expect(real.get_by_text("Local-only mock", exact=True)).to_have_count(0)
                checks["analytics"] = "PASS"
            finally:
                browser.close()

        checks["no_submission"] = "STARTED"
        assert blocked_requests == []
        with store.engine.connect() as connection:
            assert connection.execute(m.attempts.select()).first() is None
            rows = connection.execute(m.applications.select()).mappings().all()
            assert sorted((row["id"], row["job_id"], row["target"], row["state"]) for row in rows) == [
                ("app-mock", "job-mock", "MOCK", "PREPARED"), ("app-real", "job-real", "REAL", "PREPARED"),
            ]
            assert all(row["submitted_at"] is None and row["confirmation"] is None for row in rows)
        checks["no_submission"] = "PASS"
