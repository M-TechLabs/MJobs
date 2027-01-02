"""Mounted, read-only proof for reopening an exact saved-search receipt."""
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import threading
from time import monotonic, sleep
import unittest
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.lifecycle import observe_fixture_posting, resolve_lifecycle
from services.discovery.search_history import record_search_history
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source, persist_posting
from services.matching.company_preferences import set_company_preference
from services.tracking.jobs import set_job_disposition
from tests.integration.test_spine import PROFILE
from tests.browser.jobs_ui import open_job_filters


ROOT = Path(__file__).resolve().parents[2]
OWNER, PEER = "reopen-owner", "reopen-peer"
ALPHA, BETA, FOREIGN, REMOVED = " infra ", "infra", "foreign-search", "removed-search"
SEMANTIC = "semantic-platform"
EPOCH = datetime(2026, 10, 8, 12, tzinfo=timezone.utc)


def receipt(store, run_id, owner, search_id, minute, results):
    at = EPOCH + timedelta(minutes=minute)
    scope = {"search_profile_id": search_id} if search_id is not None else {}
    record_search_history(store, {
        "run_id": run_id, "profile_id": owner, **scope, "source": "Synthetic history",
        "query": run_id, "filters": {"remote": "ANY"}, "started_at": at.isoformat(),
        "finished_at": (at + timedelta(seconds=1)).isoformat(), "status": "COMPLETED",
        "results": results, "new_jobs": 1, "duplicates": 0, "errors": [],
    })


def seed(store):
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    source = configure_source(store, "synthetic-reopen", enabled=False)
    for owner in (OWNER, PEER):
        store.save_profile({**PROFILE, "id": owner, "name": owner, "email": f"{owner}@example.test"})
    for key, owner, name, title, hidden, blacklisted in (
        (ALPHA, OWNER, "Alpha receipt search", "Alpha", True, False),
        (BETA, OWNER, "Beta receipt search", "Beta", False, True),
        (FOREIGN, PEER, "Peer receipt search", "Peer", False, False),
        (REMOVED, OWNER, "Removed receipt search", "Removed", False, False),
    ):
        save_search_profile(store, {
            "id": key, "profile_id": owner, "name": name, "enabled": False,
            "job_filters": {"q": "Alpha" if key == ALPHA else "", "title": title, "remote_type": "", "provider": "",
                            **({"job_source_id": source} if key == ALPHA else {}),
                            "sort": "application_priority" if key == ALPHA else "title",
                            "include_dismissed": hidden, "include_blacklisted": blacklisted},
        })
    save_search_profile(store, {
        "id": SEMANTIC, "profile_id": OWNER, "name": "Semantic platform search",
        "enabled": True, "include_titles": ["Platform Operator"],
    })
    with store.engine.begin() as conn:
        conn.execute(m.companies.insert().values(id="fixture-company", name="Fixture Company", domain="example.invalid"))
        conn.execute(m.companies.insert().values(id="fixture-beta", name="Fixture Beta", domain="example.test"))
        for key, title in (
            ("job-z", "Alpha Zeta"), ("job-a", "Alpha Atlas"), ("job-b", "Beta Engineer"),
            ("job-platform", "Platform Operator"),
        ):
            url = f"http://127.0.0.1:1/mock/{key}"
            stamp = EPOCH.isoformat()
            company = "fixture-beta" if key == "job-b" else "fixture-company"
            conn.execute(m.jobs.insert().values(
                id=key, company_id=company, requisition=key, title=title, description="Synthetic role",
                skills=[], location="United States", remote_type="REMOTE_US",
                attributes={"fictional": True, "first_seen_at": stamp, "last_seen_at": stamp,
                            **({"source_id": source} if key in {"job-z", "job-a"} else {})},
            ))
            conn.execute(m.routes.insert().values(id=key, job_id=key, company_id=company,
                         provider="mock-ats", tenant="synthetic", requisition=key, url=url))
            persist_posting(conn, {"id": f"posting-{key}", "job_id": key, "source": "http://127.0.0.1:1/synthetic-postings",
                                  "source_job_id": key, "source_url": url, "application_url": url,
                                  "raw": {"title": title, "location": "United States"}, "fetched_at": stamp})
            observe_fixture_posting(conn, f"posting-{key}")
            resolve_lifecycle(conn, key)
    set_job_disposition(store, OWNER, "job-z", "HIDDEN", "synthetic-hidden-job")
    set_company_preference(store, OWNER, "fixture-beta", "BLACKLISTED", "synthetic-blacklisted-company")
    for key, owner, search, minute, results in (
        ("alpha old", OWNER, ALPHA, 1, 1), ("alpha latest", OWNER, ALPHA, 3, 2),
        ("beta latest", OWNER, BETA, 4, 9), ("removed receipt", OWNER, REMOVED, 5, 0),
        ("peer receipt", PEER, FOREIGN, 6, 7),
        ("semantic receipt", OWNER, SEMANTIC, 7, 1),
    ):
        receipt(store, key, owner, search, minute, results)
    for index in range(47):
        receipt(store, f"legacy receipt {index:02}", OWNER, None, 2, 0)
    with store.engine.begin() as conn:
        conn.execute(m.search_profiles.delete().where(m.search_profiles.c.id == REMOVED))


