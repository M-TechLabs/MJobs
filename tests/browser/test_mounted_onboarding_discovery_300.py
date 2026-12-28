"""One PERSONAL first-run journey through a match, PDF preparation and read-only review.

Redis heartbeat and RQ transport use the scheduled-pipeline fixture boundary.
Only the Lever inventory response is synthetic in the discovery worker.
"""
import hashlib
import re
import socket
import time
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from threading import Thread
from unittest.mock import Mock
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright
from pypdf import PdfReader
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.scheduler import scheduler_tick
from tests.integration.test_scheduled_continuous_pipeline_156 import consume
from tests.unit.test_lever_source import posting


@contextmanager
def _mounted(browser, url, root, blocked, *, post_path=None, fresh=False, resume_path=None):
    store = Store(url)
    try:
        if fresh:
            store.migrate()
        with bound_browser_socket() as sock:
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, "", root, "redis://127.0.0.1:1/0", operation_mode="PERSONAL")
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
            thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    assert thread.is_alive() and time.monotonic() < deadline
                    time.sleep(0.02)
                with browser.new_context(service_workers="block") as context:
                    # Only the review session may preview and save, once each.
                    review_writes = {
                        ("POST", origin + resume_path + "/preview"),
                        ("PUT", origin + resume_path),
                    } if resume_path else set()

                    def local_only(route):
                        request = route.request
                        path = urlsplit(request.url).path
                        key = (request.method, request.url)
                        if key in review_writes:
                            review_writes.remove(key)
                            return route.continue_()
                        if request.url.startswith(origin + "/") and (
                            request.method == "GET" or
                            (fresh and request.method == "PUT" and path in {
                                "/profiles", "/sources", "/search-profiles",
                            })
                        ):
                            return route.continue_()
                        blocked.append((request.method, path))
                        route.abort()

                    context.route("**/*", local_only)
                    # One automatic refresh on profile save or one exact local
                    # visit receipt when opening the discovered job after restart.
                    if post_path:
                        context.route(origin + post_path, lambda route: (
                            route.continue_() if route.request.method == "POST" else route.fallback()
                        ), times=1)
                    page = context.new_page()
                    page.set_default_timeout(10000)

                    def read(path, **params):
                        response = page.request.get(origin + path, params=params, max_redirects=0)
                        assert response.status == 200, response.status
                        return response.json()

                    assert read("/settings")["external_submission_enabled"] is False
                    page.goto(origin, wait_until="domcontentloaded")
                    yield page, read, store
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                assert not thread.is_alive()
    finally:
        store.engine.dispose()


def _read_pdf(page, path):
    response = page.request.get(urljoin(page.url, path), max_redirects=0)
    assert response.status == 200
    data = response.body()
    [sheet] = PdfReader(BytesIO(data)).pages
    return sheet.extract_text(), hashlib.sha256(data).hexdigest()


