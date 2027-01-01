"""Mounted Workable review and rehearsal readback (Refs #295, stays open).

Only the currently supported production SPA/API path for a Workable route is
exercised: read-only saved-page form review and the local application rehearsal
receipt. The worker receives synthetic Workable fixture HTML from an owned
fake public client, while the built app is mounted on a bounded loopback
socket and every browser request outside that origin is aborted. External
submission stays OFF. This rehearsal check does not prove all seven adapter
stages or MJ-REQ-224 acceptance, and #295 rows 62/63 remain PARTIAL.
"""
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from unittest.mock import patch
from urllib.parse import urlsplit

import uvicorn
from playwright.sync_api import expect, sync_playwright

from fixtures.browser_ports import (
    bound_browser_socket,
    run_owned_browser_server,
)
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import form_review_providers
from tests.integration import test_application_form_review_flow as base
from workers.tasks import execute_operation

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures" / "workable_application_form.html"
)
ROUTE_URL = "https://apply.workable.com/fixture/j/workable12345"
PRIVATE_TEXTS = (
    "PRIVATE-DECOY-WORKABLE-NAME",
    "private-workable@example.invalid",
    "PRIVATE-DECOY-WORKABLE-ANSWER",
    "PRIVATE-DECOY-WORKABLE-GENDER",
    "Why do you want to join this synthetic team?",
)
EXPECTED_ANALYSIS = {
    "status": "REVIEW_REQUIRED",
    "reason": "DOM_INSPECTION_REQUIRED",
    "fields": [],
}


@contextmanager
def mounted_workable_fixture():
    flow = base.ApplicationFormReviewFlowTests()
    flow.setUp()
    try:
        application = flow.store.application(flow.application_id)
        with flow.store.engine.begin() as connection:
            connection.execute(m.routes.update().where(
                m.routes.c.id == application["route_id"],
            ).values(
                provider="workable",
                tenant="fixture",
                requisition="workable12345",
                url=ROUTE_URL,
            ))
        with bound_browser_socket() as sock:
            server = uvicorn.Server(uvicorn.Config(
                flow.client.app, log_level="error", access_log=False,
            ))
            thread = Thread(
                target=run_owned_browser_server,
                args=(server,),
                kwargs={"sockets": [sock]},
                daemon=True,
            )
            thread.start()
            try:
                deadline = monotonic() + 10
                while not server.started:
                    assert thread.is_alive() and monotonic() < deadline, (
                        "Workable fixture API failed to start"
                    )
                    sleep(0.02)
                job = flow.store.job(application["job_id"], profile_id="fixture")
                yield flow, f"http://127.0.0.1:{sock.getsockname()[1]}", job
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                assert not thread.is_alive(), "Workable fixture API must stop"
    finally:
        flow.tearDown()


def execute_workable_review(flow, operation_id):
    markup = FIXTURE.read_bytes()
    fetched = []
    analyzed = []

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

    original = form_review_providers.analyze_application_form

    def analyze_and_record(provider, html, *, route_url, registry=None):
        analyzed.append((provider, html, route_url))
        return original(
            provider, html, route_url=route_url, registry=registry,
        )

    with patch.dict("os.environ", {
        "MJOBS_OPERATION_MODE": "FIXTURE",
        "MJOBS_DATABASE_URL": flow.database_url,
        "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
        "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
        "MJOBS_OUTPUT_DIR": str(flow.root / "documents"),
    }), patch("workers.tasks.PublicCompanyClient", FixtureClient), patch(
        "workers.application_form_review.analyze_application_form",
        side_effect=analyze_and_record,
    ) as analyze:
        result = execute_operation(operation_id)
    assert result["status"] == "COMPLETED", result
    assert fetched == [ROUTE_URL]
    assert analyzed == [("workable", markup, ROUTE_URL)]
    analyze.assert_called_once()


