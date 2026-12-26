"""Targeted general Analytics presentation checks for UI/UX item 67.

Uses an isolated temporary SQLite FIXTURE database with sanitized synthetic
analytics, source-attribution and resume-outcome records, a loopback-only
FastAPI app, built apps/web/dist and headless Chromium. Desktop 1440 and mobile
390, light and dark themes, reading order, grouping, keyboard-scroll regions,
truthful labels and overflow are covered. No persistent server, external
request, write, real profile data or outbound action is used.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
from services.tracking.applications import set_application_pipeline_status
from services.tracking.resume_outcomes import (
    record_observed_outcome,
    report_submitted_resume_version,
)
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]
EXPECTED_METRIC_ORDER = [
    "Interview rate", "Rejection rate", "ATS success rate",
    "Confirmations reported by you", "Manual-intervention rate",
    "Jobs discovered", "Applications created", "Average match",
]


def computed_contrast(page, selector: str) -> dict:
    return page.evaluate(
        r"""(selector) => {
          const parse = value => (value.match(/\d+(?:\.\d+)?/g) || []).slice(0, 3).map(Number);
          const luminance = rgb => {
            const channels = rgb.map(value => {
              const channel = value / 255;
              return channel <= 0.03928 ? channel / 12.92 : Math.pow((channel + 0.055) / 1.055, 2.4);
            });
            return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
          };
          const element = document.querySelector(selector);
          if (!element) return null;
          const color = parse(getComputedStyle(element).color);
          let node = element;
          let background = null;
          while (node) {
            const candidate = getComputedStyle(node).backgroundColor;
            const values = (candidate.match(/\d+(?:\.\d+)?/g) || []).map(Number);
            if (values.length >= 3 && (values.length < 4 || values[3] > 0.99)) {
              background = values.slice(0, 3);
              break;
            }
            node = node.parentElement;
          }
          if (!background) background = [255, 255, 255];
          const first = luminance(color);
          const second = luminance(background);
          return {
            color, background,
            ratio: (Math.max(first, second) + 0.05) / (Math.min(first, second) + 0.05),
          };
        }""",
        selector,
    )


def seed_fixture(store: Store) -> None:
    store.save_profile({**copy.deepcopy(PROFILE), "id": "fixture", "name": "Alex Fixture",
                        "email": "alex@example.test"})
    profile_version = store.profile("fixture")["version"]
    now = datetime.now(timezone.utc)
    day = lambda offset: (now - timedelta(days=offset)).isoformat()
    with store.engine.begin() as connection:
        connection.execute(m.companies.insert(), [
            {"id": "fixture-company-1", "name": "Harborlight Systems",
             "domain": "harborlight.example.test", "parent_company_id": None,
             "relationship_type": None},
            {"id": "fixture-company-2", "name": "Fieldnote Studio",
             "domain": "fieldnote.example.test", "parent_company_id": None,
             "relationship_type": None},
        ])
        for source_id, provider, name in (
            ("fixture-source-alpha", "greenhouse", "Harborlight Careers"),
            ("fixture-source-beta", "lever", "Fieldnote Board"),
        ):
            connection.execute(m.job_sources.insert().values(
                id=source_id, provider=provider, tenant="fixture", name=name,
                enabled=True, strategy="API", capabilities={}, poll_interval=3600,
                concurrency=1, request_timeout=5, rate_limit=30, jitter_seconds=0,
                health_status="HEALTHY", jobs_seen=2,
            ))
        connection.execute(m.company_sources.insert(), [
            {"id": "fixture-company-source-1", "company_id": "fixture-company-1",
             "provider": "greenhouse", "tenant": "fixture",
             "endpoint": "https://boards.example.test/harborlight",
             "discovered_automatically": False, "collector_source_id": "fixture-source-alpha"},
            {"id": "fixture-company-source-2", "company_id": "fixture-company-2",
             "provider": "lever", "tenant": "fixture",
             "endpoint": "https://boards.example.test/fieldnote",
             "discovered_automatically": False, "collector_source_id": "fixture-source-beta"},
        ])
        connection.execute(m.source_quality_observations.insert(), [
            {"id": "fixture-quality-1", "configured_source_id": None,
             "company_source_id": "fixture-company-source-1",
             "source_endpoint": "https://boards.example.test/harborlight",
             "observed_at": day(2), "succeeded": True, "available": True,
             "enumerated": 1, "accepted": 1},
            {"id": "fixture-quality-2", "configured_source_id": None,
             "company_source_id": "fixture-company-source-2",
             "source_endpoint": "https://boards.example.test/fieldnote",
             "observed_at": day(3), "succeeded": True, "available": True,
             "enumerated": 1, "accepted": 1},
        ])
        for index, (title, company, salary, score, offset) in enumerate((
                ("Senior Python Engineer", "Harborlight Systems", (82000, 104000), 82.0, 2),
                ("Data Platform Engineer", "Fieldnote Studio", (94000, 118000), 68.0, 3),
        ), start=1):
            occurred = day(offset)
            attributes = {"salary_min": salary[0], "salary_max": salary[1],
                          "salary_currency": "USD", "salary_period": "YEAR"}
            if index == 1:
                attributes["source_resolution"] = {
                    "selected_posting_id": f"fixture-posting-{index}",
                    "authority": "VERIFIED_EMPLOYER",
                }
            connection.execute(m.jobs.insert().values(
                id=f"fixture-job-{index}", company_id=f"fixture-company-{index}",
                requisition=f"fixture-req-{index}", title=title,
                description="Synthetic analytics fixture", skills=[], location="Remote",
                remote_type="REMOTE", attributes=attributes,
            ))
            connection.execute(m.audit.insert().values(
                id=f"fixture-discovery-{index}", entity_id="fixture",
                action="JOB_DISCOVERED", payload={"job_id": f"fixture-job-{index}"},
                timestamp=occurred,
            ))
            connection.execute(m.postings.insert().values(
                id=f"fixture-posting-{index}", job_id=f"fixture-job-{index}",
                source=f"https://boards.example.test/jobs/{index}",
                source_job_id=f"synthetic-{index}",
                source_url="https://boards.example.test/jobs",
                application_url=f"https://boards.example.test/apply/{index}",
                raw={}, fetched_at=occurred,
            ))
            connection.execute(m.posting_snapshots.insert().values(
                id=f"fixture-snapshot-{index}", posting_id=f"fixture-posting-{index}",
                raw={}, sha256=("c" * 63) + str(index), retrieved_at=occurred,
            ))
            connection.execute(m.posting_value_candidates.insert(), [
                {"id": f"fixture-candidate-{index}-a", "posting_id": f"fixture-posting-{index}",
                 "posting_snapshot_id": f"fixture-snapshot-{index}",
                 "company_source_id": "fixture-company-source-1",
                 "quality_observation_id": "fixture-quality-1", "observed_at": occurred,
                 "normalized": {"attributes": {"source_id": "fixture-source-alpha",
                                               "provider": "greenhouse", "tenant": "fixture"}},
                 "application_url": f"https://boards.example.test/apply/{index}"},
                {"id": f"fixture-candidate-{index}-b", "posting_id": f"fixture-posting-{index}",
                 "posting_snapshot_id": f"fixture-snapshot-{index}",
                 "company_source_id": "fixture-company-source-2",
                 "quality_observation_id": "fixture-quality-2",
                 "observed_at": day(offset + 1),
                 "normalized": {"attributes": {"source_id": "fixture-source-beta",
                                               "provider": "lever", "tenant": "fixture"}},
                 "application_url": f"https://boards.example.test/apply/{index}"},
            ])
            connection.execute(m.matches.insert().values(
                id=f"fixture-match-{index}", job_id=f"fixture-job-{index}",
                profile_id="fixture", profile_version=profile_version,
                score=score, missing=[], components={},
            ))
        for index, (state, target) in enumerate((
                ("CONFIRMED", "REAL"), ("REVIEW_REQUIRED", "MOCK"),
        ), start=1):
            occurred = day(index + 1)
            connection.execute(m.routes.insert().values(
                id=f"fixture-route-{index}", job_id=f"fixture-job-{index}",
                company_id=f"fixture-company-{index}", provider="greenhouse",
                tenant="fixture", requisition=f"fixture-req-{index}",
                url=f"https://boards.example.test/apply/{index}",
            ))
            connection.execute(m.applications.insert().values(
                id=f"fixture-app-{index}", job_id=f"fixture-job-{index}",
                route_id=f"fixture-route-{index}", profile_id="fixture",
                profile_version=profile_version, state=state, target=target,
                fact_ids=[], trace=[], document_version=1,
                confirmation={"fixture": True} if state == "CONFIRMED" else None,
                created_at=occurred,
                submitted_at=occurred if state != "REVIEW_REQUIRED" else None,
            ))
            connection.execute(m.attempts.insert().values(
                id=f"fixture-attempt-{index}", application_id=f"fixture-app-{index}",
                state=state, steps=[], started_at=occurred,
            ))
        connection.execute(m.documents.insert().values(
            id="fixture-doc-1", application_id="fixture-app-1", kind="resume",
            version=1, profile_version=profile_version, files={}, fact_ids=[],
            sha256={"txt": "a" * 64}, template="fixture-resume",
            created_at=day(2), generation_model=None, generation_context=None,
        ))
    set_application_pipeline_status(store, "fixture", "fixture-app-1", "INTERVIEW",
                                    "fixture-status-1")
    set_application_pipeline_status(store, "fixture", "fixture-app-2", "REJECTED",
                                    "fixture-status-2")
    report_submitted_resume_version(
        store, "fixture", "fixture-app-1", "fixture-doc-1", day(2),
        "fixture-resume-report-1",
        applied_on=(now - timedelta(days=2)).date().isoformat(),
    )
    record_observed_outcome(store, "fixture", "fixture-app-1", "RESPONSE", day(1),
                            "fixture-outcome-response")


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class AnalyticsPresentation67BrowserTests(unittest.TestCase):
    def test_grouped_reading_order_keyboard_scroll_regions_and_theme_contrast(self):
        unexpected_requests: list[tuple[str, str]] = []
        page_errors: list[str] = []
        with tempfile.TemporaryDirectory(prefix="mjobs-item67-analytics-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'analytics.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            seed_fixture(store)
            app = create_app(store, "http://127.0.0.1:1", root / "outputs",
                             redis_url="redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)

            def local_get_only(route):
                request = route.request
                if urlsplit(request.url).netloc != urlsplit(origin).netloc or request.method != "GET":
                    unexpected_requests.append((request.method, request.url))
                    route.abort()
                else:
                    route.continue_()

            env = {
                "MJOBS_DATABASE_URL": store.url,
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_OUTPUT_DIR": str(root / "outputs"),
            }
            try:
                with patch.dict(os.environ, env):
                    thread.start()
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated analytics browser API did not start")
                        time.sleep(0.02)
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        try:
                            for theme in ("light", "dark"):
                                for viewport in ({"width": 1440, "height": 900},
                                                 {"width": 390, "height": 844}):
                                    width = viewport["width"]
                                    context = browser.new_context(viewport=viewport,
                                                                  color_scheme=theme)
                                    context.add_init_script(
                                        "localStorage.setItem('mjobs-profile', 'fixture');"
                                        f"localStorage.setItem('mjobs-theme', '{theme}');"
                                    )
                                    context.route("**/*", local_get_only)
                                    page = context.new_page()
                                    page.set_default_timeout(10000)
                                    page.on("pageerror", lambda error: page_errors.append(str(error)))
                                    page.goto(origin, wait_until="domcontentloaded")
                                    page.wait_for_function(
                                        "() => document.querySelector('#active-profile')?.value === 'fixture'")
                                    if width <= 780:
                                        page.locator(".mobile-bottom-nav button[aria-expanded]").click()
                                        page.locator(
                                            'button.more-sheet-item[data-navigation-destination="Analytics"]'
                                        ).click()
                                    else:
                                        page.get_by_role("button", name="Analytics", exact=True).click()
                                    analytics = page.get_by_role("region", name="Analytics", exact=True)
                                    expect(analytics).to_be_visible()
                                    expect(page.get_by_role(
                                        "heading", name="Source attribution", exact=True)).to_be_visible()
                                    expect(page.get_by_role(
                                        "heading", name="Resume version outcomes",
                                        exact=True)).to_be_visible()
                                    expect(page.get_by_role(
                                        "heading", name="Discovery speed", exact=True)).to_be_visible()
                                    expect(page.get_by_role("table").last).to_be_visible()

                                    self.assertEqual(
                                        page.evaluate("() => document.documentElement.dataset.theme"),
                                        theme,
                                    )
                                    order = page.evaluate(
                                        """() => ['analytics-outcomes-heading',
                                                    'analytics-activity-heading',
                                                    'analytics-details-heading'].map(id => {
                                          const element = document.getElementById(id);
                                          const box = element.getBoundingClientRect();
                                          return { text: element.textContent.trim(),
                                                   y: box.top + scrollY };
                                        })"""
                                    )
                                    self.assertEqual([row["text"] for row in order],
                                                     ["Outcomes", "Activity and match",
                                                      "Supporting details"])
                                    self.assertLess(order[0]["y"], order[1]["y"])
                                    self.assertLess(order[1]["y"], order[2]["y"])
                                    heading_style = page.evaluate(
                                        """() => {
                                          const style = getComputedStyle(
                                            document.querySelector('.analytics-group-heading'));
                                          return { textTransform: style.textTransform,
                                                   letterSpacing: style.letterSpacing,
                                                   fontSize: style.fontSize };
                                        }"""
                                    )
                                    self.assertEqual(heading_style["textTransform"], "none")
                                    self.assertIn(heading_style["letterSpacing"],
                                                  {"normal", "0px"})
                                    self.assertEqual(heading_style["fontSize"], "16px")
                                    metrics = page.evaluate(
                                        "() => [...document.querySelectorAll('.analytics-summary-item h4')]"
                                        ".map(item => item.textContent.trim())"
                                    )
                                    self.assertEqual(metrics, EXPECTED_METRIC_ORDER)
                                    if width <= 780:
                                        geometry = page.evaluate(
                                            """() => [...document.querySelectorAll('.analytics-summary-item')]
                                              .map(item => {
                                                const box = item.getBoundingClientRect();
                                                return { x: Math.round(box.x),
                                                         width: Math.round(box.width),
                                                         y: Math.round(box.top + scrollY),
                                                         title: item.querySelector('h4').textContent.trim() };
                                              })"""
                                        )
                                        self.assertEqual([item["title"] for item in geometry],
                                                         EXPECTED_METRIC_ORDER)
                                        self.assertEqual(len({item["x"] for item in geometry}), 1)
                                        for item in geometry:
                                            self.assertLessEqual(item["x"] + item["width"], 390)
                                        tops = [item["y"] for item in geometry]
                                        self.assertEqual(tops, sorted(tops))
                                    expect(analytics).to_contain_text("user-reported pipeline outcomes")
                                    expect(analytics).to_contain_text(
                                        "confirmed or unconfirmed submission outcomes")
                                    expect(analytics).to_contain_text("Reports do not affect ATS success.")
                                    expect(analytics).to_contain_text("those associations are not causal")
                                    expect(page.get_by_role(
                                        "region", name="Source attribution analytics",
                                        exact=True)).to_contain_text(
                                        "A saved state does not confirm external submission.")
                                    expect(page.get_by_role(
                                        "region", name="Resume version outcome analytics",
                                        exact=True)).to_contain_text(
                                        "All comparisons are observational")

                                    scroll_regions = page.evaluate(
                                        """() => [...document.querySelectorAll('#analytics .table-scroll')]
                                          .map(table => ({
                                            role: table.getAttribute('role'),
                                            label: table.getAttribute('aria-label'),
                                            tabIndex: table.getAttribute('tabindex'),
                                          }))"""
                                    )
                                    self.assertGreaterEqual(len(scroll_regions), 6)
                                    for region in scroll_regions:
                                        self.assertEqual(region["role"], "region")
                                        self.assertEqual(region["tabIndex"], "0")
                                        self.assertTrue(region["label"])
                                    labels = [region["label"] for region in scroll_regions]
                                    self.assertIn("Scrollable salary table", labels)
                                    self.assertIn("Scrollable job attribution table", labels)
                                    self.assertIn("Scrollable resume version table", labels)
                                    first_scroll = page.locator("#analytics .table-scroll").first
                                    first_scroll.focus()
                                    self.assertEqual(
                                        page.evaluate(
                                            "() => document.activeElement === "
                                            "document.querySelector('#analytics .table-scroll')"),
                                        True,
                                    )
                                    self.assertTrue(page.evaluate(
                                        """() => [...document.querySelectorAll('.analytics-timeline')]
                                          .every(list => Boolean(list.getAttribute('aria-label')))"""
                                    ))
                                    self.assertTrue(page.evaluate(
                                        """() => [...document.querySelectorAll('.analytics-timeline-bar-track')]
                                          .every(bar => bar.getAttribute('aria-hidden') === 'true')"""
                                    ))
                                    for selector in (".analytics-group-heading",
                                                     ".analytics-summary-value",
                                                     ".analytics-summary-item p"):
                                        contrast = computed_contrast(page, selector)
                                        self.assertIsNotNone(contrast, (selector, theme))
                                        self.assertGreaterEqual(
                                            contrast["ratio"], 4.5, (selector, theme, contrast))
                                    overflow = page.evaluate(
                                        "() => ({inner: innerWidth, doc: document.documentElement.scrollWidth})"
                                    )
                                    self.assertFalse(overflow["doc"] > overflow["inner"] + 1, overflow)
                                    context.close()
                        finally:
                            browser.close()
            finally:
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=5)
                if thread.is_alive():
                    self.fail("Isolated analytics browser API did not stop")
                store.engine.dispose()
        self.assertEqual(unexpected_requests, [])
        self.assertEqual(page_errors, [])


if __name__ == "__main__":
    unittest.main()