def _review_page_fit(page, store, profile, job_id):
    # Page fit uses the approved profile facts, not the workspace layout.
    path = f"/profiles/{profile}/jobs/{job_id}/resume-page-fit-previews"

    def click_post(endpoint, button, body):
        target = urljoin(page.url, endpoint)

        def approved_request(route):
            if route.request.method == "POST" and route.request.post_data_json == body:
                return route.continue_()
            route.fallback()

        page.route(target, approved_request, times=1)
        with page.expect_response(target) as response:
            button.click()
        assert response.value.status == 200, response.value.text()
        result = response.value.json()
        assert (result["profile_id"], result["job_id"]) == (profile, job_id)
        return result

    panel = page.get_by_role("region", name="Resume PDF page fit", exact=True)
    panel.get_by_label("Target PDF pages", exact=True).fill("1")
    preview = click_post(path, panel.get_by_role("button", name="Preview page fit", exact=True),
                         {"target_pdf_pages": 1})
    assert preview["measurement_status"] == "AVAILABLE" and preview["actual_page_count"] == 1
    assert preview["generation_context"]["page_fit"]["omitted_facts"] == []
    scoped = f"{path}/{preview['preview_id']}"
    assert preview["preview_pdf_url"] == scoped + "/resume.pdf"
    text, _ = _read_pdf(page, scoped + "/resume.pdf")
    assert "Avery Example" in text and "Python" in text
    expect(panel).to_contain_text("No approved facts were omitted from this preview.")
    assert store.count("documents") == store.count("applications") == 0
    generate = panel.get_by_role("button", name="Generate reviewed PDF", exact=True)
    consent = panel.get_by_label("I reviewed the measured PDF page-fit preview and omissions", exact=True)
    expect(consent).not_to_be_checked()
    expect(generate).to_be_disabled()
    consent.check()
    expect(generate).to_be_enabled()
    consent.uncheck()
    expect(consent).not_to_be_checked()
    expect(generate).to_be_disabled()
    assert store.count("documents") == store.count("applications") == 0

    consent.check()
    expect(generate).to_be_enabled()
    prepared = click_post(scoped + "/generate", generate, {"reviewed": True})
    assert prepared["preview_id"] == preview["preview_id"]
    assert prepared["status"] == "PREPARED" and prepared["submit"] is False
    expect(page.get_by_role("region", name="Resume application preparation", exact=True)).to_be_visible()
    return prepared["application_id"], text


def _review_prepared_application(page, path, application, title):
    page.get_by_label("Active profile", exact=True).select_option(application["profile_id"])
    nav = page.get_by_role("navigation", name="Main navigation")
    # An absent preflight isn't a saved blocker or proof of readiness. Wait for
    # the queue to read this exact application before checking its empty state.
    with page.expect_response(urljoin(page.url, path)) as detail:
        nav.get_by_role("button", name=re.compile(r"^Review Queue")).click()
    assert detail.value.status == 200
    saved = detail.value.json()
    assert saved["id"] == application["id"] and saved["state"] == "PREPARED"
    assert saved["review_blockers"] == [] and saved["question_preflight"] is None
    queue = page.get_by_role("region", name="Application review queue")
    expect(queue).to_contain_text("Nothing awaiting review")

    nav.get_by_role("button", name=re.compile(r"^Applications")).click()
    pipeline = page.get_by_role("region", name="Application pipeline")
    with page.expect_response(urljoin(page.url, path + "/automation-mode")) as mode:
        pipeline.get_by_role("button", name=title).click()
    assert mode.value.status == 200
    preference = mode.value.json()
    assert (preference["profile_id"], preference["application_id"]) == (application["profile_id"], application["id"])
    assert preference["external_submission_enabled"] is False and preference["mode"] is None
    expect(page.get_by_role("status", name="Application state")).to_have_text("PREPARED")
    expect(page.get_by_role("region", name="ATS question preflight")).to_contain_text(
        "No current structured question preflight is available")
    expect(page.get_by_label("Preferred application mode").locator('option[value="AUTO_SUBMIT"]')).to_be_disabled()
    expect(page.get_by_role("region", name="Durable attempt history")).to_contain_text(
        "No browser attempts have been recorded for this application.")


@pytest.mark.skipif(not (Path(__file__).resolve().parents[2] / "apps/web/dist/index.html").is_file(),
                    reason="Build apps/web before browser acceptance")