def test_mounted_workable_review_rehearsal_receipt_and_unsupported_dry_run():
    assert (ROOT / "apps/web/dist/index.html").is_file(), (
        "Build apps/web before Workable mounted review acceptance"
    )
    for marker in PRIVATE_TEXTS:
        assert marker in FIXTURE.read_text(encoding="utf-8")

    with mounted_workable_fixture() as (flow, origin, job):
        application = flow.store.application(flow.application_id)
        before_application = flow.store.application(flow.application_id)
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
                    page.get_by_role(
                        "navigation", name="Main navigation",
                    ).get_by_role(
                        "button", name="Applications", exact=False,
                    ).click()
                    page.get_by_role(
                        "region", name="Application pipeline",
                    ).get_by_role(
                        "button", name=job["title"], exact=False,
                    ).click()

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
                    "provider": "workable",
                    "review_supported": True,
                    "read_only": True,
                    "submission_supported": False,
                }
                initial = page.request.get(reviews + "/latest")
                assert initial.status == 200
                assert initial.json() == {
                    "request_id": None,
                    "state": "IDLE",
                    "error_code": None,
                    "analysis": None,
                    "source_precedence": None,
                    "ocr": None,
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

                execute_workable_review(flow, queued["operation_id"])

                def reload_details():
                    page.reload(wait_until="domcontentloaded")
                    with page.expect_response(reviews + "/latest") as latest, \
                            page.expect_response(rehearsal) as preview:
                        open_details()
                    assert latest.value.status == preview.value.status == 200
                    assert (
                        latest.value.request.method
                        == preview.value.request.method
                        == "GET"
                    )
                    return latest.value.json(), preview.value.json()

                report, snapshot = reload_details()
                assert report == {
                    "request_id": queued["request_id"],
                    "state": "COMPLETED",
                    "error_code": None,
                    "analysis": EXPECTED_ANALYSIS,
                    "source_precedence": "MANUAL_REVIEW_REQUIRED",
                    "ocr": None,
                }
                assert identity.items() <= snapshot.items()
                assert snapshot["route_id"] == application["route_id"]
                assert snapshot["profile_version"] == profile_version
                assert snapshot["ready"] is False
                assert snapshot["submission_enabled"] is False
                assert snapshot["fields"] == []
                assert snapshot["blockers"] == ["DOM_INSPECTION_REQUIRED"]
                assert snapshot["latest_review"] is None

                fields = review.locator('[aria-label="Inspected form fields"]')
                expect(fields).to_contain_text(
                    "No field metadata is available for review.",
                )
                expect(review.locator(
                    '[aria-label="OCR review provenance"]',
                )).to_contain_text(
                    "Manual review required (source precedence unconfirmed)",
                )
                expect(review.get_by_text(
                    "OCR outcome", exact=True,
                )).to_have_count(0)
                expect(panel).to_contain_text(
                    "External submission is disabled",
                )
                expect(panel).to_contain_text(
                    "Some fields still need review before this rehearsal is resolved.",
                )
                expect(panel).to_contain_text(
                    "No inspected form fields are available for this rehearsal.",
                )
                expect(panel.get_by_label(
                    "Rehearsal blockers", exact=True,
                )).to_contain_text("A review item needs your attention.")
                for text in PRIVATE_TEXTS:
                    assert text not in page.content()
                    assert text not in repr((report, snapshot))

                durable = page.request.get(
                    f"{reviews}/{queued['request_id']}",
                )
                assert durable.status == 200
                assert durable.json() == report
                for text in PRIVATE_TEXTS:
                    assert text not in durable.text()

                record = panel.get_by_role(
                    "button", name="Record local review receipt", exact=True,
                )
                expect(record).to_be_disabled()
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
                expect(record).to_be_disabled()

                review_audits = audit_events("APPLICATION_FORM_REVIEW")
                receipt_audits = audit_events(
                    "APPLICATION_FORM_REHEARSAL_REVIEWED",
                )
                assert len(review_audits) == 1
                assert len(receipt_audits) == 1
                review_payload = review_audits[0]["payload"]
                assert review_payload["analysis"] == EXPECTED_ANALYSIS
                assert review_payload["source_precedence"] == (
                    "MANUAL_REVIEW_REQUIRED"
                )
                assert review_payload["ocr"] is None
                assert review_payload["provider"] == "workable"
                assert review_payload["profile_id"] == "fixture"
                assert review_payload["route_id"] == application["route_id"]
                assert review_payload["request_id"] == queued["request_id"]
                assert review_payload["operation_id"] == queued["operation_id"]
                assert len(review_payload["input_fingerprint"]) == 64
                expected_receipt_payload = {
                    **identity,
                    **body,
                    "receipt_version": 1,
                    "profile_version": profile_version,
                    "route_id": application["route_id"],
                }
                assert receipt_audits[0]["payload"] == expected_receipt_payload
                for text in PRIVATE_TEXTS:
                    assert text not in repr(review_payload)
                    assert text not in repr(receipt_audits[0]["payload"])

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
                                m.audit.c.action
                                == "APPLICATION_FORM_REHEARSAL_REVIEWED",
                            )
                        ).mappings()]
                        attempts = connection.execute(
                            m.attempts.select(),
                        ).all()
                    assert len(operations) == 1
                    assert operations[0]["state"] == "COMPLETED"
                    assert operations[0]["id"] == queued["operation_id"]
                    assert [
                        row["payload"]["analysis"] for row in reopened_reviews
                    ] == [EXPECTED_ANALYSIS]
                    assert [
                        row["payload"] for row in reopened_receipts
                    ] == [expected_receipt_payload]
                    assert attempts == []
                finally:
                    reopened.engine.dispose()

                report, snapshot = reload_details()
                assert report["analysis"] == EXPECTED_ANALYSIS
                assert snapshot["fingerprint"] == body["fingerprint"]
                assert snapshot["latest_review"] == {
                    **identity,
                    "request_id": body["request_id"],
                    "fingerprint": body["fingerprint"],
                    "profile_version": profile_version,
                    "reviewed_at": receipt_audits[0]["timestamp"],
                    "acknowledged": True,
                }
                expect(panel).to_contain_text("Review receipt recorded locally")
                expect(record).to_be_disabled()
                for text in PRIVATE_TEXTS:
                    assert text not in page.content()

                expect(page.get_by_role(
                    "region", name="Controlled ATS preparation",
                )).to_have_count(0)
                expect(page.get_by_role(
                    "button", name="Submit application",
                )).to_have_count(0)
                unsupported = page.request.get(
                    scope + "/controlled-dry-run", max_redirects=0,
                )
                assert unsupported.status == 409
                assert unsupported.json() == {
                    "detail": {"code": "CONTROLLED_DRY_RUN_ROUTE_UNSUPPORTED"},
                }

                runs = scope + "/controlled-dry-run/runs"
                run_id = "workable-unsupported-295"
                prior = execution_records()
                denied = page.request.post(runs, data={
                    "request_id": run_id,
                    "fingerprint": snapshot["latest_review"]["fingerprint"],
                }, max_redirects=0)
                assert denied.status == 409
                assert denied.json() == {
                    "detail": {"code": "CONTROLLED_DRY_RUN_ROUTE_UNSUPPORTED"},
                }
                missing = page.request.get(
                    f"{runs}/{run_id}", max_redirects=0,
                )
                assert missing.status == 404
                assert missing.json() == {
                    "detail": {"code": "CONTROLLED_DRY_RUN_NOT_FOUND"},
                }
                latest_run = page.request.get(
                    runs + "/latest", max_redirects=0,
                )
                assert latest_run.status == 200
                assert latest_run.json() == {
                    "operation_id": None,
                    "request_id": None,
                    "state": "IDLE",
                    "receipt": None,
                    "cancel_requested": False,
                    "retry_of": None,
                    "error_code": None,
                }
                assert execution_records() == prior
                assert writes == [
                    ("POST", reviews),
                    ("POST", rehearsal_reviews),
                ]
                assert blocked == errors == []
                assert flow.store.application(flow.application_id) == (
                    before_application
                )
                assert flow.store.count("application_attempts") == 0
                context.close()
            finally:
                browser.close()
