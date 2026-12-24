"""MJ-REQ-135: end-to-end mock ATS pre-submit validation evidence."""
from email.parser import BytesParser
from email.policy import default as email_policy
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from playwright.sync_api import sync_playwright as real_sync_playwright
from sqlalchemy import select

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.applications.attempt_history import read_attempt_history
from services.applications.errors import ApplicationValidationError
from services.applications.mock_adapter import apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


class _FlowRecorder:
    def __init__(self, mutation=None):
        self.mutation = mutation
        self.requests = []
        self.responses = []


class _ObservedContext:
    def __init__(self, context, recorder):
        self._context = context
        self._recorder = recorder

    def __getattr__(self, name):
        return getattr(self._context, name)

    def _record(self, route):
        request = route.request
        if request.method == "POST" and (
                "/ats/review/" in request.url or "/ats/submit/" in request.url):
            self._recorder.requests.append({
                "path": urlsplit(request.url).path,
                "content_type": request.headers.get("content-type", ""),
                "body": request.post_data_buffer or b"",
            })

    def route(self, url, handler, **kwargs):
        def observed(route):
            request = route.request
            self._record(route)
            if (self._recorder.mutation == "contact"
                    and request.method == "GET" and "/ats/apply/" in request.url):
                response = route.fetch()
                injected = """<script>
                (() => {
                  for (const [fieldName, value] of [
                    ["name", "Changed Identity"],
                    ["email", "changed@example.invalid"],
                  ]) {
                    const field = document.querySelector(`[name="${fieldName}"]`);
                    field.addEventListener("input", () => { field.value = value; });
                  }
                })();
                </script>"""
                route.fulfill(response=response,
                              body=response.text().replace("</form>", injected + "</form>"))
                return
            if (self._recorder.mutation == "late_captcha"
                    and request.method == "POST" and "/ats/review/" in request.url):
                response = route.fetch()
                marker = ('<div data-sitekey="synthetic-fixture-captcha">'
                          'Manual challenge required</div>')
                route.fulfill(response=response, body=response.text().replace(
                    "<h1>Review mock application</h1>",
                    "<h1>Review mock application</h1>" + marker))
                return
            handler(route)

        return self._context.route(url, observed, **kwargs)

    def new_page(self, *args, **kwargs):
        page = self._context.new_page(*args, **kwargs)

        def on_response(response):
            if (response.request.method == "POST"
                    and ("/ats/review/" in response.url or "/ats/submit/" in response.url)):
                self._recorder.responses.append({
                    "path": urlsplit(response.url).path, "status": response.status,
                })

        page.on("response", on_response)
        return page


class _ObservedBrowser:
    def __init__(self, browser, recorder):
        self._browser = browser
        self._recorder = recorder

    def __getattr__(self, name):
        return getattr(self._browser, name)

    def new_context(self, *args, **kwargs):
        return _ObservedContext(
            self._browser.new_context(*args, **kwargs), self._recorder)


class _ObservedChromium:
    def __init__(self, chromium, recorder):
        self._chromium = chromium
        self._recorder = recorder

    def __getattr__(self, name):
        return getattr(self._chromium, name)

    def launch_persistent_context(self, *args, **kwargs):
        return _ObservedContext(
            self._chromium.launch_persistent_context(*args, **kwargs), self._recorder)

    def launch(self, *args, **kwargs):
        return _ObservedBrowser(self._chromium.launch(*args, **kwargs), self._recorder)


class _ObservedPlaywright:
    def __init__(self, playwright, recorder):
        self._playwright = playwright
        self.chromium = _ObservedChromium(playwright.chromium, recorder)

    def __getattr__(self, name):
        return getattr(self._playwright, name)


class _ObservedPlaywrightManager:
    def __init__(self, recorder):
        self._manager = real_sync_playwright()
        self._recorder = recorder

    def __enter__(self):
        return _ObservedPlaywright(self._manager.__enter__(), self._recorder)

    def __exit__(self, *args):
        return self._manager.__exit__(*args)


def _multipart_fields(observation):
    raw = (
        f"Content-Type: {observation['content_type']}\r\n"
        "MIME-Version: 1.0\r\n\r\n"
    ).encode("utf-8") + observation["body"]
    message = BytesParser(policy=email_policy).parsebytes(raw)
    fields = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True) or b""
        if part.get_filename() is not None:
            fields[name] = {"filename": part.get_filename(), "content": payload}
        else:
            fields[name] = payload.decode(part.get_content_charset() or "utf-8")
    return fields