def test_onboard_and_reopen_scheduled_job(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'personal.db').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    monkeypatch.setenv("MJOBS_OPERATION_MODE", "PERSONAL")
    monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("MJOBS_REDIS_URL", "redis://127.0.0.1:1/0")
    blocked = []
    connect = socket.socket.connect

    def loopback(sock, address):
        if address[0] != "127.0.0.1":
            blocked.append("nonlocal connection")
            raise AssertionError("Nonlocal connection")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback)
    listing = posting(site="fictional-labs")
    inventory = "https://api.lever.co/v0/postings/fictional-labs?mode=json&skip=0&limit=100"
    requests = []

    def offline(_transport, request):
        requests.append((request.method, str(request.url)))
        assert requests == [("GET", inventory)]
        return httpx.Response(200, json=[listing])

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", offline)
    with sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
        with _mounted(browser, url, tmp_path, blocked, fresh=True, post_path="/matches") as (page, read, workspace):
            assert read("/profiles")["profiles"] == []
            assert read("/sources")["sources"] == []

            def save(button, path):
                with page.expect_response(lambda r: r.request.method == "PUT"
                                          and urlsplit(r.url).path == path) as saved:
                    page.get_by_role("button", name=button, exact=True).click()
                assert saved.value.status == 200, saved.value.status
                return saved.value.json()["id"]

            wizard = page.get_by_role("region", name="First-run setup")
            wizard.get_by_role("button", name="Open profile", exact=True).click()
            page.get_by_label("Full name", exact=True).fill("Avery Example")
            page.get_by_label("Email", exact=True).fill("avery@example.test")
            page.get_by_role("button", name="Add fact", exact=True).click()
            fact = page.locator("fieldset.fact").last
            fact.get_by_role("combobox").select_option("skill")
            fact.get_by_label("Fact text", exact=True).fill("Python")
            fact.get_by_label("Evidence / source", exact=True).fill("Fictional project history")
            fact.get_by_label("I verified this fact", exact=True).check()
            fact.get_by_label("I approve its use in documents", exact=True).check()
            with page.expect_response("**/matches") as refresh:
                profile = save("Save profile", "/profiles")
            assert refresh.value.status == 202
            refresh_id = refresh.value.json()["operation_id"]
            consume(workspace, refresh_id)
            expect(page.get_by_role("status").filter(has_text="Profile saved")).to_be_visible()
            expect(page.get_by_label("Active profile", exact=True)).to_have_value(profile)
            version = read(f"/profiles/{profile}")["version"]
            initial = read(f"/operations/{refresh_id}")
            assert initial["entity_id"] == profile and initial["state"] == "COMPLETED"
            assert initial["params"]["rescore_only"] is True
            assert initial["params"]["profile_version"] == version
            page.get_by_role("button", name="Sources", exact=True).click()
            page.get_by_label("Source provider", exact=True).select_option("lever")
            page.get_by_label("Lever site", exact=True).fill("fictional-labs")
            source = save("Add board", "/sources")
            form = page.locator("form").filter(has=page.get_by_label("Search name", exact=True))
            form.locator("label").filter(has_text="Source").locator("select").select_option(source)
            page.get_by_label("Search name", exact=True).fill("Python roles")
            page.get_by_label("Include titles", exact=True).fill("Python Engineer")
            page.get_by_label("Allow scheduled discovery for this campaign", exact=True).check()
            search = save("Save search", "/search-profiles")
            schedule = page.get_by_role("region", name="Schedule “Python roles”")
            enabled = schedule.get_by_label("Enable scheduled discovery", exact=True)
            expect(enabled).not_to_be_checked()
            enabled.check()
            schedule.get_by_label("Interval (seconds)", exact=True).fill("900")
            assert save("Save schedule", "/search-profiles") == search
            expect(page.get_by_role("button", name="Save schedule", exact=True)).to_have_count(0)
            assert read(f"/profiles/{profile}/search-history")["items"] == []

        assert requests == [] and blocked == []
        store = Store(url)
        try:
            with store.engine.connect() as connection:
                assert connection.execute(select(m.matches.c.id)).first() is None
            tick = scheduler_tick(store, Mock())
            assert tick["scheduled"] == []
            [run] = tick["saved_searches"]["scheduled"]
            assert (run["source_id"], run["search_profile_id"]) == (source, search)
            operation = run["operation_id"]
            consume(store, operation)
            # Observe the worker's committed result before any Jobs UI read.
            with store.engine.connect() as connection:
                match = dict(connection.execute(select(m.matches)).mappings().one())
            assert (match["profile_id"], match["profile_version"]) == (profile, version)
            assert match["score"] == 100
            [skill] = match["components"]["requirements"]
            assert (skill["skill"], skill["evidence_reason"]) == ("Python", "APPROVED_POSITIVE_EVIDENCE")
            assert skill["covered_weight"] == skill["weight"] > 0
        finally:
            store.engine.dispose()

        job_id = match["job_id"]
        visit = f"/profiles/{profile}/jobs/{job_id}/view"
        resume = f"/profiles/{profile}/jobs/{job_id}/resume-workspace"

        def open_job(page, card):
            # The detail pane automatically compares the saved facts to this job.
            alignment = urljoin(page.url, f"/profiles/{profile}/jobs/{job_id}/resume-alignment-preview")

            def allow_alignment(route):
                request = route.request
                if (request.method == "POST"
                        and request.post_data_json["expected_profile_version"] == version):
                    return route.continue_()
                route.fallback()

            page.route(alignment, allow_alignment, times=1)
            with page.expect_response(f"**{visit}") as viewed, page.expect_response(alignment) as aligned:
                card.click()
            assert viewed.value.status == 201
            assert aligned.value.status == 200
            comparison = aligned.value.json()
            assert comparison["read_only"] is True
            assert (comparison["profile_id"], comparison["profile_version"]) == (profile, version)
            assert comparison["job_id"] == job_id

        with _mounted(browser, url, tmp_path, blocked, post_path=visit, resume_path=resume) as (page, read, _):
            reopened = read(f"/profiles/{profile}")
            assert reopened["email"] == "avery@example.test"
            assert reopened["version"] == version
            [approved] = reopened["facts"]
            assert (approved["kind"], approved["text"]) == ("skill", "Python")
            assert approved["verified"] is True and approved["user_approved"] is True
            saved = read(f"/search-profiles/{search}")
            assert saved["profile_id"] == profile and saved["source_ids"] == [source]
            assert saved["criteria"]["scheduler"] == {"enabled": True, "interval_seconds": 900}
            policy = saved["criteria"]["campaign_configuration"]["automation_policy"]
            assert policy["allow_scheduled_discovery"] is True
            assert policy["external_submission_enabled"] is False
            [history] = read(f"/profiles/{profile}/search-history")["items"]
            assert history["id"] == f"{operation}:1"
            assert history["search_profile_id"] == search
            assert (history["status"], history["new_jobs"]) == ("COMPLETED", 1)
            page.get_by_label("Active profile", exact=True).select_option(profile)
            page.get_by_role("button", name=re.compile(r"^Jobs")).click()

            def scoped_jobs(response):
                target = urlsplit(response.url)
                query = parse_qs(target.query)
                return (target.path == "/jobs" and query.get("profile_id") == [profile]
                        and query.get("search_profile_id") == [search])

            with page.expect_response(scoped_jobs) as filtered:
                page.get_by_label("Saved search profile", exact=True).select_option(search)
            assert filtered.value.status == 200
            [job] = filtered.value.json()["jobs"]
            assert job["attributes"]["native_posting_id"] == listing["id"]
            assert job["id"] == job_id and job["match_score"] == match["score"]
            card = page.locator(".job-card").filter(has_text=listing["text"])
            expect(card).to_be_visible()
            with page.expect_response(f"**/jobs/{job_id}?profile_id={profile}") as detail:
                open_job(page, card)
            assert detail.value.status == 200
            assert detail.value.json()["match"] == match
            explanation = page.get_by_role("region", name="Match explanation", exact=True)
            expect(explanation.locator(".big-score")).to_have_text("100/100 — Exceptional Match")
            skills = explanation.get_by_role("list", name="Skill match explanation")
            expect(skills.get_by_role("listitem")).to_contain_text("Python")
            expect(skills.get_by_role("listitem")).to_contain_text("supported by an approved fact")

            editor = page.get_by_role("region", name="Resume workspace", exact=True)
            assert read(resume)["versions"] == []
            with page.expect_response(f"**{resume}/preview") as preview_response:
                editor.get_by_role("button", name="Preview this resume", exact=True).click()
            assert preview_response.value.status == 200
            preview = preview_response.value.json()
            assert preview["read_only"] is True and preview["document_generated"] is False
            assert (preview["profile_id"], preview["profile_version"]) == (profile, version)
            assert preview["job_id"] == job_id
            assert preview["job_fingerprint"] == detail.value.json()["alignment_fingerprint"]
            [source_fact] = preview["source_refs"]["facts"]
            assert source_fact["fact_id"] == approved["fact_id"]
            assert source_fact["profile_version"] == version
            expect(editor.locator("pre")).to_contain_text("Python")
            assert editor.locator("pre").inner_text() == preview["rendered_text"]
            review = editor.get_by_label("I reviewed this resume workspace preview", exact=True)
            save_version = editor.get_by_role("button", name="Save reviewed version", exact=True)
            expect(review).not_to_be_checked()
            expect(save_version).to_be_disabled()
            assert read(resume)["versions"] == []
            review.check()
            with page.expect_response(lambda r: r.request.method == "PUT"
                                      and urlsplit(r.url).path == resume) as saved_response:
                save_version.click()
            assert saved_response.value.status == 200
            assert saved_response.value.request.post_data_json["reviewed"] is True
            result = saved_response.value.json()
            assert result["replayed"] is False
            revision = result["workspace_revision"]
            assert revision["version"] == 1
            for key in ("profile_id", "profile_version", "job_id", "job_fingerprint",
                        "preview_fingerprint", "rendered_text", "source_refs"):
                assert revision[key] == preview[key]
            expect(editor.get_by_text("Version 1", exact=False)).to_be_visible()

        # Reconnect without permission to create another workspace revision.
        with _mounted(browser, url, tmp_path, blocked, post_path=visit) as (page, read, store):
            history = read(resume)
            assert history["current"] == revision and history["versions"] == [revision]
            page.get_by_label("Active profile", exact=True).select_option(profile)
            page.get_by_role("button", name=re.compile(r"^Jobs")).click()
            open_job(page, page.locator(f'.job-card[data-job-id="{job_id}"]'))
            editor = page.get_by_role("region", name="Resume workspace", exact=True)
            expect(editor.get_by_text("Version 1", exact=False)).to_be_visible()
            expect(editor.get_by_role("button", name="Save reviewed version", exact=True)).to_be_disabled()
            assert store.count("resume_workspace_revisions") == 1
            assert store.count("documents") == store.count("applications") == 0
            application_id, reviewed_text = _review_page_fit(page, store, profile, job_id)

        with _mounted(browser, url, tmp_path, blocked) as (page, read, store):
            assert read(resume)["current"] == revision
            path = f"/profiles/{profile}/applications/{application_id}"
            application = read(path)
            assert (application["id"], application["state"]) == (application_id, "PREPARED")
            assert (application["profile_id"], application["profile_version"]) == (profile, version)
            assert application["job_id"] == job_id
            assert application["attempts"] == []
            assert application["submitted_at"] is None and application["confirmation"] is None
            documents = read(path + "/documents")
            [omission] = documents["omitted_documents"]
            assert (omission["kind"], omission["code"]) == ("cover-letter", "COVER_LETTER_COMPANY_UNVERIFIED")
            [document] = documents["documents"]
            assert document["kind"] == "resume" and document["application_id"] == application_id
            assert document["version"] == application["document_version"] == 1
            assert document["profile_version"] == version and document["fact_ids"] == [approved["fact_id"]]
            assert document["generation_context"]["page_fit"]["actual_page_count"] == 1
            text, digest = _read_pdf(page, f"/profiles/{profile}/documents/{document['id']}/pdf")
            assert digest == document["sha256"]["pdf"]
            assert text == reviewed_text
            _review_prepared_application(page, path, application, listing["text"])
            assert read(path) == application
            assert store.count("applications") == store.count("documents") == 1
    assert requests == [("GET", inventory)]
    assert blocked == []