class SearchHistoryReopenBrowserTests(unittest.TestCase):
    def test_reopens_owned_receipt_with_current_empty_scope_policy(self):
        self.assertTrue((ROOT / "apps/web/dist/index.html").is_file(), "Build apps/web first")
        with tempfile.TemporaryDirectory(prefix="mjobs-history-reopen-") as directory, ExitStack() as resources:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'history.db').as_posix()}")
            resources.callback(store.engine.dispose)
            seed(store)
            with store.engine.connect() as conn:
                saved = conn.execute(select(m.search_profiles).order_by(m.search_profiles.c.id)).all()
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            denied, errors = [], []
            methods = Counter()

            async def read_only(scope, receive, send):
                if scope["type"] == "http":
                    methods[scope["method"]] += 1
                    if scope["method"] != "GET":
                        denied.append((scope["method"], scope["path"]))
                        await send({"type": "http.response.start", "status": 405, "headers": []})
                        await send({"type": "http.response.body", "body": b""})
                        return
                await app(scope, receive, send)

            server = uvicorn.Server(uvicorn.Config(read_only, log_level="error", access_log=False))
            thread = threading.Thread(target=run_owned_browser_server, args=(server,), kwargs={"sockets": [sock]}, daemon=True)
            try:
                thread.start()
                deadline = monotonic() + 10
                while not server.started:
                    self.assertTrue(thread.is_alive() and monotonic() < deadline, "Owned fixture did not start")
                    sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True, args=[
                        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                        "--proxy-server=http://127.0.0.1:1",
                    ])
                    try:
                        context = browser.new_context(service_workers="block")

                        def restrict(route):
                            req = route.request
                            if not req.url.startswith(origin + "/") or req.method != "GET":
                                denied.append((req.method, urlsplit(req.url).path))
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", restrict)
                        page = context.new_page()
                        page.set_default_timeout(8000)
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        self._exercise(page, origin, store)
                        print(f"Mounted Chromium {browser.version}; HTTP {dict(methods)}", flush=True)
                    finally:
                        browser.close()
                self.assertFalse(denied)
                self.assertFalse(errors)
                with store.engine.connect() as conn:
                    self.assertEqual(conn.execute(select(m.search_profiles).order_by(m.search_profiles.c.id)).all(), saved)
                for table in ("applications", "application_attempts", "worker_operations"):
                    self.assertEqual(store.count(table), 0)
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                self.assertFalse(thread.is_alive(), "Owned fixture server did not exit")

    def _exercise(self, page, origin, store):
        page.goto(origin, wait_until="domcontentloaded")
        expect(page.locator(".layout")).to_contain_text("External submission OFF")
        profile = page.get_by_label("Active profile", exact=True)
        profile.select_option(OWNER)
        selected = page.get_by_label("Saved search profile", exact=True)
        selected.select_option(BETA)
        cards = page.locator(".job-list .job-card")
        expect(cards).to_have_count(1)
        expect(cards.first).to_contain_text("Beta Engineer")
        expect(page.get_by_label("Show blacklisted companies", exact=True)).to_be_checked()
        def activity():
            navigate_to_tab(page, "Activity")
        activity()
        history = page.get_by_role("region", name="Search history", exact=True)
        removed = history.get_by_role("row").filter(has_text="removed receipt")
        expect(removed).to_have_count(1)
        expect(removed.get_by_role("button", name="Review jobs", exact=True)).to_have_count(0)
        older = history.get_by_role("row").filter(has_text="alpha old")
        expect(older).to_have_count(0)
        history.get_by_role("button", name="Load older history").click()
        expect(older).to_have_count(1)
        expect(history.get_by_role("row").filter(has_text="peer receipt")).to_have_count(0)

        def matches(response, path):
            parsed = urlsplit(response.url)
            return (parsed.path == path and response.ok
                    and parse_qs(parsed.query).get("search_profile_id") == [ALPHA])

        def reopen(row, first_title):
            with page.expect_response(lambda r: matches(r, "/jobs")) as jobs, \
                    page.expect_response(lambda r: matches(r, f"/profiles/{OWNER}/search-history")) as run:
                row.get_by_role("button", name="Review jobs", exact=True).click()
            query = parse_qs(urlsplit(jobs.value.url).query)
            for field, value in (("profile_id", OWNER), ("title", "Alpha"), ("sort", "application_priority"),
                                 ("include_dismissed", "true"), ("include_blacklisted", "false")):
                self.assertEqual(query[field], [value])
            open_job_filters(page)
            expect(selected).to_have_value(ALPHA)
            expect(page.get_by_label("Sort", exact=True)).to_have_value("application_priority")
            expect(page.get_by_label("Show hidden and not interested", exact=True)).to_be_checked()
            expect(page.get_by_label("Show blacklisted companies", exact=True)).not_to_be_checked()
            slots = jobs.value.json()["jobs"]
            self.assertEqual([job["id"] for job in slots], ["job-a", "job-z"])
            self.assertTrue(all("application_priority_score" in job for job in slots))
            expect(cards.nth(0)).to_contain_text(first_title)
            expect(cards.nth(1)).to_contain_text("Alpha Zeta")
            return run.value.json()

        latest = page.get_by_role("region", name="Latest saved-search run")
        first = reopen(older, "Alpha Atlas")
        self.assertEqual([item["id"] for item in first["items"]], ["alpha latest"])
        expect(latest).to_contain_text("alpha latest")
        receipt(store, "alpha fresh", OWNER, ALPHA, 8, 5)  # Synthetic seed, outside the browser.
        with store.engine.begin() as conn:
            conn.execute(m.jobs.update().where(m.jobs.c.id == "job-a").values(title="Alpha Aurora"))
        activity()
        refreshed = reopen(history.get_by_role("row").filter(has_text="alpha fresh"), "Alpha Aurora")
        self.assertEqual([item["id"] for item in refreshed["items"]], ["alpha fresh"])
        expect(latest).to_contain_text("alpha fresh")
        self.assertTrue(first["next_cursor"])
        statuses = page.evaluate("""async ({owner, peer, alpha, beta, foreign, cursor}) => {
          const get = (profile, scope, c) => fetch('/profiles/' + profile + '/search-history?' +
            new URLSearchParams({search_profile_id: scope, ...(c ? {cursor: c} : {})})).then(r => r.status);
          return Promise.all([get(owner, beta, cursor), get(peer, foreign, cursor),
            get(owner, foreign), get(owner, ' ', ''), get(owner, alpha, cursor)]);
        }""", {"owner": OWNER, "peer": PEER, "alpha": ALPHA, "beta": BETA,
               "foreign": FOREIGN, "cursor": first["next_cursor"]})
        # Current API deliberately returns an empty owned page for a foreign
        # saved-search ID. Historical 404 semantics remain a separate policy hold.
        self.assertEqual(statuses, [422, 422, 200, 422, 200])
        foreign = page.request.get(f"{origin}/profiles/{OWNER}/search-history",
                                   params={"search_profile_id": FOREIGN})
        self.assertEqual(foreign.status, 200)
        self.assertEqual(foreign.json()["profile_id"], OWNER)
        self.assertEqual(foreign.json()["items"], [])
        self.assertIsNone(foreign.json()["next_cursor"])
        with self.subTest("semantic receipt clears previous Jobs overrides"):
            expect(page.get_by_label("Job source", exact=True)).not_to_have_value("")
            activity()
            def semantic_jobs(response):
                parsed = urlsplit(response.url)
                return (parsed.path == "/jobs" and response.ok
                        and parse_qs(parsed.query).get("search_profile_id") == [SEMANTIC])
            with page.expect_response(semantic_jobs) as result:
                history.get_by_role("row").filter(has_text="semantic receipt").get_by_role(
                    "button", name="Review jobs", exact=True).click()
            query = parse_qs(urlsplit(result.value.url).query, keep_blank_values=True)
            self.assertEqual(query["profile_id"], [OWNER])
            for key in ("title", "job_source_id", "include_dismissed"):
                self.assertNotIn(key, query)
            self.assertEqual(query["q"], [""])
            self.assertEqual(query["sort"], ["score"])
            self.assertEqual(query["include_blacklisted"], ["false"])
            open_job_filters(page)
            expect(selected).to_have_value(SEMANTIC)
            expect(page.get_by_label("Job source", exact=True)).to_have_value("")
            expect(cards).to_have_count(1)
            expect(cards.first).to_contain_text("Platform Operator")
            expect(latest).to_contain_text("semantic receipt")
        with self.subTest("obsolete Jobs errors are ignored and current errors are visible"):
            self._assert_jobs_error_scope(page, selected, cards)
        profile.select_option(PEER)
        expect(latest).to_have_count(0)
        activity()
        expect(history.get_by_role("row").filter(has_text="peer receipt")).to_have_count(1)
        expect(history.get_by_role("row").filter(has_text="alpha fresh")).to_have_count(0)

    def _assert_jobs_error_scope(self, page, selected, cards):
        obsolete, current = "Synthetic obsolete Jobs error", "Synthetic current Jobs error"
        captured = []
        fail_current = False

        # Observe response-body consumption, then cross a browser render boundary.
        # No sleep controls when the obsolete request fails.
        page.evaluate("""() => {
          const json = Response.prototype.json;
          Response.prototype.json = async function (...args) {
            const value = await json.apply(this, args);
            if (value?.detail === 'Synthetic obsolete Jobs error') {
              requestAnimationFrame(() => requestAnimationFrame(() => {
                document.documentElement.dataset.obsoleteJobsErrorRead = 'yes';
              }));
            }
            return value;
          };
        }""")

        def jobs_scope(url):
            parsed = urlsplit(url)
            query = parse_qs(parsed.query)
            return query.get("search_profile_id", [None])[0] if (
                parsed.path == "/jobs" and query.get("profile_id") == [OWNER]) else None

        def intercept(route):
            scope = jobs_scope(route.request.url)
            if route.request.method == "GET" and scope == ALPHA and not captured:
                captured.append(route)
            elif route.request.method == "GET" and scope == BETA and fail_current:
                route.fulfill(status=503, json={"detail": current})
            else:
                route.fallback()

        page.route("**/jobs?*", intercept)
        try:
            with page.expect_request(lambda req: jobs_scope(req.url) == ALPHA):
                selected.select_option(ALPHA)
            with page.expect_response(lambda res: jobs_scope(res.url) == BETA and res.ok):
                selected.select_option(BETA)
            expect(selected).to_have_value(BETA)
            expect(cards.first).to_contain_text("Beta Engineer")
            held, = captured
            held.fulfill(status=503, json={"detail": obsolete})
            expect(page.locator("html")).to_have_attribute("data-obsolete-jobs-error-read", "yes")
            expect(page.get_by_text(obsolete, exact=False)).to_have_count(0)
            fail_current = True
            with page.expect_response(lambda res: jobs_scope(res.url) == ALPHA and res.ok):
                selected.select_option(ALPHA)
            with page.expect_response(lambda res: jobs_scope(res.url) == BETA and res.status == 503):
                selected.select_option(BETA)
            expect(page.get_by_role("alert").filter(has_text=current)).to_be_visible()
        finally:
            page.unroute("**/jobs?*", intercept)
