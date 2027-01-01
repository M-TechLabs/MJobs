"""MJ-REQ-224 partial proof through the mounted SPA. No live ATS interaction."""
import json
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from unittest.mock import patch
from urllib.parse import urlsplit

import uvicorn
from playwright.sync_api import expect, sync_playwright

from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence import models as m
from tests.integration import test_application_form_review_flow as base
from workers.tasks import execute_operation


FIXTURES = Path(__file__).parents[1] / "fixtures" / "adapter_351" / "recruitee"
PRIVATE = "PRIVATE_ANSWER_MJ_REQ_122_A06"


@contextmanager
def mounted_fixture():
    flow = base.ApplicationFormReviewFlowTests()
    flow.setUp()
    try:
        with bound_browser_socket() as sock:
            server = uvicorn.Server(uvicorn.Config(flow.client.app, log_level="error", access_log=False))
            thread = Thread(target=run_owned_browser_server, args=(server,), kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = monotonic() + 10
                while not server.started:
                    assert thread.is_alive() and monotonic() < deadline, "Fixture API failed to start"
                    sleep(0.02)
                yield flow, f"http://127.0.0.1:{sock.getsockname()[1]}"
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                assert not thread.is_alive()
    finally:
        flow.tearDown()


def inspect_fixture(flow, operation_id, fixture_url):
    # Simulate only the public GET. Run the admitted operation locally without a queue daemon.
    fetched = []

    class Response:
        url = fixture_url
        headers = {"content-type": "text/html; charset=utf-8"}
        content = (FIXTURES / "custom_question.html").read_bytes()

    class FixtureClient:
        def __init__(self, website, check=None, total_timeout=None):
            assert website == fixture_url
            self.check = check

        def allowed(self, url):
            return url == fixture_url

        def get(self, url):
            assert self.allowed(url)
            self.check()
            fetched.append(url)
            return Response()

        def close(self):
            pass

    with patch.dict("os.environ", {
        "MJOBS_OPERATION_MODE": "FIXTURE",
        "MJOBS_DATABASE_URL": flow.database_url,
        "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
        "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
        "MJOBS_OUTPUT_DIR": str(flow.root / "documents"),
    }), patch("workers.tasks.PublicCompanyClient", FixtureClient):
        result = execute_operation(operation_id)
    assert result["status"] == "COMPLETED", result
    assert fetched == [fixture_url]


def test_recruitee_required_question_stays_blocked_after_local_review_and_reload():
    contract = json.loads((FIXTURES / "expected_reports.json").read_text(encoding="utf-8"))
    with mounted_fixture() as (flow, origin), sync_playwright() as playwright:
        application = flow.store.application(flow.application_id)
        job = flow.store.job(application["job_id"], profile_id="fixture")
        with flow.store.engine.begin() as connection:
            connection.execute(m.routes.update().where(m.routes.c.id == application["route_id"]).values(
                provider="recruitee", tenant="example", requisition="software-engineer",
                url=contract["fixture_route"],
            ))
        before = flow.store.application(flow.application_id)
        identity = {"profile_id": "fixture", "application_id": flow.application_id}
        profile_version = flow.store.profile("fixture")["version"]

        def review_events():
            with flow.store.engine.connect() as connection:
                return connection.execute(m.audit.select().where(
                    m.audit.c.entity_id == flow.application_id,
                    m.audit.c.action == "APPLICATION_FORM_REHEARSAL_REVIEWED",
                )).mappings().all()

        scope = f"{origin}/profiles/fixture/applications/{flow.application_id}"
        reviews = scope + "/form-reviews"
        rehearsal = scope + "/rehearsal"
        writes, blocked, errors = [], [], []

        def local_only(route):
            request = route.request
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                writes.append((request.method, request.url))
            if (not request.url.startswith(origin + "/") or
                    (request.method not in {"GET", "HEAD", "OPTIONS"} and
                     (request.method != "POST" or request.url not in {reviews, rehearsal + "/reviews"}))):
                blocked.append((request.method, urlsplit(request.url).netloc))
                route.abort()
            else:
                route.continue_()

        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context(service_workers="block")
            context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")
            context.route("**/*", local_only)
            page = context.new_page()
            page.set_default_timeout(10000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            review = page.get_by_role("region", name="Application form review", exact=True)
            panel = page.get_by_role("region", name="Local application rehearsal", exact=True)

            def open_details():
                page.get_by_role("navigation", name="Main navigation").get_by_role(
                    "button", name="Applications", exact=False).click()
                page.get_by_role("region", name="Application pipeline").get_by_role(
                    "button", name=job["title"], exact=False).click()

            page.goto(origin, wait_until="domcontentloaded")
            with page.expect_response(scope + "/form-review-capabilities") as capability:
                open_details()
            assert capability.value.status == 200
            caps = capability.value.json()
            assert identity.items() <= caps.items()
            assert caps["provider"] == "recruitee" and caps["review_supported"] is True
            assert caps["read_only"] is True and caps["submission_supported"] is False
            inspect = review.get_by_role("button", name="Inspect form fields (read-only)", exact=True)
            expect(inspect).to_be_enabled()
            assert writes == []
            with page.expect_response(reviews) as admission:
                inspect.click()
            assert admission.value.status == 202
            queued = admission.value.json()
            assert queued["state"] == "QUEUED"
            assert admission.value.request.post_data_json == {"request_id": queued["request_id"]}
            inspect_fixture(flow, queued["operation_id"], contract["fixture_route"])
            fields = review.locator('[aria-label="Inspected form fields"]')
            expect(fields).to_contain_text("Review required")
            expect(fields).to_contain_text("question_1")

            def reload_review():
                page.reload(wait_until="domcontentloaded")
                with page.expect_response(reviews + "/latest") as latest, page.expect_response(rehearsal) as preview:
                    open_details()
                assert latest.value.status == preview.value.status == 200
                assert latest.value.request.method == preview.value.request.method == "GET"
                report = latest.value.json()
                assert report["state"] == "COMPLETED" and report["request_id"] == queued["request_id"]
                assert report["analysis"] == contract["reports"]["custom_question.html"]
                snapshot = preview.value.json()
                assert identity.items() <= snapshot.items()
                assert snapshot["route_id"] == before["route_id"]
                assert snapshot["profile_version"] == profile_version
                assert snapshot["ready"] is False and snapshot["submission_enabled"] is False
                assert "REQUIRED_FIELD_UNRESOLVED" in snapshot["blockers"]
                question, = snapshot["fields"]
                assert question["key"] == "question_1" and question["required"] is True
                assert question["source"] == "UNRESOLVED" and question["value"] is None
                assert question["reason_code"] == "FORM_FIELD_REVIEW_REQUIRED"
                expect(fields).to_contain_text("Review required")
                expect(panel).to_contain_text("External submission is disabled")
                expect(panel).to_contain_text("Why this is unresolved")
                assert PRIVATE not in json.dumps([report, snapshot, page.content()])
                return snapshot

            snapshot = reload_review()
            assert snapshot["latest_review"] is None
            assert review_events() == []
            record = panel.get_by_role("button", name="Record local review receipt")
            expect(record).to_be_disabled()
            panel.get_by_label("I have reviewed these rehearsal values locally").check()
            with page.expect_response(lambda response: (
                response.url == rehearsal + "/reviews" and response.request.method == "POST"
            )) as acknowledgement:
                record.click()
            assert acknowledgement.value.status == 200
            # The SPA consumes only the POST status. Bind its request to the receipt
            # returned by the mounted rehearsal GET after a full reload.
            request = acknowledgement.value.request
            assert request.frame == page.main_frame and request.all_headers()["origin"] == origin
            body = request.post_data_json
            assert set(body) == {"request_id", "fingerprint", "acknowledged"}
            assert isinstance(body["request_id"], str) and body["request_id"]
            assert body["fingerprint"] == snapshot["fingerprint"] and body["acknowledged"] is True
            expect(panel).to_contain_text("Review receipt recorded locally")
            saved = reload_review()
            event, = review_events()
            expected = {**identity, **body, "profile_version": profile_version}
            assert event["payload"] == {**expected, "receipt_version": 1, "route_id": before["route_id"]}
            assert saved["fingerprint"] == snapshot["fingerprint"]
            assert saved["latest_review"] == {**expected, "reviewed_at": event["timestamp"]}
            assert saved["latest_review"]["acknowledged"] is True
            expect(panel).to_contain_text("Review receipt recorded locally")
            expect(record).to_be_disabled()

            # Recruitee has no mounted execution panel. Check the actual API boundary separately.
            expect(page.get_by_role("region", name="Controlled ATS preparation")).to_have_count(0)
            expect(page.get_by_role("button", name="Submit application")).to_have_count(0)
            unsupported = page.request.get(scope + "/controlled-dry-run", max_redirects=0)
            assert unsupported.status == 409
            assert unsupported.json()["detail"]["code"] == "CONTROLLED_DRY_RUN_ROUTE_UNSUPPORTED"

            def execution_records():
                with flow.store.engine.connect() as connection:
                    return {
                        table.name: connection.execute(table.select().order_by(table.c.id)).mappings().all()
                        for table in (m.attempts, m.operations, m.audit)
                    }

            # Direct loopback API probe. A local rehearsal receipt cannot authorize a controlled run.
            runs = scope + "/controlled-dry-run/runs"
            run_id = "recruitee-unsupported-295"
            prior = execution_records()
            denied = page.request.post(runs, data={
                "request_id": run_id, "fingerprint": saved["latest_review"]["fingerprint"],
            }, max_redirects=0)
            assert denied.status == 409
            assert denied.json() == {"detail": {"code": "CONTROLLED_DRY_RUN_ROUTE_UNSUPPORTED"}}
            missing = page.request.get(f"{runs}/{run_id}", max_redirects=0)
            assert missing.status == 404
            assert missing.json() == {"detail": {"code": "CONTROLLED_DRY_RUN_NOT_FOUND"}}
            latest = page.request.get(runs + "/latest", max_redirects=0)
            assert latest.status == 200
            idle = latest.json()
            assert idle["state"] == "IDLE" and idle["receipt"] is None
            assert idle["operation_id"] is None and idle["request_id"] is None
            assert execution_records() == prior
            assert writes == [("POST", reviews), ("POST", rehearsal + "/reviews")]
            assert blocked == errors == []
            assert flow.store.application(flow.application_id) == before
            assert flow.store.count("application_attempts") == 0
        finally:
            browser.close()
