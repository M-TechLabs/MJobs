"""MJ-REQ-224 partial proof for Ashby through the mounted SPA.

Rows 62/63 stay PARTIAL. This uses only the existing synthetic Ashby form
fixture and an owned loopback API; it does not contact a live ATS, alter
production behavior, or submit anything.
"""
import json
import re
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
from packages.persistence.store import Store
from services.applications.adapters.ashby import AshbyApplicationAdapter
from tests.integration import test_application_form_review_flow as base
from workers.tasks import execute_operation

FIXTURE = Path(__file__).parents[1] / "fixtures" / "ashby_adapter" / "ashby_custom_question.html"
ROUTE_URL = "https://jobs.ashbyhq.com/fixture/engineering-123"
PRIVATE_TEXTS = ("PRIVATE_ANSWER", "Why do you want to work here?")
EXPECTED_ANALYSIS = {
    "status": "REVIEW_REQUIRED",
    "reason": "FORM_REQUIRES_HUMAN_REVIEW",
    "fields": [{
        "id": "custom_q", "name": "custom_q", "type": "textarea",
        "required": True, "review_reason": "UNKNOWN_QUESTION",
    }],
}
EXPECTED_REPORT = {
    "request_id": None,
    "state": "COMPLETED",
    "error_code": None,
    "analysis": EXPECTED_ANALYSIS,
    "source_precedence": "SOURCE_DATA_AVAILABLE",
    "ocr": None,
}
EXPECTED_REHEARSAL_FIELDS = [{
    "key": "custom_q", "label": "custom_q", "type": "textarea",
    "required": True, "value": None, "source": "UNRESOLVED",
    "reason_code": "FORM_FIELD_REVIEW_REQUIRED",
}]
EXPECTED_BLOCKERS = [
    "FORM_REQUIRES_HUMAN_REVIEW",
    "FORM_FIELD_REVIEW_REQUIRED",
    "REQUIRED_FIELD_UNRESOLVED",
]


@contextmanager
def mounted_ashby_fixture():
    flow = base.ApplicationFormReviewFlowTests()
    flow.setUp()
    try:
        application = flow.store.application(flow.application_id)
        with flow.store.engine.begin() as connection:
            connection.execute(m.routes.update().where(
                m.routes.c.id == application["route_id"],
            ).values(
                provider="ashby", tenant="fixture", requisition="engineering-123",
                url=ROUTE_URL,
            ))
        with bound_browser_socket() as sock:
            server = uvicorn.Server(uvicorn.Config(
                flow.client.app, log_level="error", access_log=False,
            ))
            thread = Thread(
                target=run_owned_browser_server, args=(server,),
                kwargs={"sockets": [sock]}, daemon=True,
            )
            thread.start()
            try:
                deadline = monotonic() + 10
                while not server.started:
                    assert thread.is_alive() and monotonic() < deadline, (
                        "Ashby fixture API failed to start"
                    )
                    sleep(0.02)
                job = flow.store.job(application["job_id"], profile_id="fixture")
                yield flow, f"http://127.0.0.1:{sock.getsockname()[1]}", job
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                assert not thread.is_alive(), "Ashby fixture API must stop"
    finally:
        flow.tearDown()


def execute_ashby_review(flow, operation_id):
    fetched = []
    markup = FIXTURE.read_bytes()

    class Response:
        def __init__(self):
            self.url = ROUTE_URL
            self.headers = {"content-type": "text/html; charset=utf-8"}
            self.content = markup

    class FixtureClient:
        def __init__(self, website, check=None, total_timeout=None):
            assert website == ROUTE_URL
            self.check = check

        def allowed(self, url):
            return url == ROUTE_URL

        def get(self, url):
            assert self.allowed(url)
            if self.check is not None:
                self.check()
            fetched.append(url)
            return Response()

        def close(self):
            pass

    analyze = AshbyApplicationAdapter.analyze_form
    analyzed = []

    def analyze_and_record(adapter, html, *, route_url):
        analyzed.append((route_url, html))
        return analyze(adapter, html, route_url=route_url)

    with patch.dict("os.environ", {
        "MJOBS_OPERATION_MODE": "FIXTURE",
        "MJOBS_DATABASE_URL": flow.database_url,
        "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
        "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
        "MJOBS_OUTPUT_DIR": str(flow.root / "documents"),
    }), patch("workers.tasks.PublicCompanyClient", FixtureClient), patch.object(
        AshbyApplicationAdapter, "analyze_form", autospec=True,
        side_effect=analyze_and_record,
    ) as selected:
        result = execute_operation(operation_id)
    assert result["status"] == "COMPLETED", result
    assert fetched == [ROUTE_URL]
    assert analyzed == [(ROUTE_URL, markup)]
    selected.assert_called_once()