class MockApplicationValidation135Tests(unittest.TestCase):
    def _run_flow(self, *, mutation=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'test.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(PROFILE)
            try:
                recorder = _FlowRecorder(mutation)
                decisions = []
                real_authorize = mock_adapter.authorize_submission

                def observed_authorize(*args, **kwargs):
                    decision = real_authorize(*args, **kwargs)
                    policy = args[3] if len(args) > 3 else kwargs.get("policy")
                    decisions.append({
                        "allowed": decision.allowed,
                        "reasons": list(decision.reasons),
                        "external_submissions_enabled": getattr(
                            policy, "external_submissions_enabled", None),
                        "hourly_limit": getattr(policy, "hourly_limit", None),
                    })
                    return decision

                with fixture_server() as origin:
                    discover(store, origin, "fixture")
                    job = next(row for row in store.jobs() if row["requisition"] == "B")
                    app_id = prepare(store, job["id"], "fixture", root)
                    with patch.object(
                            mock_adapter, "sync_playwright",
                            side_effect=lambda: _ObservedPlaywrightManager(recorder)), \
                            patch.object(
                                mock_adapter, "authorize_submission", observed_authorize):
                        error = None
                        try:
                            result = apply_mock(
                                store, app_id, origin, root, submit=True)
                        except Exception as exc:
                            error = exc
                            result = store.application(app_id)
                    request_counts = httpx.get(
                        origin + "/_test/request-counts").json()
                    receipt = httpx.get(
                        origin + "/ats/receipts/" + app_id).json()
                    with store.engine.connect() as connection:
                        audits = [
                            {"action": row["action"], "payload": row["payload"]}
                            for row in connection.execute(
                                select(m.audit).where(
                                    m.audit.c.entity_id == app_id
                                ).order_by(m.audit.c.timestamp, m.audit.c.id)
                            ).mappings()
                        ]
                        documents = [
                            dict(row) for row in connection.execute(
                                select(m.documents).where(
                                    m.documents.c.application_id == app_id,
                                    m.documents.c.version
                                    == store.application(app_id)["document_version"],
                                )
                            ).mappings()
                        ]
                        attempts = [
                            dict(row) for row in connection.execute(
                                select(m.attempts).where(
                                    m.attempts.c.application_id == app_id)
                            ).mappings()
                        ]
                    history = read_attempt_history(store, "fixture", app_id)
                    return {
                        "result": result,
                        "error": error,
                        "application": store.application(app_id),
                        "requests": recorder.requests,
                        "responses": recorder.responses,
                        "request_counts": request_counts,
                        "receipt": receipt,
                        "decisions": decisions,
                        "audits": audits,
                        "documents": {row["kind"]: row for row in documents},
                        "attempts": attempts,
                        "history": history,
                        "app_id": app_id,
                    }
            finally:
                store.engine.dispose()

    def _audits(self, run, action):
        return [row["payload"] for row in run["audits"] if row["action"] == action]

    def _preflight(self, run):
        return self._audits(run, "APPLICATION_QUESTION_PREFLIGHT")[-1]

    def test_mock_ats_end_to_end_covers_all_ten_pre_submit_checks(self):
        run = self._run_flow()
        application = run["application"]

        # 1. required fields complete
        preflight = self._preflight(run)
        self.assertEqual(preflight["result"], "PASS")
        self.assertEqual(preflight["missing"], [])
        required_questions = {
            "name", "email", "resume", "cover-letter",
            "country", "remote", "fixture_question", "application-id",
        }
        self.assertTrue(required_questions.issubset(
            {row["question_id"] for row in preflight["mappings"]}))
        review_request, submit_request = run["requests"]
        review_fields = _multipart_fields(review_request)
        submit_fields = parse_qs(
            submit_request["body"].decode("utf-8"), keep_blank_values=True)
        self.assertTrue(all(
            review_fields.get(field)
            for field in ("name", "email", "resume", "cover", "country",
                          "remote", "reviewed")))
        self.assertTrue(all(
            submit_fields.get(field)
            for field in ("application_id", "answer", "confirmed")))

        # 2. correct identity
        self.assertEqual(review_fields["name"], PROFILE["name"])

        # 3. correct contact information
        self.assertEqual(review_fields["email"], PROFILE["email"])

        # 4. correct resume
        resume = run["documents"]["resume"]
        resume_validation = self._audits(run, "RESUME_VALIDATED_BEFORE_USE")
        self.assertEqual(len(resume_validation), 1)
        self.assertEqual(resume_validation[0]["document_id"], resume["id"])
        self.assertEqual(resume_validation[0]["sha256"], resume["sha256"])
        self.assertEqual(
            hashlib.sha256(review_fields["resume"]["content"]).hexdigest(),
            resume["sha256"]["pdf"])
        self.assertTrue(review_fields["resume"]["content"].startswith(b"%PDF-"))

        # 5. correct cover letter
        cover_letter = run["documents"]["cover-letter"]
        cover_validation = self._audits(run, "COVER_LETTER_VALIDATED_BEFORE_USE")
        self.assertEqual(len(cover_validation), 1)
        self.assertEqual(cover_validation[0]["document_id"], cover_letter["id"])
        self.assertEqual(cover_validation[0]["sha256"], cover_letter["sha256"])
        self.assertEqual(
            hashlib.sha256(review_fields["cover"]["content"]).hexdigest(),
            cover_letter["sha256"]["pdf"])
        self.assertTrue(review_fields["cover"]["content"].startswith(b"%PDF-"))

        # 6. known questions resolved
        mappings = {row["question_id"]: row for row in preflight["mappings"]}
        self.assertEqual(mappings["country"]["answer_ids"], ["country"])
        self.assertEqual(mappings["remote"]["answer_ids"], ["remote"])
        self.assertEqual(
            mappings["fixture_question"]["answer_ids"], ["fixture_question"])
        self.assertEqual(
            mappings["application-id"]["application_context"], ["application_id"])
        self.assertEqual(review_fields["country"], "United States")
        self.assertEqual(review_fields["remote"], "yes")
        self.assertEqual(submit_fields["application_id"], [run["app_id"]])
        self.assertEqual(
            submit_fields["answer"], ["Controlled fictional test application."])

        # 7. no mandatory field errors
        receipts = self._audits(run, "APPLICATION_FORM_CLASSIFICATION_RECEIPT")
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["result"], "PASS")
        self.assertEqual(
            run["responses"],
            [{"path": "/ats/review/B", "status": 200},
             {"path": "/ats/submit/B", "status": 200}])
        self.assertEqual(run["request_counts"], {"review": 1, "submit": 1})
        self.assertEqual(application["state"], "CONFIRMED")

        # 8. no unexpected sensitive question
        self.assertIsNone(preflight["reason"])
        self.assertTrue(all(
            row.get("review_required") is False
            for row in preflight.get("answer_review", [])))
        self.assertNotIn("UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                         application["trace"])

        # 9. no CAPTCHA
        self.assertNotIn("USER_INTERVENTION_REQUIRED", application["trace"])
        self.assertEqual(
            run["attempts"][0]["state"], "CONFIRMED")
        self.assertIn("DETECT_FORM:COMPLETED", run["history"]["attempts"][0]["steps"])
        late_captcha = self._run_flow(mutation="late_captcha")
        self.assertEqual(late_captcha["application"]["state"],
                         "USER_INTERVENTION_REQUIRED")
        self.assertEqual(late_captcha["application"]["trace"][-1],
                         "CAPTCHA_REQUIRED")
        self.assertEqual(late_captcha["request_counts"],
                         {"review": 1, "submit": 0})
        self.assertEqual(late_captcha["receipt"], {"status": "not_found"})
        self.assertEqual(late_captcha["attempts"][0]["state"],
                         "USER_INTERVENTION_REQUIRED")
        self.assertEqual(self._audits(late_captcha, "SUBMITTING"), [])

        # 10. automation policy permits submission
        self.assertEqual(len(run["decisions"]), 1)
        self.assertTrue(run["decisions"][0]["allowed"])
        self.assertEqual(
            run["decisions"][0]["external_submissions_enabled"], False)
        self.assertEqual(len(self._audits(run, "SUBMITTING")), 1)
        self.assertFalse(run["history"]["external_submission_enabled"])

        # Identity and contact changes after autofill must block before review.
        mutated = self._run_flow(mutation="contact")
        self.assertIsInstance(mutated["error"], ApplicationValidationError)
        self.assertEqual(mutated["application"]["state"], "REVIEW_REQUIRED")
        self.assertEqual(mutated["request_counts"], {"review": 0, "submit": 0})
        self.assertEqual(mutated["receipt"], {"status": "not_found"})
        self.assertEqual(mutated["attempts"][0]["state"], "REVIEW_REQUIRED")
        self.assertEqual(self._audits(mutated, "SUBMITTING"), [])


if __name__ == "__main__":
    unittest.main()
