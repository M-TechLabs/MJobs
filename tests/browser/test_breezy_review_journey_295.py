"""MJ-REQ-224 partial proof through the mounted SPA for Breezy only.

No live ATS interaction or external submission is used. The existing synthetic
Breezy fixture feeds the read-only worker path, while the mounted local
rehearsal proof preserves manual review and durable receipt safeguards.
"""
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
from services.applications.adapters.breezy import BreezyApplicationAdapter
from tests.integration import test_application_form_review_flow as base
from workers.tasks import execute_operation

FIXTURE = Path(__file__).parents[1] / "fixtures" / "breezy_application_form.html"
ROUTE_URL = "https://fixture.breezy.hr/p/012345abcdef-engineer"
PRIVATE_TEXTS = (
    "PRIVATE-BREEZY-EMAIL",
    "PRIVATE-BREEZY-CUSTOM-ANSWER",
    "Why do you want to work here?",
    "Tell us about your experience",
    "Describe your relevant experience",
)
EXPECTED_REPORT = {
    "status": "REVIEW_REQUIRED",
    "reason": "MANUAL_REVIEW_REQUIRED",
    "fields": [
        {
            "id": "email", "name": "email", "type": "email",
            "required": True, "review_reason": "UNKNOWN_QUESTION",
        },
        {
            "id": "phone", "name": "phone", "type": "tel",
            "required": False, "review_reason": "UNKNOWN_QUESTION",
        },
    ],
}
EXPECTED_REHEARSAL_FIELDS = [
    {
        "key": "email", "label": "email", "type": "email", "required": True,
        "value": None, "source": "UNRESOLVED",
        "reason_code": "FORM_FIELD_REVIEW_REQUIRED",
    },
    {
        "key": "phone", "label": "phone", "type": "tel", "required": False,
        "value": None, "source": "UNRESOLVED",
        "reason_code": "FORM_FIELD_REVIEW_REQUIRED",
    },
]