def test_ashby_mounted_form_review_rehearsal_receipt_and_durable_readback():
    assert b"PRIVATE_ANSWER" in FIXTURE.read_bytes()
    assert b"Why do you want to work here?" in FIXTURE.read_bytes()
    with mounted_ashby_fixture() as (flow, origin, job):
        application = flow.store.application(flow.application_id)
        profile_version = flow.store.profile("fixture")["version"]
        before = flow.store.application(flow.application_id)
        identity = {"profile_id": "fixture", "application_id": flow.application_id}
        scope = f"{origin}/profiles/fixture/applications/{flow.application_id}"
        reviews = scope + "/form-reviews"
        rehearsal = scope + "/rehearsal"
        rehearsal_reviews = rehearsal + "/reviews"
        controlled = scope + "/controlled-dry-run"

        def audit_events(action):
            with flow.store.engine.connect() as connection:
                return [dict(row) for row in connection.execute(
                    m.audit.select().where(
                        m.audit.c.entity_id == flow.application_id,
                        m.audit.c.action == action,
                    ).order_by(m.audit.c.id)
                ).mappings()]

        def durable_state():
            with flow.store.engine.connect() as connection:
                return {
                    "application": dict(connection.execute(
                        m.applications.select().where(
                            m.applications.c.id == flow.application_id,
                        )
                    ).mappings().one()),
                    "attempts": [dict(row) for row in connection.execute(
                        m.attempts.select().order_by(m.attempts.c.id)
                    ).mappings()],
                    "operations": [dict(row) for row in connection.execute(
                        m.operations.select().order_by(m.operations.c.id)
                    ).mappings()],
                    "audits": [dict(row) for row in connection.execute(
                        m.audit.select().order_by(m.audit.c.id)
                    ).mappings()],
                }

        writes, blocked, errors = [], [], []

        def local_only(route):
            request = route.request
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                writes.append((request.method, request.url))
            if (not request.url.startswith(origin + "/") or
                    (request.method not in {"GET", "HEAD", "OPTIONS"} and
                     (request.method != "POST" or
                      request.url not in {reviews, rehearsal_reviews}))):
                blocked.append((request.method, urlsplit(request.url).netloc))
                route.abort()
            else:
                route.continue_()

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(service_workers="block")
                context.add_init_script(
                    "localStorage.setItem('mjobs-profile', 'fixture')",
                )
                context.route("**/*", local_only)
                page = context.new_page()
                page.set_default_timeout(10000)
                page.on("pageerror", lambda error: errors.append(str(error)))
                review = page.get_by_role(
                    "region", name="Application form review", exact=True,
                )
                panel = page.get_by_role(
                    "region", name="Local application rehearsal", exact=True,
                )

                def open_details():
                    page.get_by_role("navigation", name="Main navigation").get_by_role(
                        "button", name="Applications", exact=False,
                    ).click()
                    page.get_by_role(
                        "region", name="Application pipeline",
                    ).get_by_role("button", name=job["title"], exact=False).click()

                page.goto(origin, wait_until="domcontentloaded")
                with page.expect_response(
                    scope + "/form-review-capabilities",
                ) as capability:
                    open_details()
                assert capability.value.status == 200
                assert capability.value.json() == {
                    "schema_version": 1,
                    "profile_id": "fixture",
                    "application_id": flow.application_id,
                    "provider": "ashby",
                    "review_supported": True,
                    "read_only": True,
                    "submission_supported": False,
                }
                expect(page.get_by_role(
                    "region", name="Application review", exact=True,
                )).to_contain_text("ashby · fixture")
                inspect = review.get_by_role(
                    "button", name="Inspect form fields (read-only)", exact=True,
                )
                expect(inspect).to_be_enabled()
                assert writes == []
                assert audit_events("APPLICATION_FORM_REVIEW") == []
                assert audit_events("APPLICATION_FORM_REHEARSAL_REVIEWED") == []

                with page.expect_response(reviews) as admission:
                    inspect.click()
                assert admission.value.status == 202
                queued = admission.value.json()
                assert queued["state"] == "QUEUED"
                assert admission.value.request.post_data_json == {
                    "request_id": queued["request_id"],
                }
                operation_id = queued["operation_id"]

                with flow.store.engine.connect() as connection:
                    operation = dict(connection.execute(
                        m.operations.select().where(
                            m.operations.c.id == operation_id,
                        )
                    ).mappings().one())
                assert operation["kind"] == "APPLICATION_FORM_REVIEW"
                assert operation["entity_id"] == flow.application_id
                assert operation["params"]["provider"] == "ashby"
                assert operation["params"]["route_url"] == ROUTE_URL
                assert operation["params"]["request_id"] == queued["request_id"]
                assert re.fullmatch(r"[0-9a-f]{64}", operation["params"]["input_fingerprint"])

                execute_ashby_review(flow, operation_id)

                fields = review.locator('[aria-label="Inspected form fields"]')
                expect(fields.get_by_role("listitem")).to_have_count(1)
                expect(fields).to_contain_text("custom_q")
                expect(fields).to_contain_text("textarea")
                expect(fields).to_contain_text("Required")
                expect(fields).to_contain_text("Review required")

                def reload_details(latest_rehearsal):
                    page.reload(wait_until="domcontentloaded")
                    with page.expect_response(reviews + "/latest") as latest, \
                            page.expect_response(rehearsal) as preview:
                        open_details()
                    assert latest.value.status == preview.value.status == 200
                    assert latest.value.request.method == preview.value.request.method == "GET"
                    report = latest.value.json()
                    snapshot = preview.value.json()
                    assert report == {**EXPECTED_REPORT, "request_id": queued["request_id"]}
                    assert re.fullmatch(r"[0-9a-f]{64}", snapshot["fingerprint"])
                    assert snapshot == {
                        **identity,
                        "profile_version": profile_version,
                        "route_id": application["route_id"],
                        "fingerprint": snapshot["fingerprint"],
                        "fields": EXPECTED_REHEARSAL_FIELDS,
                        "blockers": EXPECTED_BLOCKERS,
                        "ready": False,
                        "submission_enabled": False,
                        "latest_review": latest_rehearsal,
                    }
                    return report, snapshot

                report, snapshot = reload_details(None)
                expect(page.get_by_role(
                    "region", name="Application review", exact=True,
                )).to_contain_text("ashby · fixture")
                expect(fields).to_contain_text("custom_q")
                expect(fields).to_contain_text("Review required")
                expect(review).to_contain_text(
                    "Source data available (DOM, accessibility, or form metadata)",
                )
                expect(panel).to_contain_text("External submission is disabled")
                expect(panel).to_contain_text(
                    "Some fields still need review before this rehearsal is resolved.",
                )
                expect(panel).to_contain_text("The form needs manual review.")
                expect(panel).to_contain_text(
                    "One or more form fields need manual review.",
                )
                expect(panel).to_contain_text(
                    "One or more required fields do not have a verified value.",
                )
                expect(panel.get_by_label(
                    "custom_q rehearsal value", exact=True,
                )).to_have_text("No value populated")
                expect(panel).to_contain_text("Why this is unresolved")
                expect(panel).to_contain_text(
                    "The inspected form metadata requires manual review.",
                )
                record = panel.get_by_role(
                    "button", name="Record local review receipt", exact=True,
                )
                expect(record).to_be_disabled()
                for private_text in PRIVATE_TEXTS:
                    assert private_text not in page.content()
                    assert private_text not in json.dumps((report, snapshot))

                panel.get_by_label(
                    "I have reviewed these rehearsal values locally", exact=True,
                ).check()
                expect(record).to_be_enabled()
                with page.expect_response(lambda response: (
                    response.url == rehearsal_reviews
                    and response.request.method == "POST"
                )) as acknowledgement:
                    record.click()
                assert acknowledgement.value.status == 200
                request = acknowledgement.value.request
                assert request.frame == page.main_frame
                assert request.all_headers()["origin"] == origin
                body = request.post_data_json
                assert set(body) == {"request_id", "fingerprint", "acknowledged"}
                assert isinstance(body["request_id"], str) and body["request_id"]
                assert body["fingerprint"] == snapshot["fingerprint"]
                assert body["acknowledged"] is True
                # The SPA consumes the acknowledgement and immediately reloads the
                # durable rehearsal; bind its exact POST to the persisted audit row.
                expect(panel).to_contain_text("Review receipt recorded locally")

                review_audits = audit_events("APPLICATION_FORM_REVIEW")
                receipt_audits = audit_events("APPLICATION_FORM_REHEARSAL_REVIEWED")
                assert len(review_audits) == 1
                review_audit = review_audits[0]["payload"]
                assert set(review_audit) == {
                    "operation_id", "request_id", "input_fingerprint", "profile_id",
                    "route_id", "provider", "analysis", "source_precedence", "ocr",
                }
                assert review_audit["operation_id"] == operation_id
                assert review_audit["request_id"] == queued["request_id"]
                assert review_audit["input_fingerprint"] == operation["params"]["input_fingerprint"]
                assert review_audit["profile_id"] == "fixture"
                assert review_audit["route_id"] == application["route_id"]
                assert review_audit["provider"] == "ashby"
                assert review_audit["analysis"] == EXPECTED_ANALYSIS
                assert review_audit["source_precedence"] == "SOURCE_DATA_AVAILABLE"
                assert review_audit["ocr"] is None
                assert len(receipt_audits) == 1
                expected_receipt_payload = {
                    **identity,
                    **body,
                    "receipt_version": 1,
                    "profile_version": profile_version,
                    "route_id": application["route_id"],
                }
                assert receipt_audits[0]["payload"] == expected_receipt_payload

                for private_text in PRIVATE_TEXTS:
                    assert private_text not in json.dumps((review_audit, receipt_audits))
                    assert private_text not in page.content()

                durable_before_reopen = durable_state()
                flow.store.engine.dispose()
                reopened = Store(flow.database_url)
                try:
                    with reopened.engine.connect() as connection:
                        reopened_state = {
                            "application": dict(connection.execute(
                                m.applications.select().where(
                                    m.applications.c.id == flow.application_id,
                                )
                            ).mappings().one()),
                            "attempts": [dict(row) for row in connection.execute(
                                m.attempts.select().order_by(m.attempts.c.id)
                            ).mappings()],
                            "operations": [dict(row) for row in connection.execute(
                                m.operations.select().order_by(m.operations.c.id)
                            ).mappings()],
                            "audits": [dict(row) for row in connection.execute(
                                m.audit.select().order_by(m.audit.c.id)
                            ).mappings()],
                        }
                    assert reopened_state == durable_before_reopen
                    assert reopened_state["attempts"] == []
                    assert [row["kind"] for row in reopened_state["operations"]] == [
                        "APPLICATION_FORM_REVIEW",
                    ]
                    assert reopened_state["operations"][0]["state"] == "COMPLETED"
                finally:
                    reopened.engine.dispose()

                expected_latest_review = {
                    **identity,
                    **body,
                    "profile_version": profile_version,
                    "reviewed_at": receipt_audits[0]["timestamp"],
                }
                report, saved = reload_details(expected_latest_review)
                assert saved["fingerprint"] == body["fingerprint"]
                assert saved["latest_review"] == expected_latest_review
                expect(panel).to_contain_text("Review receipt recorded locally")
                expect(record).to_be_disabled()
                expect(fields).to_contain_text("custom_q")
                expect(fields).to_contain_text("Review required")
                for private_text in PRIVATE_TEXTS:
                    assert private_text not in page.content()
                    assert private_text not in json.dumps((report, saved))

                # Ashby has no mounted controlled-fixture stage; do not fabricate one.
                expect(page.get_by_role(
                    "region", name="Controlled ATS preparation",
                )).to_have_count(0)
                expect(page.get_by_role(
                    "button", name="Submit application",
                )).to_have_count(0)
                writes_before_probe = list(writes)
                state_before_probe = durable_state()
                unsupported = page.request.get(controlled, max_redirects=0)
                assert unsupported.status == 409
                assert unsupported.json() == {
                    "detail": {"code": "CONTROLLED_DRY_RUN_ROUTE_UNSUPPORTED"},
                }
                runs = controlled + "/runs"
                run_id = "ashby-unsupported-295"
                denied = page.request.post(runs, data={
                    "request_id": run_id,
                    "fingerprint": saved["latest_review"]["fingerprint"],
                }, max_redirects=0)
                assert denied.status == 409
                assert denied.json() == {
                    "detail": {"code": "CONTROLLED_DRY_RUN_ROUTE_UNSUPPORTED"},
                }
                missing = page.request.get(f"{runs}/{run_id}", max_redirects=0)
                assert missing.status == 404
                assert missing.json() == {
                    "detail": {"code": "CONTROLLED_DRY_RUN_NOT_FOUND"},
                }
                latest = page.request.get(runs + "/latest", max_redirects=0)
                assert latest.status == 200
                assert latest.json() == {
                    "operation_id": None, "request_id": None, "state": "IDLE",
                    "receipt": None, "cancel_requested": False, "retry_of": None,
                    "error_code": None,
                }
                assert durable_state() == state_before_probe
                assert writes == writes_before_probe == [
                    ("POST", reviews), ("POST", rehearsal_reviews),
                ]
                assert blocked == []
                assert errors == []
                assert flow.store.application(flow.application_id) == before
                assert flow.store.count("application_attempts") == 0
            finally:
                browser.close()
