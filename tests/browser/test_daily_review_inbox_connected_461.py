"""Mounted browser proof for the profile-scoped daily review inbox (#461)."""
from contextlib import ExitStack
from datetime import datetime, time as datetime_time, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.daily_review_inbox import read_review_decisions
from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.company_feed import import_company_feed_jobs
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
ZONE = "UTC"
NOW = datetime.now(timezone.utc)

_CONTRAST_AND_LAYOUT_SCRIPT = """() => {
  function parseColor(value) {
    const match = value && value.match(/rgba?\\((\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?)(?:,\\s*(\\d+(?:\\.\\d+)?))?\\)/);
    if (!match) return null;
    return [Number(match[1]), Number(match[2]), Number(match[3]), match[4] === undefined ? 1 : Number(match[4])];
  }
  function blend(fg, bg) {
    const a = fg[3] + bg[3] * (1 - fg[3]);
    if (a === 0) return [255, 255, 255, 1];
    return [
      (fg[0] * fg[3] + bg[0] * bg[3] * (1 - fg[3])) / a,
      (fg[1] * fg[3] + bg[1] * bg[3] * (1 - fg[3])) / a,
      (fg[2] * fg[3] + bg[2] * bg[3] * (1 - fg[3])) / a,
      a,
    ];
  }
  function effectiveBg(el) {
    const layers = [];
    for (let cur = el; cur; cur = cur.parentElement) {
      const c = parseColor(getComputedStyle(cur).backgroundColor);
      if (c && c[3] > 0) {
        layers.push(c);
        if (c[3] >= 0.999) break;
      }
    }
    let acc = [255, 255, 255, 1];
    for (let i = layers.length - 1; i >= 0; i--) acc = blend(layers[i], acc);
    return acc;
  }
  function luminance(rgb) {
    const ch = rgb.slice(0, 3).map(v => {
      const s = v / 255;
      return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2];
  }
  function ratio(a, b) {
    const l1 = luminance(a), l2 = luminance(b);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  }
  const region = document.querySelector('section[aria-label="Daily matched jobs inbox"]');
  if (!region) return { error: 'Missing inbox region' };
  const violations = [];
  let checked = 0;
  let minRatio = Infinity;
  const walker = document.createTreeWalker(region, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    if (!node.nodeValue || !node.nodeValue.trim()) continue;
    const el = node.parentElement;
    if (!el) continue;
    const style = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0 ||
        rect.width === 0 || rect.height === 0) continue;
    const fgRaw = parseColor(style.color);
    if (!fgRaw) continue;
    const bg = effectiveBg(el);
    const fg = fgRaw[3] < 1 ? blend(fgRaw, bg) : fgRaw;
    const r = ratio(fg, bg);
    const fontSize = parseFloat(style.fontSize) || 16;
    const fontWeight = parseInt(style.fontWeight, 10) || 400;
    const isLarge = fontSize >= 24 || (fontSize >= 18.66 && fontWeight >= 700);
    const required = isLarge ? 3.0 : 4.5;
    checked += 1;
    if (r < minRatio) minRatio = r;
    if (r < required) {
      violations.push({
        text: node.nodeValue.trim().slice(0, 60),
        tag: el.tagName,
        className: el.className,
        ratio: Number(r.toFixed(2)),
        required,
        fg: style.color,
        bg: `rgb(${Math.round(bg[0])}, ${Math.round(bg[1])}, ${Math.round(bg[2])})`,
        fontSize,
        fontWeight,
      });
    }
  }
  const h1s = [...document.querySelectorAll('h1')].map(el => el.textContent.trim());
  const h2s = [...region.querySelectorAll('h2')].map(el => el.textContent.trim());
  const h3s = [...region.querySelectorAll('h3')].map(el => el.textContent.trim());
  const h4s = [...region.querySelectorAll('h4')].map(el => el.textContent.trim());
  const buttons = [...region.querySelectorAll('button')].map(el => {
    const rect = el.getBoundingClientRect();
    return {
      text: el.textContent.trim(),
      width: Math.round(rect.width),
      height: Math.round(rect.height),
      visible: rect.width > 0 && rect.height > 0,
    };
  });
  const unsafeSubmitButtons = buttons.filter(b => /\\b(submit|apply|send application)\\b/i.test(b.text));
  const links = [...region.querySelectorAll('a')].map(a => ({
    text: a.textContent.trim(),
    href: a.getAttribute('href'),
    rel: a.getAttribute('rel'),
    target: a.getAttribute('target'),
  }));
  const regionRect = region.getBoundingClientRect();
  return {
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
    overflow: document.documentElement.scrollWidth > window.innerWidth,
    inboxRightOverflow: regionRect.right > window.innerWidth + 1,
    checkedTextNodes: checked,
    minContrastRatio: checked ? Number(minRatio.toFixed(2)) : null,
    contrastViolationCount: violations.length,
    contrastViolations: violations,
    h1Count: h1s.length,
    h1s,
    h2s,
    h3s,
    h4s,
    buttons,
    unsafeSubmitButtons,
    links,
    articleCount: region.querySelectorAll('article').length,
    hasFeedbackBanner: Boolean(region.querySelector('.daily-inbox-feedback')),
  };
}"""

_ACTIVE_ARTICLE_SCRIPT = """() => {
  const el = document.activeElement;
  const article = el && el.closest('article');
  return {
    tag: el ? el.tagName : null,
    text: el ? el.textContent.trim() : null,
    article: article ? article.getAttribute('aria-label') : null,
  };
}"""