@contextmanager
def mounted_breezy_fixture():
    flow = base.ApplicationFormReviewFlowTests()
    flow.setUp()
    try:
        application = flow.store.application(flow.application_id)
        job = flow.store.job(application["job_id"], profile_id="fixture")
        with flow.store.engine.begin() as connection:
            connection.execute(m.routes.update().where(
                m.routes.c.id == application["route_id"],
            ).values(
                provider="breezy", tenant="fixture", requisition="012345abcdef",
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
                        "Breezy fixture API failed to start"
                    )
                    sleep(0.02)
                yield flow, f"http://127.0.0.1:{sock.getsockname()[1]}", job
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                assert not thread.is_alive(), "Breezy fixture API must stop"
    finally:
        flow.tearDown()


def execute_breezy_review(flow, operation_id):
    fetched = []
    public_url = ROUTE_URL

    class Response:
        def __init__(self):
            self.url = public_url
            self.headers = {"content-type": "text/html; charset=utf-8"}
            self.content = FIXTURE.read_bytes()

    class FixtureClient:
        def __init__(self, website, check=None, total_timeout=None):
            assert website == public_url
            self.check = check

        def allowed(self, url):
            return url == public_url

        def get(self, url):
            assert self.allowed(url)
            if self.check is not None:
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
    assert fetched == [public_url]


def test_breezy_mounted_review_rehearsal_receipt_and_unsupported_controlled_run():
    with mounted_breezy_fixture() as (flow, origin, job):
        application = flow.store.application(flow.application_id)
        profile_version = flow.store.profile("fixture")["version"]
        identity = {"profile_id": "fixture", "application_id": flow.application_id}
        scope = f"{origin}/profiles/fixture/applications/{flow.application_id}"
        reviews = scope + "/form-reviews"
        rehearsal = scope + "/rehearsal"
        rehearsal_reviews = rehearsal + "/reviews"

        def audit_events(action):
            with flow.store.engine.connect() as connection:
                return [dict(row) for row in connection.execute(
                    m.audit.select().where(
                        m.audit.c.entity_id == flow.application_id,
                        m.audit.c.action == action,
                    ).order_by(m.audit.c.id)
                ).mappings()]

        def execution_records():
            with flow.store.engine.connect() as connection:
                return {
                    table.name: [dict(row) for row in connection.execute(
                        table.select().order_by(table.c.id)
                    ).mappings()]
                    for table in (m.attempts, m.operations, m.audit)
                }

        writes, blocked, errors = [], [], []

        def local_only(route):
            request = route.request
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                writes.append((request.method, request.url))
            if (not request.url.startswith(origin + "/")
                    or (request.method not in {"GET", "HEAD", "OPTIONS"}
                        and (request.method != "POST"
                             or request.url not in {reviews, rehearsal_reviews}))):
                blocked.append((request.method, urlsplit(request.url).netloc))
                route.abort()
            else:
                route.continue_()

        analyze = BreezyApplicationAdapter.analyze_form
        analyzed_routes = []

        def analyze_and_record(adapter, html, *, route_url):
            analyzed_routes.append(route_url)
            return analyze(adapter, html, route_url=route_url)

        with patch.object(
            BreezyApplicationAdapter, "analyze_form", autospec=True,
            side_effect=analyze_and_record,
        ) as selected, sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(service_workers="block")
                context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")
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
                with page.expect_response(scope + "/form-review-capabilities") as capability:
                    open_details()
                assert capability.value.status == 200
                assert capability.value.json() == {
                    "schema_version": 1,
                    "profile_id": "fixture",
                    "application_id": flow.application_id,
                    "provider": "breezy",
                    "review_supported": True,
                    "read_only": True,
                    "submission_supported": False,
                }

                inspect = review.get_by_role(
                    "button", name="Inspect form fields (read-only)", exact=True,
                )
                expect(inspect).to_be_enabled()
                assert writes == []
                assert audit_events("APPLICATION_FORM_REVIEW") == []
                with page.expect_response(reviews) as admission:
                    inspect.click()
                assert admission.value.status == 202
                queued = admission.value.json()
                assert queued["state"] == "QUEUED"
                assert admission.value.request.post_data_json == {
                    "request_id": queued["request_id"],
                }

                execute_breezy_review(flow, queued["operation_id"])

                fields = review.locator('[aria-label="Inspected form fields"]')
                expect(fields.get_by_role("listitem")).to_have_count(2)
                expect(fields).to_contain_text("email")
                expect(fields).to_contain_text("phone")
                expect(fields).to_contain_text("Review required")
                assert analyzed_routes == [ROUTE_URL]
                selected.assert_called_once()

                def reload_details():
                    page.reload(wait_until="domcontentloaded")
                    with page.expect_response(reviews + "/latest") as latest, \
                            page.expect_response(rehearsal) as preview:
                        open_details()
                    assert latest.value.status == preview.value.status == 200
                    assert latest.value.request.method == preview.value.request.method == "GET"
                    return latest.value.json(), preview.value.json()

                report, snapshot = reload_details()
                assert report["state"] == "COMPLETED"
                assert report["request_id"] == queued["request_id"]
                assert report["analysis"] == EXPECTED_REPORT
                assert identity.items() <= snapshot.items()
                assert snapshot["route_id"] == application["route_id"]
                assert snapshot["profile_version"] == profile_version
                assert snapshot["ready"] is False
                assert snapshot["submission_enabled"] is False
                assert snapshot["latest_review"] is None
                assert snapshot["blockers"] == [
                    "MANUAL_REVIEW_REQUIRED",
                    "FORM_FIELD_REVIEW_REQUIRED",
                    "REQUIRED_FIELD_UNRESOLVED",
                ]
                assert snapshot["fields"] == EXPECTED_REHEARSAL_FIELDS
                expect(fields).to_contain_text("email")
                expect(fields).to_contain_text("phone")
                expect(panel).to_contain_text("External submission is disabled")
                expect(panel).to_contain_text("Why this is unresolved")
                expect(panel).to_contain_text(
                    "Some fields still need review before this rehearsal is resolved.",
                )
                expect(panel.get_by_label("email rehearsal value", exact=True)).to_have_text(
                    "No value populated",
                )
                expect(panel.get_by_label("phone rehearsal value", exact=True)).to_have_text(
                    "No value populated",
                )
                record = panel.get_by_role(
                    "button", name="Record local review receipt", exact=True,
                )
                expect(record).to_be_disabled()
                for private_text in PRIVATE_TEXTS:
                    assert private_text not in page.content()
                    assert private_text not in repr((report, snapshot))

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
                expect(panel).to_contain_text("Review receipt recorded locally")

                review_audits = audit_events("APPLICATION_FORM_REVIEW")
                receipt_audits = audit_events("APPLICATION_FORM_REHEARSAL_REVIEWED")
                assert len(review_audits) == 1
                assert review_audits[0]["payload"]["analysis"] == EXPECTED_REPORT
                assert len(receipt_audits) == 1
                expected_receipt_payload = {
                    **identity,
                    **body,
                    "receipt_version": 1,
                    "profile_version": profile_version,
                    "route_id": application["route_id"],
                }
                assert receipt_audits[0]["payload"] == expected_receipt_payload

                flow.store.engine.dispose()
                reopened = Store(flow.database_url)
                try:
                    with reopened.engine.connect() as connection:
                        operations = [dict(row) for row in connection.execute(
                            m.operations.select().where(
                                m.operations.c.kind == "APPLICATION_FORM_REVIEW",
                                m.operations.c.entity_id == flow.application_id,
                            )
                        ).mappings()]
                        reopened_reviews = [dict(row) for row in connection.execute(
                            m.audit.select().where(
                                m.audit.c.entity_id == flow.application_id,
                                m.audit.c.action == "APPLICATION_FORM_REVIEW",
                            )
                        ).mappings()]
                        reopened_receipts = [dict(row) for row in connection.execute(
                            m.audit.select().where(
                                m.audit.c.entity_id == flow.application_id,
                                m.audit.c.action == "APPLICATION_FORM_REHEARSAL_REVIEWED",
                            )
                        ).mappings()]
                        attempts = connection.execute(m.attempts.select()).all()
                    assert len(operations) == 1
                    assert operations[0]["state"] == "COMPLETED"
                    assert [row["payload"]["analysis"] for row in reopened_reviews] == [
                        EXPECTED_REPORT,
                    ]
                    assert [row["payload"] for row in reopened_receipts] == [
                        expected_receipt_payload,
                    ]
                    assert attempts == []
                finally:
                    reopened.engine.dispose()

                report, snapshot = reload_details()
                assert report["analysis"] == EXPECTED_REPORT
                assert snapshot["fingerprint"] == body["fingerprint"]
                assert snapshot["latest_review"] == {
                    "profile_id": "fixture",
                    "application_id": flow.application_id,
                    "request_id": body["request_id"],
                    "fingerprint": body["fingerprint"],
                    "profile_version": profile_version,
                    "reviewed_at": receipt_audits[0]["timestamp"],
                    "acknowledged": True,
                }
                expect(panel).to_contain_text("Review receipt recorded locally")
                expect(record).to_be_disabled()
                for private_text in PRIVATE_TEXTS:
                    assert private_text not in page.content()

                expect(page.get_by_role(
                    "region", name="Controlled ATS preparation",
                )).to_have_count(0)
                expect(page.get_by_role(
                    "button", name="Submit application",
                )).to_have_count(0)
                unsupported = page.request.get(scope + "/controlled-dry-run", max_redirects=0)
                assert unsupported.status == 409
                assert unsupported.json()["detail"]["code"] == (
                    "CONTROLLED_DRY_RUN_ROUTE_UNSUPPORTED"
                )

                runs = scope + "/controlled-dry-run/runs"
                run_id = "breezy-unsupported-295"
                prior = execution_records()
                denied = page.request.post(runs, data={
                    "request_id": run_id,
                    "fingerprint": snapshot["latest_review"]["fingerprint"],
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
                idle = latest.json()
                assert idle["state"] == "IDLE" and idle["receipt"] is None
                assert idle["operation_id"] is None and idle["request_id"] is None
                assert execution_records() == prior
                assert writes == [
                    ("POST", reviews),
                    ("POST", rehearsal_reviews),
                ]
                assert blocked == errors == []
                assert flow.store.application(flow.application_id) == application
                assert flow.store.count("application_attempts") == 0
                context.close()
            finally:
                browser.close()
