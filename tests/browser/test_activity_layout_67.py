"""Targeted Activity presentation checks for UI/UX item 67.

Uses an isolated temporary SQLite fixture, built apps/web/dist, loopback-only
mounted Chromium, and synthetic Activity records. No persistent server,
external request, or real profile data is used.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store

ROOT = Path(__file__).resolve().parents[2]

PROFILE = {
    "id": "fixture",
    "name": "Morgan Example",
    "email": "morgan@example.invalid",
    "answers": [
        {
            "id": key,
            "text": value,
            "source": "fictional-test-profile",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        }
        for key, value in (
            ("country", "United States"),
            ("remote", "yes"),
            ("fixture_question", "Controlled fictional test application."),
        )
    ],
    "facts": [
        {
            "id": "python",
            "text": "Python",
            "kind": "skill",
            "source": "fictional-test-profile",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        },
        {
            "id": "sql",
            "text": "SQL",
            "kind": "skill",
            "source": "fictional-test-profile",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        },
    ],
}

AUDIT_TYPES = [
    ("JOB_DISCOVERED", "Job added to this profile's search", "Data Engineer", "Example Systems Inc."),
    ("JOB_DISCOVERED", "Job added to this profile's search", "Platform Engineer", "Harborlight Systems"),
    ("MATCH_SCORED", "Job match scored", "Data Engineer", "Example Systems Inc."),
    ("COMPANY_DISCOVERED", "Company discovered for this profile", "Profile", "Northwind Example"),
    ("COMPANY_SOURCE_ENROLLED", "Company job source enrolled", "Profile", "Northwind Example"),
    ("APPLICATION_STATUS_REPORTED", "Application status reported by you", "Python Developer", "Example Systems Inc."),
    ("APPLICATION_CONFIRMATION_CHECKED", "Application confirmation checked", "Python Developer", "Example Systems Inc."),
    ("DOCUMENTS_PREPARED", "Resume prepared", "Data Engineer", "Harborlight Systems"),
    ("APPLICATION_NOTE_ADDED", "Application note added", "Platform Engineer", "Harborlight Systems"),
    ("PROFILE_UPDATED", "Profile details updated", "Profile", ""),
    ("SETTING_CHANGED", "A profile setting changed", "Profile", ""),
    ("MATCHING_REFRESHED", "Profile matching refreshed", "Profile", ""),
    ("APPLICATION_QUEUED", "Application preparation queued", "Data Engineer", "Example Systems Inc."),
    ("APPLICATION_STARTED", "Application preparation started", "Data Engineer", "Example Systems Inc."),
    ("APPLICATION_FAILED", "Application preparation failed", "Data Engineer", "Example Systems Inc."),
    ("COVER_LETTER_GENERATED", "Cover letter prepared", "Platform Engineer", "Harborlight Systems"),
    ("JOB_MERGED", "New source posting attached to an existing job", "Data Engineer", "Example Systems Inc."),
    ("APPLICATION_REPORTED", "You reported applying outside MJobs", "Data Engineer", "Example Systems Inc."),
    ("RESUME_OUTCOME_CORRECTED", "Reported outcome corrected", "Platform Engineer", "Harborlight Systems"),
    ("SETTING_CHANGED", "A profile setting changed", "Profile", ""),
    ("COMPANY_DISCOVERED", "Company discovered for this profile", "Profile", "Juniper Example"),
    ("JOB_DISCOVERED", "Job added to this profile's search", "Systems Administrator", "Northwind Example"),
]
AUDIT_EVENTS = [
    {
        "id": f"synthetic-audit-{index:02d}",
        "type": audit_type,
        "summary": summary,
        "subject": subject,
        "company": company,
        "timestamp": f"2026-12-{20 - (index // 4):02d}T{(18 - (index % 4)):02d}:{index:02d}:00Z",
        "raw_payload": "SYNTHETIC_AUDIT_RAW_SECRET",
    }
    for index, (audit_type, summary, subject, company) in enumerate(AUDIT_TYPES)
]

SEARCH_HISTORY = {
    "profile_id": "fixture",
    "next_cursor": None,
    "items": [
        {
            "id": "synthetic-run-1",
            "profile_id": "fixture",
            "source": "greenhouse",
            "query": "Platform engineer",
            "filters": {"remote": True, "posted_within_days": 14},
            "started_at": "2026-12-20T17:00:00Z",
            "finished_at": "2026-12-20T17:02:00Z",
            "results": 12,
            "new_jobs": 4,
            "duplicates": 3,
            "posting_activity": {"new": 4, "unchanged": 5, "updated": 3},
            "errors": [],
            "status": "COMPLETED",
        },
        {
            "id": "synthetic-run-2",
            "profile_id": "fixture",
            "source": "remoteok",
            "query": "Data engineer",
            "filters": None,
            "started_at": "2026-12-19T12:00:00Z",
            "finished_at": "2026-12-19T12:01:00Z",
            "results": None,
            "new_jobs": None,
            "duplicates": None,
            "errors": ["Synthetic source rate limit while reading public feed."],
            "status": "FAILED",
        },
        {
            "id": "synthetic-run-3",
            "profile_id": "fixture",
            "source": "lever",
            "query": "Support engineer",
            "filters": {"remote": False},
            "started_at": "2026-12-18T09:00:00Z",
            "finished_at": "2026-12-18T09:00:30Z",
            "results": 0,
            "new_jobs": 0,
            "duplicates": 0,
            "errors": [],
            "status": "CANCELLED",
        },
    ],
}

DISCOVERY_EVENTS = [
    {
        "event_type": "COMPANY_SOURCE_ENROLLED",
        "summary": "Added a direct employer source for Example Systems Inc.",
        "timestamp": "2026-12-20T18:00:00Z",
    },
    {
        "event_type": "FEED_IMPORT_COMPLETE",
        "summary": "Imported 47 active openings",
        "timestamp": "2026-12-20T17:58:00Z",
    },
    {
        "event_type": "COMPANY_FEED_MATCHES",
        "summary": "6 openings match this profile",
        "timestamp": "2026-12-20T17:58:30Z",
    },
    {
        "event_type": "COMPANY_DISCOVERY_ATTEMPT",
        "summary": "Company discovery attempt needs review.",
        "timestamp": "2026-12-20T17:55:00Z",
        "details": {
            "company": "Harborlight Systems",
            "triggers": ["Previously unseen company", "High-match job"],
            "attempt_state": "DEAD_LETTERED",
            "attempt_count": 2,
            "ats_provider": "Greenhouse",
            "confidence": 0.94,
            "confidence_basis": "ATS detection",
            "evidence": ["Official domain verified", "ATS detected"],
            "source_created": True,
            "results": {"jobs_enumerated": 50, "jobs_imported": 47, "matched_jobs": 6},
            "error": "No official employer website could be verified.",
        },
    },
    {
        "event_type": "COMPANY_DISCOVERED",
        "summary": "Discovered Example Systems Inc",
        "origin": "Remote OK",
        "timestamp": "2026-12-20T17:50:00Z",
    },
]

QUEUE_ITEMS = [
    {"request_id": "synthetic-request-1", "company": "Harborlight Systems", "state": "NEEDS_REVIEW",
     "priority": "HIGH", "updated_at": "2026-12-20T17:55:00Z", "attempt_count": 2},
    {"request_id": "synthetic-request-2", "company": "Northwind Example", "state": "RUNNING",
     "priority": "STANDARD", "updated_at": "2026-12-20T17:40:00Z", "attempt_count": 1},
    {"request_id": "synthetic-request-3", "company": "Juniper Example", "state": "SUCCEEDED",
     "priority": "STANDARD", "updated_at": "2026-12-20T17:20:00Z", "attempt_count": 1},
]
QUEUE_COUNTS = {
    "total": 3, "queued": 0, "running": 1, "succeeded": 1,
    "needs_review": 1, "cancelled": 0, "unknown": 0,
}

DEAD_LETTERS = {
    "count": 2,
    "operations": [
        {"id": "synthetic-dead-letter-0001", "kind": "COMPANY_DISCOVER", "state": "DEAD_LETTERED",
         "attempt_count": 3, "error": "RETRY_LIMIT_REACHED",
         "last_attempt_at": "2026-12-20T17:20:00Z", "dead_lettered_at": "2026-12-20T17:25:00Z",
         "updated_at": "2026-12-20T17:25:00Z", "retryable": True, "cancel_requested": False},
        {"id": "synthetic-dead-letter-0002", "kind": "DOCUMENT_GENERATE", "state": "DEAD_LETTERED",
         "attempt_count": 2, "error": "DOCUMENT_GENERATION_FAILED",
         "last_attempt_at": "2026-12-20T17:10:00Z", "dead_lettered_at": "2026-12-20T17:12:00Z",
         "updated_at": "2026-12-20T17:12:00Z", "retryable": False,
         "retry_blocked_reason": "Document generation requires a current reviewed profile.",
         "cancel_requested": False},
    ],
}

RECORDED_OPS = {
    "operations": [
        {"id": "synthetic-operation-00000001", "entity_id": "company-example-systems",
         "kind": "COMPANY_DISCOVER", "state": "RUNNING", "error": None, "attempt_count": 1,
         "cancel_requested": False, "updated_at": "2026-12-20T17:56:00Z"},
        {"id": "synthetic-operation-00000002", "entity_id": "job-example-001", "kind": "PREPARE",
         "state": "FAILED", "error": "The document rendering step did not complete.",
         "attempt_count": 2, "cancel_requested": False, "updated_at": "2026-12-20T17:30:00Z"},
    ],
    "queue_depth": None,
}

PROGRESS = {
    "operations": [
        {
            "operation_id": "synthetic-progress-0001",
            "operation_type": "DISCOVER",
            "entity_id": "company-example-systems",
            "state": "RUNNING",
            "current_step": "FETCHING_POSTINGS",
            "progress": 40,
            "started_at": "2026-12-20T17:54:00Z",
            "updated_at": "2026-12-20T17:56:00Z",
            "retry_count": 0,
            "recovery_summary": None,
        },
        {
            "operation_id": "synthetic-progress-0002",
            "operation_type": "PREPARE",
            "entity_id": "job-example-001",
            "job_id": "job-example-001",
            "job_label": "Data Engineer",
            "state": "COMPLETED",
            "current_step": "COMPLETED",
            "progress": 100,
            "started_at": "2026-12-20T17:00:00Z",
            "updated_at": "2026-12-20T17:01:00Z",
            "completed_at": "2026-12-20T17:01:00Z",
            "retry_count": 0,
            "recovery_summary": None,
        },
    ],
}

WORKER_HEALTH = {
    "observed_at": "2026-12-20T18:00:00Z",
    "workers": [
        {"name": "0123456789abcdef0123456789abcdef", "queues": ["mjobs-ai"], "state": "busy",
         "heartbeat": "2026-12-20T17:59:45Z", "stale": False},
        {"name": "synthetic-worker-apply-02", "queues": ["mjobs-apply"], "state": "idle",
         "heartbeat": "2026-12-20T17:58:30Z", "stale": True},
    ],
    "queues": [
        {"name": "mjobs-ai", "worker_heartbeat": "2026-12-20T17:59:45Z", "active_workers": 1,
         "stale_workers": 0, "running_tasks": 1, "queue_depth": 2, "failed_tasks": 0,
         "average_duration_seconds": 6.4},
        {"name": "mjobs-apply", "worker_heartbeat": "2026-12-20T17:58:30Z", "active_workers": 0,
         "stale_workers": 1, "running_tasks": 0, "queue_depth": 0, "failed_tasks": 1,
         "average_duration_seconds": None},
    ],
}

RETENTION_PREVIEW = {
    "policy": [
        {"id": "debug_screenshots", "category": "DEBUG_SCREENSHOT", "pattern": "debug/*.png", "max_age_days": 7},
        {"id": "temporary_html", "category": "TEMP_HTML", "pattern": "tmp/*.html", "max_age_days": 14},
        {"id": "old_raw_payloads", "category": "RAW_PAYLOAD", "pattern": "raw/*.json", "max_age_days": 30},
        {"id": "temporary_browser_artifacts", "category": "BROWSER_ARTIFACT", "pattern": "browser/*", "max_age_days": 14},
        {"id": "temporary_generated_files", "category": "GENERATED_TEMPORARY", "pattern": "generated/*", "max_age_days": 30},
        {"id": "rotated_logs", "category": "ROTATED_LOG", "pattern": "logs/*.log", "max_age_days": 60},
    ],
    "preview": {
        "status": "OK",
        "dry_run": True,
        "by_category": {
            "DEBUG_SCREENSHOT": {"candidate_count": 3, "candidate_bytes": 150000},
            "TEMP_HTML": {"candidate_count": 1, "candidate_bytes": 4000},
            "RAW_PAYLOAD": {"candidate_count": 2, "candidate_bytes": 80000},
            "BROWSER_ARTIFACT": {"candidate_count": 0, "candidate_bytes": 0},
            "GENERATED_TEMPORARY": {"candidate_count": 0, "candidate_bytes": 0},
            "ROTATED_LOG": {"candidate_count": 4, "candidate_bytes": 120000},
        },
    },
    "last_sweep": {"status": "OK", "dry_run": False, "removed_count": 3, "removed_bytes": 204800},
    "cleanup_control": {"source": "PERSISTED_POLICY", "state": "DISABLED", "policy_revision": 2},
}

RETENTION_POLICY = {
    "revision": 2,
    "config_fingerprint": "a" * 64,
    "enabled": False,
    "pruning_allowed": True,
    "requires_review": False,
    "rules": [
        {"id": "debug_screenshots", "category": "DEBUG_SCREENSHOT", "max_age_days": 7},
        {"id": "temporary_html", "category": "TEMP_HTML", "max_age_days": 14},
        {"id": "old_raw_payloads", "category": "RAW_PAYLOAD", "max_age_days": 30},
        {"id": "temporary_browser_artifacts", "category": "BROWSER_ARTIFACT", "max_age_days": 14},
        {"id": "temporary_generated_files", "category": "GENERATED_TEMPORARY", "max_age_days": 30},
        {"id": "rotated_logs", "category": "ROTATED_LOG", "max_age_days": 60},
    ],
}

READINESS = {
    "status": "degraded",
    "checks": {
        "configuration": True,
        "database": True,
        "queue": False,
        "worker": False,
        "scheduler": False,
        "workers": True,
        "mock": True,
    },
}


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class ActivityLayout67BrowserTests(unittest.TestCase):
    def _serve_and_seed(self, root: Path):
        store = Store(f"sqlite:///{(root / 'activity-layout.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        store.save_profile(copy.deepcopy(PROFILE))
        app = create_app(
            store, "http://127.0.0.1:1", ROOT, "redis://127.0.0.1:1/0",
            operation_mode="PERSONAL",
        )
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                server.should_exit = True
                self.fail("Isolated Activity layout API did not start")
            time.sleep(0.02)
        return store, sock, server, thread, origin

    def _install_routes(self, context, origin: str, external: list[str]):
        def fulfill(route, payload, status=200):
            route.fulfill(
                status=status,
                content_type="application/json",
                body=json.dumps(payload),
            )

        def handle(route):
            url = urlsplit(route.request.url)
            if url.netloc != urlsplit(origin).netloc:
                external.append(route.request.url)
                route.abort()
                return
            path = url.path
            if path == "/readiness":
                fulfill(route, READINESS)
                return
            if path == "/profiles/fixture/audit-history":
                fulfill(route, {"events": AUDIT_EVENTS})
                return
            if path == "/profiles/fixture/search-history":
                fulfill(route, SEARCH_HISTORY)
                return
            if path == "/profiles/fixture/company-discovery/activity":
                fulfill(route, {"profile_id": "fixture", "events": DISCOVERY_EVENTS})
                return
            if path == "/profiles/fixture/company-discovery/queue":
                fulfill(route, {"profile_id": "fixture", "items": QUEUE_ITEMS, "counts": QUEUE_COUNTS})
                return
            if path == "/operations/dead-letter-queue":
                fulfill(route, DEAD_LETTERS)
                return
            if path == "/profiles/fixture/operations/progress/events":
                route.abort()
                return
            if path == "/profiles/fixture/operations/progress":
                fulfill(route, PROGRESS)
                return
            if path == "/worker-health":
                fulfill(route, WORKER_HEALTH)
                return
            if path == "/retention/preview":
                fulfill(route, RETENTION_PREVIEW)
                return
            if path == "/retention/policy":
                fulfill(route, RETENTION_POLICY)
                return
            if path == "/operations":
                fulfill(route, RECORDED_OPS)
                return
            route.continue_()

        context.route("**/*", handle)

    def _open_activity(self, page, origin: str):
        page.goto(origin, wait_until="domcontentloaded")
        page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector("#active-profile", timeout=15000)
        setup_later = page.get_by_role("button", name="Set up later", exact=True)
        if setup_later.count() and setup_later.first.is_visible():
            setup_later.first.click()
        navigate_to_tab(page, "Activity")
        page.wait_for_selector(".activity-ledger", timeout=15000)
        page.wait_for_selector(".activity-audit-list li", timeout=15000)
        page.wait_for_selector(".activity-section.worker-health table", timeout=15000)
        page.wait_for_selector(".activity-discovery-list", timeout=15000)
        page.wait_for_selector("details.activity-settings-disclosure > summary", timeout=15000)
        page.wait_for_selector(".activity-section[aria-label='Company discovery queue'] .activity-queue-list", timeout=15000)

    def test_status_filters_on_demand_details_errors_and_mobile_tables(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-activity-layout-67-") as directory:
            root = Path(directory)
            store, sock, server, thread, origin = self._serve_and_seed(root)
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for width, height in ((1440, 900), (390, 844), (320, 800)):
                            context = browser.new_context(
                                viewport={"width": width, "height": height},
                                locale="en-US",
                            )
                            external: list[str] = []
                            page_errors: list[str] = []
                            requests: list[tuple[str, str]] = []
                            self._install_routes(context, origin, external)
                            page = context.new_page()
                            page.on("pageerror", lambda err: page_errors.append(str(err)))
                            page.on("request", lambda request: requests.append((
                                request.method, urlsplit(request.url).path,
                            )))
                            self._open_activity(page, origin)

                            layout = page.evaluate("""() => {
                              const rect = sel => {
                                const el = document.querySelector(sel);
                                if (!el) return null;
                                const r = el.getBoundingClientRect();
                                return {top: r.top, bottom: r.bottom, height: r.height, width: r.width, left: r.left, right: r.right};
                              };
                              const ledger = rect('.activity-ledger');
                              return {
                                width: innerWidth,
                                height: innerHeight,
                                scrollWidth: document.documentElement.scrollWidth,
                                ledger,
                                header: rect('.activity-ledger .page-header'),
                                refresh: rect('.activity-ledger .page-header-action button'),
                                scopeStrip: rect('.activity-scope-strip'),
                                scopeLabels: [...document.querySelectorAll('.activity-scope-strip dt')]
                                  .map(el => el.textContent?.trim()),
                                jumpNav: rect('.activity-jump-nav'),
                                historyBand: rect('#activity-history'),
                                serviceText: document.querySelector('.activity-scope-strip .status-chip')?.textContent?.trim(),
                                outside: [...document.querySelectorAll('.activity-ledger *')]
                                  .filter(el => {
                                    const wrapper = el.closest('.activity-table-wrap');
                                    return !wrapper || el === wrapper;
                                  })
                                  .filter(el => el.getBoundingClientRect().right > innerWidth + 0.5)
                                  .slice(0, 8)
                                  .map(el => ({tag: el.tagName, cls: el.className, right: el.getBoundingClientRect().right})),
                              };
                            }""")
                            # At 320 the standalone shared shell safety badge can overflow
                            # outside Activity ownership; Activity-owned geometry stays checked.
                            if width > 320:
                                self.assertLessEqual(
                                    layout["scrollWidth"], layout["width"],
                                    f"{width}: document horizontal overflow {layout}",
                                )
                            self.assertLessEqual(
                                layout["ledger"]["right"], layout["width"] + 0.5,
                                f"{width}: Activity ledger horizontal overflow {layout}",
                            )
                            self.assertEqual(layout["outside"], [], f"{width}: Activity overflow {layout}")
                            self.assertEqual(
                                layout["scopeLabels"],
                                ["Profile", "Services", "Audit events", "Active work", "Dead letters"],
                                f"{width}: scope statuses must stay visible",
                            )
                            self.assertEqual(layout["serviceText"], "3 unavailable")
                            self.assertLess(layout["scopeStrip"]["bottom"], layout["height"],
                                            f"{width}: first-visible status below viewport")
                            self.assertLess(layout["jumpNav"]["bottom"], layout["height"])
                            if width <= 780:
                                self.assertLessEqual(layout["jumpNav"]["height"], 44.5,
                                                     f"{width}: section jump links must stay one row")
                                self.assertLess(layout["refresh"]["width"], layout["ledger"]["width"] * 0.6,
                                                "mobile Refresh activity must stay compact, not a full row")
                                self.assertLessEqual(layout["header"]["height"], 112,
                                                     "mobile header should stay compact")
                                self.assertLess(layout["historyBand"]["top"], layout["height"] - 70,
                                                "History heading should be visible above bottom navigation")

                            # Usable audit filtering; semantics and complete source stay intact.
                            self.assertEqual(page.locator("[data-audit-event-id]").count(), 22)
                            self.assertEqual(page.get_by_label("Search audit events").count(), 1)
                            type_select = page.get_by_label("Event type")
                            type_select.select_option("JOB_DISCOVERED")
                            expect(page.locator("[data-audit-event-id]")).to_have_count(3)
                            expect(page.get_by_role("status").filter(
                                has_text="Showing 3 of 22 audit events.")).to_be_visible()
                            type_select.select_option("all")
                            page.get_by_label("Search audit events").fill("Northwind")
                            expect(page.locator("[data-audit-event-id]")).to_have_count(3)
                            expect(page.get_by_role("status").filter(
                                has_text="Showing 3 of 22 audit events.")).to_be_visible()
                            page.get_by_label("Search audit events").fill("does-not-match-any-record")
                            expect(page.locator("[data-audit-event-id]")).to_have_count(0)
                            expect(page.get_by_text("No audit events match this filter")).to_be_visible()
                            page.get_by_role("button", name="Clear audit filters").click()
                            expect(page.locator("[data-audit-event-id]")).to_have_count(22)
                            expect(page.locator('#activity-audit-query')).to_have_value("")
                            expect(page.locator('ol[aria-label="Audit history"]')).to_be_visible()
                            expect(page.get_by_role("region", name="Scrollable audit history")).to_have_attribute(
                                "tabindex", "0")
                            first_audit = page.locator("[data-audit-event-id]").first
                            expect(first_audit).to_contain_text("Job added to this profile's search")
                            expect(first_audit).to_contain_text("JOB_DISCOVERED")
                            self.assertNotIn("SYNTHETIC_AUDIT_RAW_SECRET", page.locator("body").inner_text())

                            # Secondary retention settings load in the DOM but remain on demand.
                            details = page.locator("details.activity-settings-disclosure")
                            self.assertFalse(details.evaluate("el => el.open"),
                                             "Retention settings should start collapsed")
                            expect(details.locator("summary")).to_contain_text(
                                "Retention settings and cleanup consent")
                            expect(page.get_by_role("region", name="Retention settings")).to_be_visible()
                            expect(page.get_by_role("region", name="Transient data retention")).to_be_visible()
                            expect(page.get_by_role(
                                "group", name="Data storage, external transfers, and secret handling")).to_have_count(0)
                            self.assertNotIn(
                                ("GET", "/retention/data-flow"),
                                requests,
                                "data-flow details must not load before explicit action",
                            )
                            summary = details.locator("summary")
                            summary.focus()
                            page.keyboard.press("Enter")
                            self.assertTrue(details.evaluate("el => el.open"),
                                            "retention settings did not open with keyboard Enter")
                            expect(page.get_by_role(
                                "group", name="Data storage, external transfers, and secret handling")).to_be_visible()
                            expect(page.get_by_role("checkbox", name="Enable scheduled cleanup")).to_be_visible()
                            expect(page.get_by_role("button", name="Save retention settings")).to_be_visible()
                            self.assertNotIn(("GET", "/retention/data-flow"), requests)
                            focus_ring = summary.evaluate(
                                "el => { const s = getComputedStyle(el); return [s.outlineStyle, s.outlineWidth]; }")
                            self.assertEqual(focus_ring, ["solid", "3px"])
                            page.get_by_role("button", name="Show data-flow policy").click()
                            expect(page.get_by_role("status", name="Verified data-flow policy")).to_be_visible()
                            self.assertIn(("GET", "/retention/data-flow"), requests)

                            # Displayed failure reasons, redaction, and existing data controls remain.
                            dead = page.get_by_role("region", name="Dead-letter queue")
                            expect(dead).to_contain_text("RETRY_LIMIT_REACHED")
                            expect(dead).to_contain_text("DOCUMENT_GENERATION_FAILED")
                            expect(dead).to_contain_text("Retry unavailable: Document generation requires a current reviewed profile.")
                            retry_buttons = dead.get_by_role("button", name="Retry task")
                            expect(retry_buttons).to_have_count(2)
                            expect(retry_buttons.first).to_be_enabled()
                            expect(retry_buttons.nth(1)).to_be_disabled()
                            expect(dead.get_by_role("button", name="Discard")).to_have_count(2)
                            expect(dead.get_by_role("button", name="Discard").first).to_be_enabled()
                            expect(page.get_by_role("region", name="Recorded operations")).to_contain_text(
                                "The document rendering step did not complete.")
                            expect(page.get_by_role("button", name="Cancel")).to_be_visible()
                            expect(page.get_by_role("button", name="Refresh activity")).to_be_visible()
                            self.assertNotIn("SYNTHETIC_PRIVATE_SECRET", page.locator("body").inner_text())
                            self.assertNotIn("raw_payload", page.locator("body").inner_text())
                            writes = [
                                (method, path) for method, path in requests
                                if method not in {"GET", "HEAD", "OPTIONS"}
                            ]
                            self.assertEqual(writes, [], f"{width}: Activity interactions must not write data")

                            if width <= 780:
                                tables = page.evaluate("""() => {
                                  const read = (label) => {
                                    const wrap = document.querySelector(
                                      `.activity-table-wrap[aria-label="${label}"]`);
                                    if (!wrap) return null;
                                    const table = wrap.querySelector('table');
                                    return {
                                      clientWidth: wrap.clientWidth,
                                      scrollWidth: wrap.scrollWidth,
                                      tableWidth: table ? table.getBoundingClientRect().width : null,
                                      minWidth: table ? getComputedStyle(table).minWidth : null,
                                      overflowX: getComputedStyle(wrap).overflowX,
                                    };
                                  };
                                  return {
                                    search: read("Scrollable search history"),
                                    worker: read("Scrollable worker queue health"),
                                  };
                                }""")
                                self.assertIsNotNone(tables["search"])
                                self.assertGreater(tables["search"]["scrollWidth"], tables["search"]["clientWidth"])
                                self.assertEqual(tables["search"]["minWidth"], "960px")
                                self.assertIsNotNone(tables["worker"])
                                self.assertGreater(tables["worker"]["scrollWidth"], tables["worker"]["clientWidth"])
                                self.assertEqual(tables["worker"]["minWidth"], "620px")

                            self.assertEqual(external, [], f"{width}: external requests observed")
                            self.assertEqual(page_errors, [], f"{width}: page errors observed")
                            context.close()
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "Isolated Activity layout API must stop")


if __name__ == "__main__":
    unittest.main()