_FOCUS_STATE_SCRIPT = """() => {
  const el = document.activeElement;
  if (!el) return null;
  const s = getComputedStyle(el);
  return {
    tag: el.tagName,
    id: el.id || '',
    role: el.getAttribute('role') || '',
    className: typeof el.className === 'string' ? el.className : '',
    text: (el.textContent || '').trim().slice(0, 60),
    ariaLabel: el.getAttribute('aria-label') || '',
    outlineStyle: s.outlineStyle,
    outlineWidth: parseFloat(s.outlineWidth) || 0,
    outlineColor: s.outlineColor,
    boxShadow: s.boxShadow,
    focusVisible: el.matches(':focus-visible'),
  };
}"""


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class DailyReviewInboxConnectedBrowserTests(unittest.TestCase):
    def test_profile_scoped_review_decision_persists_after_reload_without_application_effects(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-review-inbox-461-") as directory, ExitStack() as resources:
            root = Path(directory)
            database = root / "daily-review-inbox.sqlite"
            store = Store(f"sqlite:///{database.as_posix()}")
            resources.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other-profile", "name": "Other synthetic profile",
                                "email": "other@example.invalid"})

            profile = store.profile("fixture")
            day = NOW.astimezone(ZoneInfo(ZONE)).date().isoformat()
            reviewed_job_id = "daily-review-synthetic-reviewed-job"
            snoozed_job_id = "daily-review-synthetic-snoozed-job"
            jobs = (
                (reviewed_job_id, "Synthetic Reviewed Systems Engineer", 80,
                 "daily-review-synthetic-reviewed"),
                (snoozed_job_id, "Synthetic Snoozed Systems Engineer", 75,
                 "daily-review-synthetic-snoozed"),
            )
            with store.engine.begin() as connection:
                connection.execute(m.companies.insert(), {
                    "id": "daily-review-synthetic-company", "name": "Synthetic Review Employer",
                    "domain": "example.invalid", "parent_company_id": None,
                    "relationship_type": None,
                })
                for job_id, title, score, prefix in jobs:
                    connection.execute(m.jobs.insert(), {
                        "id": job_id, "company_id": "daily-review-synthetic-company",
                        "requisition": f"{prefix}-requisition",
                        "title": title, "description": "Synthetic role description",
                        "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                        "attributes": {},
                    })
                    connection.execute(m.routes.insert(), {
                        "id": f"{prefix}-route", "job_id": job_id,
                        "company_id": "daily-review-synthetic-company", "provider": "fixture",
                        "tenant": "fixture", "requisition": f"{prefix}-requisition",
                        "url": f"https://jobs.example.invalid/{job_id}",
                    })
                    connection.execute(m.postings.insert(), {
                        "id": f"{prefix}-posting", "job_id": job_id,
                        "source": "Synthetic fixture board",
                        "source_job_id": f"{prefix}-source-job",
                        "source_url": f"https://jobs.example.invalid/{job_id}",
                        "application_url": f"https://jobs.example.invalid/{job_id}",
                        "raw": {"posted_at": day}, "fetched_at": NOW.isoformat(),
                    })
                    connection.execute(m.matches.insert(), {
                        "id": f"{prefix}-match", "job_id": job_id,
                        "profile_id": "fixture", "profile_version": profile["version"],
                        "score": score, "missing": ["salary not provided"],
                        "components": {"matched": ["Python matches approved evidence"]},
                    })
                    connection.execute(m.audit.insert(), {
                        "id": identity("profile-audit", "MATCH_SCORED", "fixture", job_id,
                                        profile["version"]),
                        "entity_id": "fixture", "action": "MATCH_SCORED",
                        "payload": {"job_id": job_id, "profile_version": profile["version"]},
                        "timestamp": NOW.isoformat(),
                    })

            before = self._application_operation_state(store)
            self.assertEqual(before, ([], []))
            next_midnight = self._run_mounted_review_snooze_reload_witness(
                root=root,
                store=store,
                before=before,
                reviewed_job_id=reviewed_job_id,
                reviewed_title="Synthetic Reviewed Systems Engineer",
                snoozed_job_id=snoozed_job_id,
                snoozed_title="Synthetic Snoozed Systems Engineer",
                company_name="Synthetic Review Employer",
                reviewed_texts=(
                    "New match",
                    "Python matches approved evidence",
                    "Synthetic fixture board",
                    "salary not provided",
                ),
            )

            resources.close()

            reopened = Store(f"sqlite:///{database.as_posix()}")
            try:
                decisions = read_review_decisions(reopened, "fixture", [reviewed_job_id, snoozed_job_id])
                self.assertEqual(decisions[reviewed_job_id]["status"], "REVIEWED")
                self.assertEqual(decisions[snoozed_job_id]["status"], "SNOOZED")
                self.assertEqual(datetime.fromisoformat(decisions[snoozed_job_id]["snooze_until"]), next_midnight)
                self.assertEqual(read_review_decisions(reopened, "other-profile",
                                                       [reviewed_job_id, snoozed_job_id]), {})
                self.assertEqual(self._application_operation_state(reopened), before)
            finally:
                reopened.engine.dispose()

    def _run_mounted_review_snooze_reload_witness(
        self, *, root, store, before, reviewed_job_id, reviewed_title,
        snoozed_job_id, snoozed_title, company_name, reviewed_texts,
        snoozed_texts=(),
    ):
        self.assertEqual(before, ([], []))
        with ExitStack() as resources:
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            resources.callback(sock.close)
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(
                target=run_owned_browser_server, args=(server,), kwargs={"sockets": [sock]}, daemon=True,
            )
            def stop_server():
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=10)
                    self.assertFalse(thread.is_alive(), "Isolated daily review inbox API did not stop")

            resources.callback(stop_server)
            external_requests = []
            unexpected_writes = []
            decision_writes = []
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Isolated daily review inbox API did not start")
                time.sleep(0.02)

            with sync_playwright() as playwright, ExitStack() as browser_resources:
                browser = playwright.chromium.launch(headless=True)
                browser_resources.callback(browser.close)
                context = browser.new_context(service_workers="block", timezone_id=ZONE)
                browser_resources.callback(context.close)

                expected_decision_paths = {
                    f"/profiles/fixture/daily-review-inbox/{job_id}/decision"
                    for job_id in (reviewed_job_id, snoozed_job_id)
                }

                def local_only(route):
                    request = route.request
                    if urlsplit(request.url).netloc != urlsplit(origin).netloc:
                        external_requests.append((request.method, request.url))
                        route.abort()
                        return
                    if request.method not in {"GET", "HEAD", "OPTIONS"}:
                        path = urlsplit(request.url).path
                        if request.method != "PUT" or path not in expected_decision_paths:
                            unexpected_writes.append((request.method, path))
                            route.abort()
                            return
                        decision_writes.append((request.method, path))
                    route.continue_()

                context.route("**/*", local_only)
                page = context.new_page()
                page.set_default_timeout(10000)
                page.clock.install(time=NOW)
                page_errors = []
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                page.goto(origin, wait_until="domcontentloaded")
                page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                page.reload(wait_until="domcontentloaded")
                expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                page.get_by_role("button", name="Review Queue", exact=False).click()
                inbox = page.get_by_role("region", name="Daily matched jobs inbox", exact=True)
                reviewed_item = inbox.get_by_role(
                    "article", name=f"{reviewed_title} at {company_name}", exact=True,
                )
                snoozed_item = inbox.get_by_role(
                    "article", name=f"{snoozed_title} at {company_name}", exact=True,
                )
                expect(reviewed_item).to_be_visible()
                for text in reviewed_texts:
                    expect(reviewed_item).to_contain_text(text)
                expect(snoozed_item).to_be_visible()
                for text in snoozed_texts:
                    expect(snoozed_item).to_contain_text(text)
                expect(inbox.get_by_role("article")).to_have_count(2)

                with page.expect_response(lambda response:
                        urlsplit(response.url).path == f"/profiles/fixture/daily-review-inbox/{reviewed_job_id}/decision"
                        and response.request.method == "PUT") as reviewed_response:
                    reviewed_item.get_by_role("button", name="Mark reviewed", exact=True).click()
                self.assertEqual(reviewed_response.value.status, 200, reviewed_response.value.text())
                self.assertEqual(reviewed_response.value.json()["status"], "REVIEWED")
                expect(inbox.get_by_role("article")).to_have_count(1)
                expect(snoozed_item).to_be_visible()
                self.assertEqual(self._application_operation_state(store), before)

                next_midnight = datetime.combine(
                    NOW.date() + timedelta(days=1), datetime_time.min, tzinfo=timezone.utc,
                )
                with page.expect_response(lambda response:
                        urlsplit(response.url).path == f"/profiles/fixture/daily-review-inbox/{snoozed_job_id}/decision"
                        and response.request.method == "PUT") as snoozed_response:
                    snoozed_item.get_by_role("button", name="Snooze", exact=True).click()
                self.assertEqual(snoozed_response.value.status, 200, snoozed_response.value.text())
                snoozed_readback = snoozed_response.value.json()
                self.assertEqual(snoozed_readback["status"], "SNOOZED")
                self.assertEqual(datetime.fromisoformat(snoozed_readback["snooze_until"]), next_midnight)
                expect(inbox.get_by_role("article")).to_have_count(0)
                self.assertEqual(self._application_operation_state(store), before)

                page.reload(wait_until="domcontentloaded")
                page.get_by_role("button", name="Review Queue", exact=False).click()
                persisted_inbox = page.get_by_role("region", name="Daily matched jobs inbox", exact=True)
                expect(persisted_inbox).to_contain_text(
                    "No new matched jobs or review items in this daily window.")
                expect(persisted_inbox.get_by_role("article")).to_have_count(0)

                page.get_by_label("Active profile", exact=True).select_option("other-profile")
                page.get_by_role("button", name="Review Queue", exact=False).click()
                foreign_inbox = page.get_by_role("region", name="Daily matched jobs inbox", exact=True)
                expect(foreign_inbox).to_contain_text(
                    "No new matched jobs or review items in this daily window.")
                expect(foreign_inbox.get_by_role("article")).to_have_count(0)
                self.assertEqual(external_requests, [])
                self.assertEqual(unexpected_writes, [])
                self.assertEqual(decision_writes, [
                    ("PUT", f"/profiles/fixture/daily-review-inbox/{reviewed_job_id}/decision"),
                    ("PUT", f"/profiles/fixture/daily-review-inbox/{snoozed_job_id}/decision"),
                ])
                self.assertEqual(page_errors, [])

            resources.close()
        return next_midnight

    def test_collector_path_review_decision_persists_after_reload_without_duplicate_events(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-review-inbox-collector-461-") as directory, ExitStack() as resources:
            root = Path(directory)
            database = root / "daily-review-inbox.sqlite"
            store = Store(f"sqlite:///{database.as_posix()}")
            resources.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other-profile", "name": "Other synthetic profile",
                                "email": "other@example.invalid"})
            with store.engine.begin() as connection:
                connection.execute(m.companies.insert(), {
                    "id": "collector-company", "name": "Collector Employer",
                    "domain": "example.invalid", "parent_company_id": None,
                    "relationship_type": None,
                })
            source = upsert_company_job_source(
                store, company_id="collector-company", provider="rss",
                tenant_identifier="collector-tenant",
                public_api_url="https://collector.example.invalid/jobs.json",
                collection_strategy="PUBLIC_JSON",
            )
            items = [
                {"id": "collector-job-1", "title": "Python Platform Engineer",
                 "description": "Build Python systems.", "location": "Remote",
                 "url": "/jobs/collector-job-1"},
                {"id": "collector-job-2", "title": "Python Snoozed Platform Engineer",
                 "description": "Build Python systems.", "location": "Remote",
                 "url": "/jobs/collector-job-2"},
            ]
            fixed_event_time = NOW.isoformat()
            imported = []
            with patch("services.discovery.company_feed.now", return_value=fixed_event_time), \
                    patch("services.audit_history.now", return_value=fixed_event_time):
                for _ in range(2):
                    count = import_company_feed_jobs(
                        store, company_id="collector-company", source_id=source["id"],
                        provider="rss", tenant="collector-tenant", endpoint=source["endpoint"],
                        strategy="PUBLIC_JSON", items=items, profile_id="fixture",
                        fetch_available=True,
                    )
                    imported.append(count)
                    self.assertEqual(count, 2)
            self.assertEqual(imported, [2, 2])

            profile = store.profile("fixture")
            with store.engine.connect() as connection:
                job_rows = [dict(row) for row in connection.execute(select(m.jobs).where(
                    m.jobs.c.company_id == "collector-company").order_by(m.jobs.c.title)).mappings()]
                self.assertEqual(len(job_rows), 2)
                by_title = {row["title"]: row["id"] for row in job_rows}
                reviewed_job_id = by_title["Python Platform Engineer"]
                snoozed_job_id = by_title["Python Snoozed Platform Engineer"]
                matches = [dict(row) for row in connection.execute(select(m.matches).where(
                    m.matches.c.profile_id == "fixture")).mappings()]
                self.assertEqual(len(matches), 2)
                self.assertEqual({row["job_id"] for row in matches},
                                 {reviewed_job_id, snoozed_job_id})
                self.assertTrue(all(row["score"] is not None and row["score"] > 0 for row in matches))
                expected_audit_ids = {
                    identity("profile-audit", "MATCH_SCORED", "fixture", job_id, profile["version"])
                    for job_id in (reviewed_job_id, snoozed_job_id)
                }
                audits = [dict(row) for row in connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == "fixture",
                    m.audit.c.action == "MATCH_SCORED",
                )).mappings()]
                self.assertEqual(len(audits), 2)
                self.assertEqual({row["id"] for row in audits}, expected_audit_ids)
                self.assertEqual({row["payload"]["job_id"] for row in audits},
                                 {reviewed_job_id, snoozed_job_id})
                self.assertTrue(all(row["payload"]["profile_version"] == profile["version"]
                                    for row in audits))
                self.assertTrue(all(row["timestamp"] == fixed_event_time for row in audits))
                postings = list(connection.execute(select(m.postings).where(
                    m.postings.c.job_id.in_([reviewed_job_id, snoozed_job_id]))).mappings())
                self.assertEqual(len(postings), 2)
                decisions_before = list(connection.execute(select(m.audit).where(
                    m.audit.c.action == "DAILY_REVIEW_DECISION")).mappings())
                self.assertEqual(decisions_before, [])

            before = self._application_operation_state(store)
            self.assertEqual(before, ([], []))
            next_midnight = self._run_mounted_review_snooze_reload_witness(
                root=root,
                store=store,
                before=before,
                reviewed_job_id=reviewed_job_id,
                reviewed_title="Python Platform Engineer",
                snoozed_job_id=snoozed_job_id,
                snoozed_title="Python Snoozed Platform Engineer",
                company_name="Collector Employer",
                reviewed_texts=("New match", "Python", "company-feed:"),
            )

            resources.close()

            reopened = Store(f"sqlite:///{database.as_posix()}")
            try:
                decisions = read_review_decisions(reopened, "fixture", [reviewed_job_id, snoozed_job_id])
                self.assertEqual(decisions[reviewed_job_id]["status"], "REVIEWED")
                self.assertEqual(decisions[snoozed_job_id]["status"], "SNOOZED")
                self.assertEqual(datetime.fromisoformat(decisions[snoozed_job_id]["snooze_until"]),
                                 next_midnight)
                self.assertEqual(read_review_decisions(reopened, "other-profile",
                                                       [reviewed_job_id, snoozed_job_id]), {})
                self.assertEqual(self._application_operation_state(reopened), before)
                with reopened.engine.connect() as connection:
                    jobs_after = list(connection.execute(select(m.jobs.c.id).where(
                        m.jobs.c.company_id == "collector-company")).mappings())
                    matches_after = list(connection.execute(select(m.matches.c.job_id).where(
                        m.matches.c.profile_id == "fixture")).mappings())
                    audits_after = [dict(row) for row in connection.execute(select(m.audit).where(
                        m.audit.c.entity_id == "fixture",
                        m.audit.c.action == "MATCH_SCORED",
                    )).mappings()]
                    decision_audits = [dict(row) for row in connection.execute(select(m.audit).where(
                        m.audit.c.action == "DAILY_REVIEW_DECISION",
                    )).mappings()]
                    postings_after = list(connection.execute(select(m.postings.c.id).where(
                        m.postings.c.job_id.in_([reviewed_job_id, snoozed_job_id]))).mappings())
                self.assertEqual(len(jobs_after), 2)
                self.assertEqual(len(matches_after), 2)
                self.assertEqual(len(audits_after), 2)
                self.assertEqual({row["id"] for row in audits_after}, expected_audit_ids)
                self.assertEqual(len(decision_audits), 2)
                self.assertEqual({row["entity_id"] for row in decision_audits}, {
                    identity("daily-review-inbox", "fixture", reviewed_job_id),
                    identity("daily-review-inbox", "fixture", snoozed_job_id),
                })
                self.assertEqual({row["payload"]["status"] for row in decision_audits},
                                 {"REVIEWED", "SNOOZED"})
                self.assertEqual(len(postings_after), 2)
            finally:
                reopened.engine.dispose()

    def test_desktop_mobile_wcag_aa_keyboard_and_screenshots(self):
        capture_root = os.environ.get("MJOBS_CAPTURE_SCREENSHOTS_DIR")
        capture_dir = Path(capture_root) if capture_root else None
        if capture_dir is not None:
            capture_dir.mkdir(parents=True, exist_ok=True)
        tz_name = "America/Chicago"
        tz = ZoneInfo(tz_name)
        now = datetime.now(timezone.utc)
        local_now = now.astimezone(tz)
        day = local_now.date().isoformat()
        day_start = datetime.combine(local_now.date(), datetime_time.min, tzinfo=tz).astimezone(timezone.utc)
        elapsed = max(30, int((now - day_start).total_seconds()))
        event_base = day_start + timedelta(seconds=min(60, elapsed // 4))
        match_time = event_base.isoformat()
        prior_match_time = (day_start - timedelta(days=1)).isoformat()
        prior_rev_time = (day_start - timedelta(days=1, hours=1)).isoformat()
        material_rev_time = (event_base + timedelta(seconds=4)).isoformat()
        attention_start = event_base + timedelta(seconds=8)

        profile_id = "morgan-example"
        new_match_job_id = "ui-inbox-new-match-job"
        material_job_id = "ui-inbox-material-change-job"
        attention_job_id = "ui-inbox-attention-job"

        with tempfile.TemporaryDirectory(prefix="mjobs-review-inbox-ui-461-") as directory, ExitStack() as resources:
            root = Path(directory)
            database = root / "daily-review-inbox-ui.sqlite"
            store = Store(f"sqlite:///{database.as_posix()}")
            resources.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile({
                **PROFILE,
                "id": profile_id,
                "name": "Morgan Example",
                "email": "morgan@example.invalid",
            })
            store.save_profile({
                **PROFILE,
                "id": "other-profile",
                "name": "Other Example",
                "email": "other@example.invalid",
            })
            profile = store.profile(profile_id)
            with store.engine.begin() as connection:
                connection.execute(m.companies.insert(), [
                    {"id": "co-northstar", "name": "Northstar Metrics", "domain": "example.invalid",
                     "parent_company_id": None, "relationship_type": None},
                    {"id": "co-cedar", "name": "Cedar Labs", "domain": "example.invalid",
                     "parent_company_id": None, "relationship_type": None},
                    {"id": "co-harbor", "name": "Harborlight Systems", "domain": "example.invalid",
                     "parent_company_id": None, "relationship_type": None},
                ])
                for job_id, company_id, title, score, rationale, missing in (
                    (new_match_job_id, "co-northstar", "Senior Platform Engineer", 86,
                     ["Python and distributed systems match approved profile evidence",
                      "Remote preference matches listing metadata"],
                     ["Compensation band not listed in source posting"]),
                    (material_job_id, "co-cedar", "Staff Reliability Engineer", 81,
                     ["Observability and incident response match approved evidence"],
                     ["On-call rotation cadence unverified"]),
                    (attention_job_id, "co-harbor", "Systems Integration Engineer", 78,
                     ["API integration experience matches approved evidence"],
                     ["Manual CAPTCHA verification recorded on draft attempt"]),
                ):
                    connection.execute(m.jobs.insert(), {
                        "id": job_id, "company_id": company_id,
                        "requisition": f"{job_id}-req", "title": title,
                        "description": f"Synthetic sanitized description for {title}.",
                        "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                        "attributes": {},
                    })
                    connection.execute(m.routes.insert(), {
                        "id": f"{job_id}-route", "job_id": job_id, "company_id": company_id,
                        "provider": "fixture", "tenant": "fixture",
                        "requisition": f"{job_id}-req",
                        "url": f"https://jobs.example.invalid/{job_id}",
                    })
                    connection.execute(m.matches.insert(), {
                        "id": f"{job_id}-match", "job_id": job_id, "profile_id": profile_id,
                        "profile_version": profile["version"], "score": score,
                        "missing": missing, "components": {"matched": rationale},
                    })
                # Two postings for the same canonical job: one with URL, one with null URL.
                connection.execute(m.postings.insert(), [
                    {
                        "id": f"{new_match_job_id}-posting-1", "job_id": new_match_job_id,
                        "source": "Example Career Board",
                        "source_job_id": "ns-101",
                        "source_url": f"https://jobs.example.invalid/{new_match_job_id}",
                        "application_url": f"https://jobs.example.invalid/{new_match_job_id}",
                        "raw": {"posted_at": day}, "fetched_at": match_time,
                    },
                    {
                        "id": f"{new_match_job_id}-posting-2", "job_id": new_match_job_id,
                        "source": "Manual capture",
                        "source_job_id": "ns-101-dup",
                        "source_url": "",
                        "application_url": "",
                        "raw": {"posted_at": day}, "fetched_at": match_time,
                    },
                    {
                        "id": f"{material_job_id}-posting-1", "job_id": material_job_id,
                        "source": "Cedar Careers",
                        "source_job_id": "cl-204",
                        "source_url": f"https://jobs.example.invalid/{material_job_id}",
                        "application_url": f"https://jobs.example.invalid/{material_job_id}",
                        "raw": {"posted_at": day}, "fetched_at": material_rev_time,
                    },
                    {
                        "id": f"{attention_job_id}-posting-1", "job_id": attention_job_id,
                        "source": "Harborlight Careers",
                        "source_job_id": "hl-309",
                        "source_url": f"https://jobs.example.invalid/{attention_job_id}",
                        "application_url": f"https://jobs.example.invalid/{attention_job_id}",
                        "raw": {"posted_at": day}, "fetched_at": match_time,
                    },
                ])
                connection.execute(m.audit.insert(), [
                    {
                        "id": identity("profile-audit", "MATCH_SCORED", profile_id,
                                       new_match_job_id, profile["version"]),
                        "entity_id": profile_id, "action": "MATCH_SCORED",
                        "payload": {"job_id": new_match_job_id, "profile_version": profile["version"]},
                        "timestamp": match_time,
                    },
                    {
                        "id": identity("profile-audit", "MATCH_SCORED", profile_id,
                                       material_job_id, profile["version"]),
                        "entity_id": profile_id, "action": "MATCH_SCORED",
                        "payload": {"job_id": material_job_id, "profile_version": profile["version"]},
                        "timestamp": prior_match_time,
                    },
                    {
                        "id": identity("profile-audit", "MATCH_SCORED", profile_id,
                                       attention_job_id, profile["version"]),
                        "entity_id": profile_id, "action": "MATCH_SCORED",
                        "payload": {"job_id": attention_job_id, "profile_version": profile["version"]},
                        "timestamp": prior_match_time,
                    },
                ])
                connection.execute(m.job_description_revisions.insert(), [
                    {
                        "id": identity("job-description", material_job_id, 1),
                        "job_id": material_job_id, "sequence": 1, "candidate_id": None,
                        "description_hash": "1" * 64, "material_hash": "1" * 64,
                        "description": "Initial synthetic reliability description.",
                        "salary": {}, "location": "Remote", "remote_policy": {},
                        "observed_at": None, "recorded_at": prior_rev_time,
                    },
                    {
                        "id": identity("job-description", material_job_id, 2),
                        "job_id": material_job_id, "sequence": 2, "candidate_id": None,
                        "description_hash": "2" * 64, "material_hash": "2" * 64,
                        "description": "Updated synthetic reliability description with scope change.",
                        "salary": {"min": 150000, "max": 180000, "currency": "USD"},
                        "location": "Remote", "remote_policy": {},
                        "observed_at": None, "recorded_at": material_rev_time,
                    },
                ])
                connection.execute(m.applications.insert(), {
                    "id": "ui-inbox-attention-app", "job_id": attention_job_id,
                    "route_id": f"{attention_job_id}-route", "profile_id": profile_id,
                    "profile_version": profile["version"], "state": "DRAFT",
                    "target": "MOCK", "fact_ids": [], "trace": [],
                    "document_version": 1, "confirmation": None,
                    "created_at": prior_match_time, "submitted_at": None,
                })

            from unittest.mock import patch
            for offset, (next_state, next_step) in enumerate((
                ("PREPARED", "PREPARE"),
                ("QUEUED", "QUEUE"),
                ("STARTED", "START"),
                ("FILLING", "NAVIGATE"),
                ("USER_INTERVENTION_REQUIRED", "CAPTCHA_REQUIRED"),
            )):
                current = store.application("ui-inbox-attention-app")
                occurred_at = attention_start + timedelta(seconds=offset)
                with patch("packages.persistence.store.now", return_value=occurred_at):
                    store.transition("ui-inbox-attention-app", [current["state"]], next_state, next_step)

            before = self._application_operation_state(store)
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            resources.callback(sock.close)
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(
                target=run_owned_browser_server, args=(server,), kwargs={"sockets": [sock]}, daemon=True,
            )

            def stop_server():
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=10)
                    self.assertFalse(thread.is_alive(), "Isolated daily review inbox UI API did not stop")

            resources.callback(stop_server)
            external_requests = []
            unexpected_writes = []
            decision_writes = []
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Isolated daily review inbox UI API did not start")
                time.sleep(0.02)

            audit_report = {"origin": origin, "profile_id": profile_id, "timezone": tz_name,
                            "day": day, "states": {}, "keyboard": {}, "focus_after_decision": {}}
            expected_decision_paths = {
                f"/profiles/{profile_id}/daily-review-inbox/{job_id}/decision"
                for job_id in (new_match_job_id, material_job_id, attention_job_id)
            }

            with sync_playwright() as playwright, ExitStack() as browser_resources:
                browser = playwright.chromium.launch(headless=True)
                browser_resources.callback(browser.close)
                context = browser.new_context(
                    viewport={"width": 1440, "height": 900},
                    service_workers="block",
                    timezone_id=tz_name,
                )
                browser_resources.callback(context.close)

                def local_only(route):
                    request = route.request
                    if urlsplit(request.url).netloc != urlsplit(origin).netloc:
                        external_requests.append((request.method, request.url))
                        route.abort()
                        return
                    if request.method not in {"GET", "HEAD", "OPTIONS"}:
                        path = urlsplit(request.url).path
                        if request.method != "PUT" or path not in expected_decision_paths:
                            unexpected_writes.append((request.method, path))
                            route.abort()
                            return
                        decision_writes.append((request.method, path))
                    route.continue_()

                context.route("**/*", local_only)
                page = context.new_page()
                page.set_default_timeout(10000)
                page.clock.install(time=now)
                page_errors = []
                console_errors = []
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                # The injected 500 below is expected; any other console error still fails the test.
                page.on("console", lambda msg: console_errors.append(msg.text)
                        if msg.type == "error" and not msg.text.startswith("Failed to load resource: the server responded with a status of 500") else None)

                page.goto(origin, wait_until="domcontentloaded")
                page.evaluate(
                    "([pid]) => { localStorage.setItem('mjobs-profile', pid); localStorage.setItem('mjobs-theme', 'light'); }",
                    [profile_id],
                )
                page.reload(wait_until="domcontentloaded")
                expect(page.get_by_label("Active profile", exact=True)).to_have_value(profile_id)
                # Verify skip link is the first Tab stop from document start and focuses #main-content.
                page.keyboard.press("Tab")
                skip_focus = page.evaluate(_FOCUS_STATE_SCRIPT)
                audit_report["keyboard"]["firstTabStop"] = skip_focus
                self.assertEqual(skip_focus["text"], "Skip to main content")
                page.keyboard.press("Enter")
                after_skip = page.evaluate(_FOCUS_STATE_SCRIPT)
                audit_report["keyboard"]["afterSkipEnter"] = after_skip
                self.assertEqual(after_skip["id"], "main-content")

                dismiss_setup = page.get_by_role("button", name="Set up later", exact=True)
                if dismiss_setup.is_visible():
                    dismiss_setup.click()
                page.get_by_role("button", name="Review Queue", exact=False).click()
                inbox = page.get_by_role("region", name="Daily matched jobs inbox", exact=True)
                expect(inbox.get_by_role("article")).to_have_count(3)
                expect(inbox).to_contain_text("3 items")
                expect(inbox).to_contain_text("1 new match, 1 material change, 1 needs attention")
                expect(inbox).to_contain_text("Reviewing this inbox never submits an application.")

                # Verify canonical job deduplication and null source URL safe rendering.
                new_match_article = inbox.get_by_role(
                    "article", name="Senior Platform Engineer at Northstar Metrics", exact=True,
                )
                expect(new_match_article).to_have_count(1)
                expect(new_match_article.get_by_role("link", name="Example Career Board")).to_have_attribute(
                    "rel", "noopener noreferrer",
                )
                expect(new_match_article.get_by_text("Manual capture")).to_be_visible()
                expect(new_match_article.get_by_role("link", name="Manual capture")).to_have_count(0)

                for state_name, width, height, theme in (
                    ("light-desktop", 1440, 900, "light"),
                    ("dark-desktop", 1440, 900, "dark"),
                    ("light-mobile", 390, 844, "light"),
                    ("dark-mobile", 390, 844, "dark"),
                ):
                    with self.subTest(state=state_name):
                        page.set_viewport_size({"width": width, "height": height})
                        page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
                        page.wait_for_timeout(120)
                        metrics = page.evaluate(_CONTRAST_AND_LAYOUT_SCRIPT)
                        audit_report["states"][state_name] = metrics
                        self.assertFalse(metrics["overflow"], f"{state_name} overflow: {metrics}")
                        self.assertFalse(metrics["inboxRightOverflow"], f"{state_name} inbox right overflow: {metrics}")
                        self.assertEqual(metrics["h1Count"], 1, f"{state_name} h1: {metrics['h1s']}")
                        self.assertEqual(metrics["h2s"], ["Daily matched jobs"])
                        self.assertEqual(len(metrics["h3s"]), 3)
                        self.assertEqual(metrics["articleCount"], 3)
                        self.assertEqual(metrics["unsafeSubmitButtons"], [])
                        self.assertEqual(
                            metrics["contrastViolationCount"], 0,
                            f"{state_name} WCAG AA violations: {metrics['contrastViolations']}",
                        )
                        if width <= 780:
                            for btn in metrics["buttons"]:
                                if btn["visible"]:
                                    self.assertGreaterEqual(
                                        btn["height"], 44,
                                        f"{state_name} touch target too small: {btn}",
                                    )
                        if capture_dir is not None:
                            self._scroll_into_view_below_topbar(inbox)
                            page.wait_for_timeout(80)
                            page.screenshot(path=str(capture_dir / f"{state_name}.png"), full_page=False)

                # Reset to light desktop for keyboard navigation and activation checks inside the inbox.
                page.set_viewport_size({"width": 1440, "height": 900})
                page.evaluate("() => { document.documentElement.setAttribute('data-theme', 'light'); }")

                # Verify Tab order and visible focus rings inside the inbox.
                refresh_btn = inbox.get_by_role("button", name="Refresh daily inbox", exact=True)
                refresh_btn.focus()
                expect(refresh_btn).to_be_focused()
                refresh_focus = page.evaluate(_FOCUS_STATE_SCRIPT)
                self.assertTrue(
                    refresh_focus["focusVisible"] or refresh_focus["outlineWidth"] > 0,
                    f"Refresh button missing visible focus: {refresh_focus}",
                )
                page.keyboard.press("Tab")
                reviewed_focus = page.evaluate(_FOCUS_STATE_SCRIPT)
                audit_report["keyboard"]["firstActionButton"] = reviewed_focus
                self.assertEqual(reviewed_focus["text"], "Mark reviewed")
                self.assertTrue(
                    reviewed_focus["focusVisible"] and reviewed_focus["outlineWidth"] > 0,
                    f"Mark reviewed missing visible focus: {reviewed_focus}",
                )
                page.keyboard.press("Tab")
                snooze_focus = page.evaluate(_FOCUS_STATE_SCRIPT)
                self.assertEqual(snooze_focus["text"], "Snooze")
                self.assertTrue(
                    snooze_focus["focusVisible"] and snooze_focus["outlineWidth"] > 0,
                    f"Snooze missing visible focus: {snooze_focus}",
                )
                page.keyboard.press("Tab")
                link_focus = page.evaluate(_FOCUS_STATE_SCRIPT)
                audit_report["keyboard"]["sourceLink"] = link_focus
                self.assertEqual(link_focus["tag"], "A")
                self.assertEqual(link_focus["text"], "Harborlight Careers")
                self.assertTrue(
                    link_focus["focusVisible"] and link_focus["outlineWidth"] > 0,
                    f"Source link missing visible focus: {link_focus}",
                )

                # A rejected save must keep keyboard focus on the acted control and keep the item visible.
                failed_once = {"used": False}
                review_path = f"/profiles/{profile_id}/daily-review-inbox/{new_match_job_id}/decision"

                def reject_first_review_save(route):
                    if not failed_once["used"]:
                        failed_once["used"] = True
                        route.fulfill(status=500, content_type="application/json",
                                      body='{"detail":"Synthetic save failure."}')
                    else:
                        route.fallback()

                page.route(f"**{review_path}", reject_first_review_save)
                new_match_article.get_by_role("button", name="Mark reviewed", exact=True).focus()
                page.keyboard.press("Enter")
                failed_alert = inbox.get_by_role("alert")
                expect(failed_alert).to_contain_text("The review choice could not be saved. Try again.")
                self.assertTrue(failed_once["used"])
                focus_after_failed_save = page.evaluate(_ACTIVE_ARTICLE_SCRIPT)
                self.assertEqual(focus_after_failed_save["tag"], "BUTTON", focus_after_failed_save)
                self.assertEqual(focus_after_failed_save["text"], "Mark reviewed", focus_after_failed_save)
                self.assertEqual(focus_after_failed_save["article"], "Senior Platform Engineer at Northstar Metrics",
                                 focus_after_failed_save)
                expect(inbox.get_by_role("article")).to_have_count(3)
                page.unroute(f"**{review_path}")

                # Activate Mark reviewed with keyboard Enter on the NEW_MATCH item; the retry must succeed.
                new_match_article.get_by_role("button", name="Mark reviewed", exact=True).focus()
                with page.expect_response(lambda response:
                        urlsplit(response.url).path == f"/profiles/{profile_id}/daily-review-inbox/{new_match_job_id}/decision"
                        and response.request.method == "PUT") as review_resp:
                    page.keyboard.press("Enter")
                self.assertEqual(review_resp.value.status, 200, review_resp.value.text())
                feedback = inbox.locator(".daily-inbox-feedback")
                expect(feedback).to_be_visible()
                expect(feedback).to_have_attribute("role", "status")
                expect(feedback).to_have_attribute("aria-live", "polite")
                expect(feedback).to_contain_text("Marked Senior Platform Engineer as reviewed.")
                expect(inbox.get_by_role("article")).to_have_count(2)
                expect(inbox).to_contain_text("2 items")
                expect(inbox).to_contain_text("1 material change, 1 needs attention")
                audit_report["focus_after_decision"]["afterMarkReviewedEnter"] = page.evaluate(_FOCUS_STATE_SCRIPT)
                focus_after_review = page.evaluate(_ACTIVE_ARTICLE_SCRIPT)
                self.assertEqual(focus_after_review["tag"], "BUTTON", focus_after_review)
                self.assertIn(focus_after_review["text"], ("Mark reviewed", "Snooze"), focus_after_review)
                self.assertIsNotNone(focus_after_review["article"], focus_after_review)
                self.assertNotEqual(focus_after_review["article"], "Senior Platform Engineer at Northstar Metrics",
                                    focus_after_review)

                for state_name, theme in (("feedback-light-desktop", "light"), ("feedback-dark-desktop", "dark")):
                    with self.subTest(state=state_name):
                        page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
                        page.wait_for_timeout(120)
                        metrics = page.evaluate(_CONTRAST_AND_LAYOUT_SCRIPT)
                        audit_report["states"][state_name] = metrics
                        self.assertTrue(metrics["hasFeedbackBanner"])
                        self.assertEqual(
                            metrics["contrastViolationCount"], 0,
                            f"{state_name} WCAG AA violations: {metrics['contrastViolations']}",
                        )
                        if capture_dir is not None:
                            self._scroll_into_view_below_topbar(inbox)
                            page.wait_for_timeout(80)
                            page.screenshot(path=str(capture_dir / f"{state_name}.png"), full_page=False)

                # Activate Snooze with keyboard Space on the MATERIAL_CHANGE item.
                page.evaluate("() => document.documentElement.setAttribute('data-theme', 'light')")
                material_article = inbox.get_by_role(
                    "article", name="Staff Reliability Engineer at Cedar Labs", exact=True,
                )
                material_article.get_by_role("button", name="Snooze", exact=True).focus()
                with page.expect_response(lambda response:
                        urlsplit(response.url).path == f"/profiles/{profile_id}/daily-review-inbox/{material_job_id}/decision"
                        and response.request.method == "PUT") as snooze_resp:
                    page.keyboard.press("Space")
                self.assertEqual(snooze_resp.value.status, 200, snooze_resp.value.text())
                expect(feedback).to_contain_text("Snoozed Staff Reliability Engineer until the next local review day.")
                expect(inbox.get_by_role("article")).to_have_count(1)
                expect(inbox).to_contain_text("1 item")
                audit_report["focus_after_decision"]["afterSnoozeSpace"] = page.evaluate(_FOCUS_STATE_SCRIPT)
                focus_after_snooze = page.evaluate(_ACTIVE_ARTICLE_SCRIPT)
                self.assertEqual(focus_after_snooze["tag"], "BUTTON", focus_after_snooze)
                self.assertEqual(focus_after_snooze["text"], "Mark reviewed", focus_after_snooze)
                self.assertEqual(focus_after_snooze["article"], "Systems Integration Engineer at Harborlight Systems",
                                 focus_after_snooze)

                # Reload and confirm persistence of both decisions (only ATTENTION remains).
                page.reload(wait_until="domcontentloaded")
                dismiss_setup = page.get_by_role("button", name="Set up later", exact=True)
                if dismiss_setup.is_visible():
                    dismiss_setup.click()
                page.get_by_role("button", name="Review Queue", exact=False).click()
                reloaded_inbox = page.get_by_role("region", name="Daily matched jobs inbox", exact=True)
                expect(reloaded_inbox.get_by_role("article")).to_have_count(1)
                attention_article = reloaded_inbox.get_by_role(
                    "article", name="Systems Integration Engineer at Harborlight Systems", exact=True,
                )
                expect(attention_article).to_be_visible()

                # Review the final item and verify deterministic empty state survives reload.
                with page.expect_response(lambda response:
                        urlsplit(response.url).path == f"/profiles/{profile_id}/daily-review-inbox/{attention_job_id}/decision"
                        and response.request.method == "PUT") as final_resp:
                    attention_article.get_by_role("button", name="Mark reviewed", exact=True).click()
                self.assertEqual(final_resp.value.status, 200, final_resp.value.text())
                expect(reloaded_inbox).to_contain_text("No new matched jobs or review items in this daily window.")
                expect(reloaded_inbox).to_contain_text("0 items")
                empty_metrics = page.evaluate(_CONTRAST_AND_LAYOUT_SCRIPT)
                audit_report["states"]["empty-light-desktop"] = empty_metrics
                self.assertEqual(
                    empty_metrics["contrastViolationCount"], 0,
                    f"empty-light-desktop WCAG AA violations: {empty_metrics['contrastViolations']}",
                )
                if capture_dir is not None:
                    self._scroll_into_view_below_topbar(reloaded_inbox)
                    page.wait_for_timeout(80)
                    page.screenshot(path=str(capture_dir / "empty-light-desktop.png"), full_page=False)

                page.reload(wait_until="domcontentloaded")
                dismiss_setup = page.get_by_role("button", name="Set up later", exact=True)
                if dismiss_setup.is_visible():
                    dismiss_setup.click()
                page.get_by_role("button", name="Review Queue", exact=False).click()
                empty_reloaded = page.get_by_role("region", name="Daily matched jobs inbox", exact=True)
                expect(empty_reloaded).to_contain_text("No new matched jobs or review items in this daily window.")
                expect(empty_reloaded.get_by_role("article")).to_have_count(0)

                # Foreign profile remains empty.
                page.get_by_label("Active profile", exact=True).select_option("other-profile")
                foreign_inbox = page.get_by_role("region", name="Daily matched jobs inbox", exact=True)
                expect(foreign_inbox).to_contain_text("No new matched jobs or review items in this daily window.")
                expect(foreign_inbox.get_by_role("article")).to_have_count(0)

                audit_report["page_errors"] = page_errors
                audit_report["console_errors"] = console_errors
                audit_report["blocked_external"] = external_requests
                audit_report["unexpected_writes"] = unexpected_writes
                audit_report["decision_writes"] = decision_writes
                if capture_dir is not None:
                    (capture_dir / "audit.json").write_text(
                        json.dumps(audit_report, indent=2) + "\n", encoding="utf-8",
                    )

                self.assertEqual(external_requests, [])
                self.assertEqual(unexpected_writes, [])
                self.assertEqual(page_errors, [])
                self.assertEqual(console_errors, [])
                self.assertEqual(decision_writes, [
                    ("PUT", f"/profiles/{profile_id}/daily-review-inbox/{new_match_job_id}/decision"),
                    ("PUT", f"/profiles/{profile_id}/daily-review-inbox/{material_job_id}/decision"),
                    ("PUT", f"/profiles/{profile_id}/daily-review-inbox/{attention_job_id}/decision"),
                ])

            resources.close()

            reopened = Store(f"sqlite:///{database.as_posix()}")
            try:
                decisions = read_review_decisions(
                    reopened, profile_id, [new_match_job_id, material_job_id, attention_job_id],
                )
                self.assertEqual(decisions[new_match_job_id]["status"], "REVIEWED")
                self.assertEqual(decisions[material_job_id]["status"], "SNOOZED")
                self.assertEqual(decisions[attention_job_id]["status"], "REVIEWED")
                self.assertEqual(self._application_operation_state(reopened), before)
            finally:
                reopened.engine.dispose()

    def test_persisted_daily_batch_cutoff_and_decisions_read_back_across_api_restart(self):
        frozen_at = datetime.combine(NOW.date(), datetime_time(12, 0), tzinfo=timezone.utc)

        class _FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return frozen_at if tz is None else frozen_at.astimezone(tz)

        with tempfile.TemporaryDirectory(prefix="mjobs-review-inbox-restart-461-") as directory:
            root = Path(directory)
            database = root / "daily-review-inbox.sqlite"
            database_url = f"sqlite:///{database.as_posix()}"
            day = frozen_at.date().isoformat()
            reviewed_job_id = "restart-reviewed-job"
            snoozed_job_id = "restart-snoozed-job"
            expected_cutoff_start = datetime.combine(
                frozen_at.date(), datetime_time.min, tzinfo=timezone.utc,
            ).isoformat()
            expected_cutoff_end = frozen_at.isoformat()

            def seed(profile_store):
                profile_store.save_profile(dict(PROFILE))
                profile_store.save_profile({
                    **PROFILE, "id": "other-profile", "name": "Other synthetic profile",
                    "email": "other@example.invalid",
                })
                profile = profile_store.profile("fixture")
                with profile_store.engine.begin() as connection:
                    connection.execute(m.companies.insert(), {
                        "id": "restart-company", "name": "Synthetic Restart Employer",
                        "domain": "example.invalid", "parent_company_id": None,
                        "relationship_type": None,
                    })
                    for job_id, title, score, event_offset in (
                        (reviewed_job_id, "Synthetic Restart Reviewed Role", 80, 120),
                        (snoozed_job_id, "Synthetic Restart Snoozed Role", 75, 60),
                    ):
                        event_at = (frozen_at - timedelta(seconds=event_offset)).isoformat()
                        connection.execute(m.jobs.insert(), {
                            "id": job_id, "company_id": "restart-company",
                            "requisition": f"{job_id}-req", "title": title,
                            "description": "Synthetic restart role description.",
                            "skills": ["Python"], "location": "Remote",
                            "remote_type": "REMOTE", "attributes": {},
                        })
                        connection.execute(m.routes.insert(), {
                            "id": f"{job_id}-route", "job_id": job_id,
                            "company_id": "restart-company", "provider": "fixture",
                            "tenant": "fixture", "requisition": f"{job_id}-req",
                            "url": f"https://jobs.example.invalid/{job_id}",
                        })
                        connection.execute(m.postings.insert(), {
                            "id": f"{job_id}-posting", "job_id": job_id,
                            "source": "Synthetic restart board",
                            "source_job_id": f"{job_id}-source",
                            "source_url": f"https://jobs.example.invalid/{job_id}",
                            "application_url": f"https://jobs.example.invalid/{job_id}",
                            "raw": {"posted_at": day}, "fetched_at": event_at,
                        })
                        connection.execute(m.matches.insert(), {
                            "id": f"{job_id}-match", "job_id": job_id,
                            "profile_id": "fixture", "profile_version": profile["version"],
                            "score": score, "missing": ["salary not provided"],
                            "components": {"matched": ["Python matches approved evidence"]},
                        })
                        connection.execute(m.audit.insert(), {
                            "id": identity("profile-audit", "MATCH_SCORED", "fixture",
                                            job_id, profile["version"]),
                            "entity_id": "fixture", "action": "MATCH_SCORED",
                            "payload": {"job_id": job_id, "profile_version": profile["version"]},
                            "timestamp": event_at,
                        })
                return profile["version"]

            def run_phase(profile_store, *, decide):
                phase_external = []
                phase_unexpected = []
                phase_decisions = []
                expected_decision_paths = {
                    f"/profiles/fixture/daily-review-inbox/{job_id}/decision"
                    for job_id in (reviewed_job_id, snoozed_job_id)
                }
                with ExitStack() as phase_resources:
                    app = create_app(
                        profile_store, "http://127.0.0.1:1", root,
                        "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
                    )
                    sock = bound_browser_socket()
                    phase_resources.callback(sock.close)
                    origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                    server = uvicorn.Server(uvicorn.Config(
                        app, log_level="error", timeout_graceful_shutdown=3,
                    ))
                    thread = threading.Thread(
                        target=run_owned_browser_server, args=(server,),
                        kwargs={"sockets": [sock]}, daemon=True,
                    )

                    def stop_server():
                        server.should_exit = True
                        if thread.ident is not None:
                            thread.join(timeout=10)
                            self.assertFalse(thread.is_alive(), "Isolated daily review inbox API did not stop")

                    phase_resources.callback(stop_server)
                    thread.start()
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated daily review inbox API did not start")
                        time.sleep(0.02)
                    with sync_playwright() as playwright, ExitStack() as browser_resources:
                        browser = playwright.chromium.launch(headless=True)
                        browser_resources.callback(browser.close)
                        context = browser.new_context(service_workers="block", timezone_id=ZONE)
                        browser_resources.callback(context.close)

                        def local_only(route):
                            request = route.request
                            if urlsplit(request.url).netloc != urlsplit(origin).netloc:
                                phase_external.append((request.method, request.url))
                                route.abort()
                                return
                            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                                path = urlsplit(request.url).path
                                if request.method != "PUT" or path not in expected_decision_paths:
                                    phase_unexpected.append((request.method, path))
                                    route.abort()
                                    return
                                phase_decisions.append((request.method, path))
                            route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.set_default_timeout(10000)
                        page.clock.install(time=frozen_at)
                        page_errors = []
                        page.on("pageerror", lambda error: page_errors.append(str(error)))
                        page.goto(origin, wait_until="domcontentloaded")
                        page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                        page.reload(wait_until="domcontentloaded")
                        dismiss_setup = page.get_by_role("button", name="Set up later", exact=True)
                        if dismiss_setup.is_visible():
                            dismiss_setup.click()
                        with page.expect_response(lambda response:
                                urlsplit(response.url).path == "/profiles/fixture/daily-review-inbox"
                                and response.request.method == "GET") as inbox_response:
                            page.get_by_role("button", name="Review Queue", exact=False).click()
                        self.assertEqual(inbox_response.value.status, 200, inbox_response.value.text())
                        batch = inbox_response.value.json()
                        inbox = page.get_by_role("region", name="Daily matched jobs inbox", exact=True)
                        expect(inbox).to_contain_text(f"For {day} · {ZONE}")
                        expect(inbox).to_contain_text(
                            f"Cutoff: {batch['cutoff_start']} to {batch['cutoff_end']}")

                        if decide:
                            expect(inbox.get_by_role("article")).to_have_count(2)
                            reviewed_item = inbox.get_by_role(
                                "article", name="Synthetic Restart Reviewed Role at Synthetic Restart Employer",
                                exact=True,
                            )
                            snoozed_item = inbox.get_by_role(
                                "article", name="Synthetic Restart Snoozed Role at Synthetic Restart Employer",
                                exact=True,
                            )
                            with page.expect_response(lambda response:
                                    urlsplit(response.url).path ==
                                    f"/profiles/fixture/daily-review-inbox/{reviewed_job_id}/decision"
                                    and response.request.method == "PUT") as reviewed_response:
                                reviewed_item.get_by_role("button", name="Mark reviewed", exact=True).click()
                            self.assertEqual(reviewed_response.value.status, 200, reviewed_response.value.text())
                            with page.expect_response(lambda response:
                                    urlsplit(response.url).path ==
                                    f"/profiles/fixture/daily-review-inbox/{snoozed_job_id}/decision"
                                    and response.request.method == "PUT") as snoozed_response:
                                snoozed_item.get_by_role("button", name="Snooze", exact=True).click()
                            self.assertEqual(snoozed_response.value.status, 200, snoozed_response.value.text())
                            self.assertEqual(snoozed_response.value.json()["status"], "SNOOZED")
                            expect(inbox).to_contain_text(
                                "No new matched jobs or review items in this daily window.")
                        else:
                            expect(inbox).to_contain_text(
                                "No new matched jobs or review items in this daily window.")
                            expect(inbox.get_by_role("article")).to_have_count(0)
                            page.get_by_label("Active profile", exact=True).select_option("other-profile")
                            foreign_inbox = page.get_by_role(
                                "region", name="Daily matched jobs inbox", exact=True)
                            expect(foreign_inbox).to_contain_text(
                                "No new matched jobs or review items in this daily window.")
                            expect(foreign_inbox.get_by_role("article")).to_have_count(0)
                        self.assertEqual(phase_external, [])
                        self.assertEqual(phase_unexpected, [])
                        self.assertEqual(page_errors, [])
                return batch, phase_decisions

            with patch("apps.api.daily_review_inbox_routes.datetime", _FrozenDateTime):
                store = Store(database_url)
                try:
                    store.migrate()
                    store.bind_workspace_mode("FIXTURE")
                    profile_version = seed(store)
                    before = self._application_operation_state(store)
                    self.assertEqual(before, ([], []))
                    initial_batch, first_decisions = run_phase(store, decide=True)
                finally:
                    store.engine.dispose()

                self.assertEqual(initial_batch["day"], day)
                self.assertEqual(initial_batch["timezone"], ZONE)
                self.assertEqual(initial_batch["profile_version"], profile_version)
                self.assertEqual(initial_batch["cutoff_start"], expected_cutoff_start)
                self.assertEqual(initial_batch["cutoff_end"], expected_cutoff_end)
                self.assertEqual(
                    {item["job_id"] for item in initial_batch["items"]},
                    {reviewed_job_id, snoozed_job_id},
                )
                self.assertEqual(first_decisions, [
                    ("PUT", f"/profiles/fixture/daily-review-inbox/{reviewed_job_id}/decision"),
                    ("PUT", f"/profiles/fixture/daily-review-inbox/{snoozed_job_id}/decision"),
                ])

                reopened_store = Store(database_url)
                try:
                    self.assertIsNone(reopened_store.assert_workspace_mode("FIXTURE"))
                    self.assertEqual(self._application_operation_state(reopened_store), before)
                    decisions = read_review_decisions(
                        reopened_store, "fixture", [reviewed_job_id, snoozed_job_id],
                    )
                    self.assertEqual(decisions[reviewed_job_id]["status"], "REVIEWED")
                    self.assertEqual(decisions[snoozed_job_id]["status"], "SNOOZED")
                    self.assertEqual(read_review_decisions(
                        reopened_store, "other-profile", [reviewed_job_id, snoozed_job_id]), {},
                    )
                    reopened_batch, reopened_decisions = run_phase(reopened_store, decide=False)
                    self.assertEqual(self._application_operation_state(reopened_store), before)
                finally:
                    reopened_store.engine.dispose()

                self.assertEqual(reopened_batch["day"], initial_batch["day"])
                self.assertEqual(reopened_batch["timezone"], initial_batch["timezone"])
                self.assertEqual(reopened_batch["profile_version"], initial_batch["profile_version"])
                self.assertEqual(reopened_batch["cutoff_start"], initial_batch["cutoff_start"])
                self.assertEqual(reopened_batch["cutoff_end"], initial_batch["cutoff_end"])
                self.assertEqual(reopened_batch["items"], [])
                self.assertFalse(reopened_batch["has_more"])
                self.assertEqual(reopened_decisions, [])

    @staticmethod
    def _scroll_into_view_below_topbar(locator):
        locator.evaluate("""el => {
          const bar = document.querySelector('.app-topbar');
          const barStyle = bar ? getComputedStyle(bar) : null;
          const offset = bar && (barStyle.position === 'sticky' || barStyle.position === 'fixed')
            ? bar.getBoundingClientRect().height + 12 : 12;
          const top = el.getBoundingClientRect().top + window.scrollY - offset;
          window.scrollTo(0, Math.max(0, top));
        }""")

    @staticmethod
    def _application_operation_state(store):
        with store.engine.connect() as connection:
            applications = [tuple(row) for row in connection.execute(
                select(m.applications.c.id, m.applications.c.profile_id,
                       m.applications.c.job_id).order_by(m.applications.c.id))]
            operations = [tuple(row) for row in connection.execute(
                select(m.operations.c.id, m.operations.c.kind, m.operations.c.entity_id)
                .order_by(m.operations.c.id))]
        return applications, operations
