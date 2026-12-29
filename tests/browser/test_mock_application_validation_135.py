"""MJ-REQ-135: end-to-end mock ATS pre-submit validation evidence."""
from contextlib import nullcontext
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
from packages.domain.safety import Decision
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.applications.attempt_history import read_attempt_history
from services.applications.errors import ApplicationValidationError
from services.applications.mock_adapter import apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import fixture_approvals, record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


class _FlowRecorder:
    def __init__(self, mutation=None):
        self.mutation = mutation
        self.requests = []
        self.responses = []
        self.browser_opened = False
        self.auth_required_calls = []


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
            if (self._recorder.mutation in {"required_empty", "mandatory_error"}
                    and request.method == "GET" and "/ats/apply/" in request.url):
                response = route.fetch()
                change = ('email.value = "";' if self._recorder.mutation == "required_empty"
                          else 'email.setCustomValidity("Invalid fixture field");')
                injected = f"""<script>
                document.querySelector('[name="reviewed"]').addEventListener("change", () => {{
                  const email = document.querySelector('[name="email"]');
                  {change}
                }});
                </script>"""
                route.fulfill(response=response,
                              body=response.text().replace("</form>", injected + "</form>"))
                return
            if (self._recorder.mutation in {
                    "contact", "contact_on_review_click",
                }
                    and request.method == "GET" and "/ats/apply/" in request.url):
                response = route.fetch()
                if self._recorder.mutation == "contact_on_review_click":
                    injected = """<script>
                    document.addEventListener("click", (event) => {
                      if (event.target.closest("button[type=submit]")) {
                        document.querySelector('[name="name"]').value = "Changed Identity";
                        document.querySelector('[name="email"]').value = "changed@example.invalid";
                      }
                    }, true);
                    </script>"""
                else:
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
            if (self._recorder.mutation in {
                    "review_action_trailing_slash", "review_action_encoded",
                }
                    and request.method == "GET" and "/ats/apply/" in request.url):
                response = route.fetch()
                action = ("/ats/review/B/"
                          if self._recorder.mutation == "review_action_trailing_slash"
                          else "/ats/%72eview/B")
                route.fulfill(response=response, body=response.text().replace(
                    'action="/ats/review/B"', f'action="{action}"'))
                return
            if (self._recorder.mutation in {
                    "review_tamper_country",
                    "review_tamper_remote",
                    "review_tamper_resume",
                    "review_tamper_cover",
                    "review_tamper_name",
                    "review_tamper_email",
                }
                    and request.method == "GET" and "/ats/apply/" in request.url):
                response = route.fetch()
                if self._recorder.mutation == "review_tamper_name":
                    mutation_body = 'document.querySelector("[name=name]").value = "Other Applicant";'
                elif self._recorder.mutation == "review_tamper_email":
                    mutation_body = 'document.querySelector("[name=email]").value = "other@example.invalid";'
                elif self._recorder.mutation == "review_tamper_country":
                    mutation_body = (
                        'const country = document.querySelector(\'[name="country"]\');'
                        'country.add(new Option("Canada", "Canada"));'
                        'country.value = "Canada";'
                    )
                elif self._recorder.mutation == "review_tamper_remote":
                    mutation_body = (
                        'document.querySelector(\'[name="remote"]\').value = "no";'
                    )
                else:
                    field_name = ("resume"
                                  if self._recorder.mutation == "review_tamper_resume"
                                  else "cover")
                    mutation_body = (
                        'const transfer = new DataTransfer();'
                        f'transfer.items.add(new File(["%PDF-1.4\\n%tampered-{field_name}\\n"], '
                        f'"tampered-{field_name}.pdf", {{type: "application/pdf"}}));'
                        f'document.querySelector(\'[name="{field_name}"]\').files = transfer.files;'
                    )
                injected = f"""<script>
                document.addEventListener("click", (event) => {{
                  if (event.target.closest("button[type=submit]")) {{
                    {mutation_body}
                  }}
                }}, true);
                </script>"""
                route.fulfill(response=response,
                              body=response.text().replace("</form>", injected + "</form>"))
                return
            # Change review responses only after the adapter has validated the
            # outbound POST. A direct route.fetch here would bypass its guard.
            if (request.method == "POST" and "/ats/review/" in request.url
                    and self._recorder.mutation in {
                        "submit_action_trailing_slash", "submit_action_encoded",
                        "submit_tamper_answer", "submit_tamper_application_id",
                        "late_captcha", "confirmation_captcha", "confirmation_auth",
                        "confirmation_captcha_page", "confirmation_captcha_blocked_check",
                        "confirmation_auth_blocked_check",
                    }):
                forward = route.continue_
                with patch.object(route, "continue_", lambda: review_response(route, forward)):
                    handler(route)
                return
            handler(route)

        def review_response(route, forward):
            request = route.request
            if (self._recorder.mutation in {
                    "submit_action_trailing_slash", "submit_action_encoded",
                }
                    and request.method == "POST" and "/ats/review/" in request.url):
                response = route.fetch()
                action = ("/ats/submit/B/"
                          if self._recorder.mutation == "submit_action_trailing_slash"
                          else "/ats/%73ubmit/B")
                route.fulfill(response=response, body=response.text().replace(
                    'action="/ats/submit/B"', f'action="{action}"'))
                return
            if (self._recorder.mutation == "confirmation_captcha"
                    and request.method == "POST" and "/ats/review/" in request.url):
                response = route.fetch()
                script = """<script>
                const fixtureAnswer = document.querySelector('[name="answer"]');
                fixtureAnswer.addEventListener("input", () => {
                  if (!document.querySelector('[data-sitekey]')) {
                    document.body.insertAdjacentHTML("afterbegin",
                      '<div data-sitekey="synthetic-fixture-captcha">' +
                      'Manual challenge required</div>');
                  }
                });
                </script>"""
                route.fulfill(response=response, body=response.text() + script)
                return
            if (self._recorder.mutation == "confirmation_required_empty"
                    and request.method == "POST" and "/ats/review/" in request.url):
                response = route.fetch()
                script = """<script>
                const requiredFixtureAnswer = document.querySelector('[name="answer"]');
                requiredFixtureAnswer.addEventListener("input", () => {
                  const applicationId = document.querySelector('[name="application_id"]');
                  if (applicationId) {
                    applicationId.value = "";
                  }
                });
                </script>"""
                route.fulfill(response=response, body=response.text() + script)
                return
            if (self._recorder.mutation == "confirmation_auth"
                    and request.method == "POST" and "/ats/review/" in request.url):
                response = route.fetch()
                marker = '<h1 data-auth-required="true">Sign in required</h1>'
                route.fulfill(response=response, body=response.text().replace(
                    "<h1>Review mock application</h1>",
                    "<h1>Review mock application</h1>" + marker))
                return
            if (self._recorder.mutation in {
                    "submit_tamper_answer", "submit_tamper_application_id",
                }
                    and request.method == "POST" and "/ats/review/" in request.url):
                response = route.fetch()
                field = ("answer" if self._recorder.mutation == "submit_tamper_answer"
                         else "application_id")
                value = ("Tampered answer" if field == "answer"
                         else "tampered-application-id")
                script = f"""<script>
                document.addEventListener("click", (event) => {{
                  if (event.target.closest("button[type=submit]")) {{
                    document.querySelector('[name="{field}"]').value = "{value}";
                  }}
                }}, true);
                </script>"""
                route.fulfill(response=response, body=response.text() + script)
                return
            if (self._recorder.mutation == "confirmation_captcha_page"
                    and request.method == "POST" and "/ats/review/" in request.url):
                response = route.fetch()
                route.fulfill(response=response, body=(
                    '<h1 data-intervention="CAPTCHA">Manual challenge required</h1>'))
                return
            if (self._recorder.mutation == "confirmation_captcha_blocked_check"
                    and request.method == "POST" and "/ats/review/" in request.url):
                response = route.fetch()
                script = """<script>
                const confirmFixture = document.querySelector('[name="confirmed"]');
                confirmFixture.style.pointerEvents = "none";
                setTimeout(() => {
                  if (!document.querySelector('[data-sitekey]')) {
                    document.body.insertAdjacentHTML("afterbegin",
                      '<div data-sitekey="synthetic-fixture-captcha">' +
                      'Manual challenge required</div>');
                  }
                }, 250);
                </script>"""
                route.fulfill(response=response, body=response.text() + script)
                return
            if (self._recorder.mutation == "confirmation_auth_blocked_check"
                    and request.method == "POST" and "/ats/review/" in request.url):
                response = route.fetch()
                script = """<script>
                const authConfirmFixture = document.querySelector('[name="confirmed"]');
                authConfirmFixture.style.pointerEvents = "none";
                setTimeout(() => {
                  if (!document.querySelector('[data-auth-required]')) {
                    document.body.insertAdjacentHTML("afterbegin",
                      '<h1 data-auth-required="true">Sign in required</h1>');
                  }
                }, 250);
                </script>"""
                route.fulfill(response=response, body=response.text() + script)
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
            forward()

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
        self._recorder.browser_opened = True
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
    def _run_flow(self, *, mutation=None, remaining_seconds=None, confirm_questions=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'test.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile({**PROFILE, "preferences": {"application_rules": {
                "enabled": True,
                "rules": [{"id": "minimum", "field": "match_score", "op": "gte",
                           "value": 101 if mutation == "profile_denied" else 0}],
            }}})
            try:
                recorder = _FlowRecorder(mutation)
                decisions = []
                real_authorize = mock_adapter.authorize_submission

                def observed_authorize(*args, **kwargs):
                    decision = (
                        Decision(allowed=False, reasons=("POLICY_BLOCKED",))
                        if mutation == "policy_denied"
                        else real_authorize(*args, **kwargs)
                    )
                    policy = args[3] if len(args) > 3 else kwargs.get("policy")
                    decisions.append({
                        "allowed": decision.allowed,
                        "reasons": list(decision.reasons),
                        "external_submissions_enabled": getattr(
                            policy, "external_submissions_enabled", None),
                        "hourly_limit": getattr(policy, "hourly_limit", None),
                    })
                    return decision

                def observed_auth_required(*args, **kwargs):
                    recorder.auth_required_calls.append(
                        {"args": args, "kwargs": kwargs})
                    return True

                question_patch = nullcontext()
                if mutation == "sensitive_question":
                    real_get = mock_adapter.MockClient.get

                    def add_sensitive_question(client, url):
                        response = real_get(client, url)
                        if "/ats/questions/" in url:
                            questionnaire = response.json()
                            questionnaire["questions"].append({
                                "id": "gender",
                                "label": "What is your gender?",
                                "required": True,
                                "requirements": {"answer_ids": ["country"]},
                            })
                            return httpx.Response(
                                response.status_code, json=questionnaire,
                                request=response.request)
                        return response

                    question_patch = patch.object(
                        mock_adapter.MockClient, "get", add_sensitive_question)

                with fixture_server() as origin:
                    discover(store, origin, "fixture")
                    verify_discovered_jobs(store)
                    job = next(row for row in store.jobs() if row["requisition"] == "B")
                    app_id = prepare(store, job["id"], "fixture", root)
                    with patch.object(
                            mock_adapter, "sync_playwright",
                            side_effect=lambda: _ObservedPlaywrightManager(recorder)), \
                            patch.object(
                                mock_adapter, "authorize_submission", observed_authorize), \
                            patch(
                                "services.applications.browser_profile_metadata."
                                "record_browser_profile_auth_required",
                                side_effect=observed_auth_required), \
                            question_patch:
                        approvals = None
                        if confirm_questions is not None:
                            held = apply_mock(store, app_id, origin, root, submit=True)
                            self.assertEqual(held["state"], "REVIEW_REQUIRED")
                            self.assertFalse(recorder.browser_opened)
                            approvals = confirm_questions(store, app_id, origin, submit=True)
                        else:
                            record_mock_slot_reviews(
                                store, app_id, origin,
                                # Keep the deliberately unexpected sensitive question
                                # unanswered so preflight must stop before review.
                                slots={} if mutation == "sensitive_question" else None,
                            )
                        check = None
                        if remaining_seconds is not None:
                            check = lambda: None
                            check.remaining_seconds = lambda: remaining_seconds
                        error = None
                        try:
                            result = apply_mock(
                                store, app_id, origin, root, submit=True, check=check,
                                owner_approval=approvals)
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
                        "browser_opened": recorder.browser_opened,
                        "auth_required_calls": recorder.auth_required_calls,
                    }
            finally:
                store.engine.dispose()

    def _audits(self, run, action):
        return [row["payload"] for row in run["audits"] if row["action"] == action]

    def _preflight(self, run):
        return self._audits(run, "APPLICATION_QUESTION_PREFLIGHT")[-1]

    def test_mock_ats_end_to_end_covers_all_ten_pre_submit_checks(self):
        run = self._run_flow(confirm_questions=fixture_approvals)
        application = run["application"]

        # 1. required fields complete
        held, preflight = self._audits(run, "APPLICATION_QUESTION_PREFLIGHT")
        expected = {"name", "email", "country", "remote", "fixture_question"}
        self.assertEqual(held["result"], "UNKNOWN")
        self.assertCountEqual([row["question_id"] for row in held["missing"]], expected)
        self.assertCountEqual([row["question_id"] for row in held["answer_review"]], expected)
        self.assertTrue(all(row["review_required"] for row in held["answer_review"]))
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
        # Both the held request and its confirmed retry validate the same prepared file.
        held_resume, *resume_validation = self._audits(run, "RESUME_VALIDATED_BEFORE_USE")
        self.assertEqual(held_resume["document_id"], resume["id"])
        self.assertEqual(held_resume["sha256"], resume["sha256"])
        self.assertEqual(len(resume_validation), 1)
        self.assertEqual(resume_validation[0]["document_id"], resume["id"])
        self.assertEqual(resume_validation[0]["sha256"], resume["sha256"])
        self.assertEqual(
            hashlib.sha256(review_fields["resume"]["content"]).hexdigest(),
            resume["sha256"]["pdf"])
        self.assertTrue(review_fields["resume"]["content"].startswith(b"%PDF-"))

        # 5. correct cover letter
        cover_letter = run["documents"]["cover-letter"]
        # Both the held request and its confirmed retry validate the same prepared file.
        held_cover, *cover_validation = self._audits(run, "COVER_LETTER_VALIDATED_BEFORE_USE")
        self.assertEqual(held_cover["document_id"], cover_letter["id"])
        self.assertEqual(held_cover["sha256"], cover_letter["sha256"])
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
        self.assertEqual(review_fields["remote"], "2025550123")
        self.assertEqual(submit_fields["application_id"], [run["app_id"]])
        self.assertEqual(
            submit_fields["answer"], ["alex@example.test"])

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
        # Keep value-free audit receipts, with no outstanding reviews.
        self.assertEqual([row for row in preflight["answer_review"] if row["review_required"]], [])
        self.assertCountEqual(preflight["answer_review"], [
            {**row, "review_required": False, "reason": None} for row in held["answer_review"]
        ])
        self.assertNotIn("UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                         application["trace"])
        sensitive = self._run_flow(confirm_questions=fixture_approvals, mutation="sensitive_question")
        self.assertFalse(sensitive["browser_opened"])
        self.assertEqual(sensitive["application"]["state"], "REVIEW_REQUIRED")
        self.assertEqual(sensitive["request_counts"], {"review": 0, "submit": 0})
        self.assertEqual(sensitive["receipt"], {"status": "not_found"})
        self.assertEqual(sensitive["attempts"], [])
        self.assertEqual(sensitive["decisions"], [])
        sensitive_preflight = self._preflight(sensitive)
        self.assertEqual(sensitive_preflight["result"], "UNKNOWN")
        self.assertEqual(
            sensitive_preflight["reason"],
            "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION")

        # 9. no CAPTCHA
        self.assertNotIn("USER_INTERVENTION_REQUIRED", application["trace"])
        self.assertEqual(
            run["attempts"][0]["state"], "CONFIRMED")
        self.assertIn("DETECT_FORM:COMPLETED", run["history"]["attempts"][0]["steps"])
        late_captcha = self._run_flow(confirm_questions=fixture_approvals, mutation="late_captcha")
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
        confirmation_captcha = self._run_flow(confirm_questions=fixture_approvals, mutation="confirmation_captcha")
        self.assertEqual(confirmation_captcha["application"]["state"],
                         "USER_INTERVENTION_REQUIRED")
        self.assertEqual(confirmation_captcha["application"]["trace"][-1],
                         "CAPTCHA_REQUIRED")
        self.assertEqual(confirmation_captcha["request_counts"],
                         {"review": 1, "submit": 0})
        self.assertEqual(confirmation_captcha["receipt"], {"status": "not_found"})
        self.assertEqual(confirmation_captcha["attempts"][0]["state"],
                         "USER_INTERVENTION_REQUIRED")
        self.assertEqual(self._audits(confirmation_captcha, "SUBMITTING"), [])
        captcha_page = self._run_flow(confirm_questions=fixture_approvals, mutation="confirmation_captcha_page")
        self.assertEqual(captcha_page["application"]["state"],
                         "USER_INTERVENTION_REQUIRED")
        self.assertEqual(captcha_page["application"]["trace"][-1],
                         "CAPTCHA_REQUIRED")
        self.assertEqual(captcha_page["request_counts"], {"review": 1, "submit": 0})
        self.assertEqual(captcha_page["receipt"], {"status": "not_found"})
        self.assertEqual(captcha_page["attempts"][0]["state"],
                         "USER_INTERVENTION_REQUIRED")
        self.assertEqual(self._audits(captcha_page, "SUBMITTING"), [])
        blocked_check = self._run_flow(
            confirm_questions=fixture_approvals, mutation="confirmation_captcha_blocked_check", remaining_seconds=5)
        self.assertIsNone(blocked_check["error"])
        self.assertEqual(blocked_check["application"]["state"],
                         "USER_INTERVENTION_REQUIRED")
        self.assertEqual(blocked_check["application"]["trace"][-1],
                         "CAPTCHA_REQUIRED")
        self.assertEqual(blocked_check["request_counts"], {"review": 1, "submit": 0})
        self.assertEqual(blocked_check["receipt"], {"status": "not_found"})
        self.assertEqual(blocked_check["attempts"][0]["state"],
                         "USER_INTERVENTION_REQUIRED")
        self.assertEqual(self._audits(blocked_check, "SUBMITTING"), [])
        auth_blocked = self._run_flow(
            confirm_questions=fixture_approvals, mutation="confirmation_auth_blocked_check", remaining_seconds=5)
        self.assertIsNone(auth_blocked["error"])
        self.assertEqual(auth_blocked["application"]["state"], "AUTH_REQUIRED")
        self.assertEqual(auth_blocked["application"]["trace"][-1], "AUTH_REQUIRED")
        self.assertEqual(auth_blocked["request_counts"], {"review": 1, "submit": 0})
        self.assertEqual(auth_blocked["receipt"], {"status": "not_found"})
        self.assertEqual(auth_blocked["attempts"][0]["state"], "AUTH_REQUIRED")
        # A one-use attempt records the challenge once, without writing to a persistent profile.
        self.assertEqual(len(self._audits(auth_blocked, "AUTH_REQUIRED")), 1)
        self.assertEqual(auth_blocked["auth_required_calls"], [])
        self.assertEqual(self._audits(auth_blocked, "SUBMITTING"), [])
        confirmation_auth = self._run_flow(confirm_questions=fixture_approvals, mutation="confirmation_auth")
        self.assertEqual(confirmation_auth["application"]["state"],
                         "AUTH_REQUIRED")
        self.assertEqual(confirmation_auth["application"]["trace"][-1],
                         "AUTH_REQUIRED")
        self.assertEqual(confirmation_auth["request_counts"],
                         {"review": 1, "submit": 0})
        self.assertEqual(confirmation_auth["receipt"], {"status": "not_found"})
        self.assertEqual(confirmation_auth["attempts"][0]["state"],
                         "AUTH_REQUIRED")
        # A one-use attempt records the challenge once, without writing to a persistent profile.
        self.assertEqual(len(self._audits(confirmation_auth, "AUTH_REQUIRED")), 1)
        self.assertEqual(confirmation_auth["auth_required_calls"], [])
        self.assertEqual(self._audits(confirmation_auth, "SUBMITTING"), [])

        # 10. automation policy permits submission
        self.assertEqual(len(run["decisions"]), 1)
        self.assertTrue(run["decisions"][0]["allowed"])
        rule, = self._audits(run, "APPLICATION_RULES_EVALUATED")
        self.assertEqual((rule["source"], rule["decision"]), ("PROFILE", "ALLOWED"))
        self.assertEqual(rule["profile_version"], application["profile_version"])
        self.assertEqual(preflight["document_version"], application["document_version"])
        self.assertEqual(receipts[0]["attempt_id"], run["attempts"][0]["id"])
        self.assertEqual(receipts[0]["questionnaire_sha256"], preflight["metadata_fingerprint"])
        for key in ("profile_version", "document_version", "route_id"):
            self.assertEqual(receipts[0][key], application[key])
        self.assertEqual(
            run["decisions"][0]["external_submissions_enabled"], False)
        self.assertEqual(len(self._audits(run, "SUBMITTING")), 1)
        self.assertFalse(run["history"]["external_submission_enabled"])

        # Identity and contact changes after autofill must block before review.
        mutated = self._run_flow(confirm_questions=fixture_approvals, mutation="contact")
        self.assertIsInstance(mutated["error"], ApplicationValidationError)
        self.assertEqual(mutated["application"]["state"], "REVIEW_REQUIRED")
        self.assertEqual(mutated["request_counts"], {"review": 0, "submit": 0})
        self.assertEqual(mutated["receipt"], {"status": "not_found"})
        self.assertEqual(mutated["attempts"][0]["state"], "REVIEW_REQUIRED")
        self.assertEqual(self._audits(mutated, "SUBMITTING"), [])

        # Submit-click identity/contact changes must also fail closed.
        click_mutated = self._run_flow(confirm_questions=fixture_approvals, mutation="contact_on_review_click")
        self.assertIsInstance(click_mutated["error"], ApplicationValidationError)
        self.assertEqual(click_mutated["application"]["state"], "REVIEW_REQUIRED")
        self.assertEqual(click_mutated["request_counts"], {"review": 0, "submit": 0})
        self.assertEqual(click_mutated["receipt"], {"status": "not_found"})
        self.assertEqual(click_mutated["attempts"][0]["state"], "REVIEW_REQUIRED")
        self.assertEqual(self._audits(click_mutated, "SUBMITTING"), [])

        # Submit-stage answer/application_id tampering must never reach the server.
        for mutation in ("submit_tamper_answer", "submit_tamper_application_id"):
            with self.subTest(mutation=mutation):
                tampered = self._run_flow(confirm_questions=fixture_approvals, mutation=mutation)
                self.assertIsInstance(tampered["error"], ApplicationValidationError)
                self.assertEqual(
                    str(tampered["error"]),
                    "Mock submitted payload validation failed")
                self.assertEqual(tampered["application"]["state"],
                                 "SUBMISSION_UNCONFIRMED")
                self.assertEqual(tampered["request_counts"],
                                 {"review": 1, "submit": 0})
                self.assertEqual(tampered["receipt"], {"status": "not_found"})
                self.assertEqual(tampered["attempts"][0]["state"],
                                 "SUBMISSION_UNCONFIRMED")
                self.assertEqual(
                    self._audits(tampered, "APPLICATION_SUBMITTED"), [])

        # Non-canonical form actions must be rejected before server delivery.
        for mutation in ("review_action_trailing_slash", "review_action_encoded"):
            with self.subTest(mutation=mutation):
                blocked_action = self._run_flow(confirm_questions=fixture_approvals, mutation=mutation)
                self.assertIsInstance(
                    blocked_action["error"], ApplicationValidationError)
                self.assertEqual(
                    blocked_action["application"]["state"], "REVIEW_REQUIRED")
                self.assertEqual(
                    blocked_action["request_counts"], {"review": 0, "submit": 0})
                self.assertEqual(
                    blocked_action["receipt"], {"status": "not_found"})
                self.assertEqual(
                    blocked_action["attempts"][0]["state"], "REVIEW_REQUIRED")
                self.assertEqual(
                    self._audits(blocked_action, "SUBMITTING"), [])
        for mutation in ("submit_action_trailing_slash", "submit_action_encoded"):
            with self.subTest(mutation=mutation):
                blocked_action = self._run_flow(confirm_questions=fixture_approvals, mutation=mutation)
                self.assertIsInstance(
                    blocked_action["error"], ApplicationValidationError)
                self.assertEqual(
                    blocked_action["application"]["state"], "SUBMISSION_UNCONFIRMED")
                self.assertEqual(
                    blocked_action["request_counts"], {"review": 1, "submit": 0})
                self.assertEqual(
                    blocked_action["receipt"], {"status": "not_found"})
                self.assertEqual(
                    blocked_action["attempts"][0]["state"], "SUBMISSION_UNCONFIRMED")
                self.assertEqual(
                    self._audits(blocked_action, "APPLICATION_SUBMITTED"), [])

    def test_independent_required_identity_contact_error_and_profile_gates(self):
        for mutation in ("required_empty", "review_tamper_name", "review_tamper_email",
                         "mandatory_error", "profile_denied"):
            with self.subTest(mutation=mutation):
                run = self._run_flow(mutation=mutation, confirm_questions=fixture_approvals)
                denied = mutation == "profile_denied"
                self.assertEqual(run["application"]["state"], "REVIEW_REQUIRED", run["error"])
                self.assertEqual(run["request_counts"], {"review": int(denied), "submit": 0})
                self.assertEqual(run["receipt"], {"status": "not_found"})
                self.assertEqual(self._audits(run, "SUBMITTING"), [])
                self.assertEqual(self._audits(run, "APPLICATION_SUBMITTED"), [])
                if denied:
                    self.assertIsNone(run["error"])
                    decision, = run["decisions"]
                    self.assertFalse(decision["allowed"])
                    self.assertIn("APPLICATION_RULES_DENIED", decision["reasons"])
                    rule, = self._audits(run, "APPLICATION_RULES_EVALUATED")
                    self.assertEqual((rule["source"], rule["decision"]), ("PROFILE", "DENIED"))
                    self.assertEqual(rule["outcomes"][0]["rule_id"], "minimum")
                    self.assertFalse(rule["outcomes"][0]["passed"])
                else:
                    self.assertEqual(run["decisions"], [])
                    self.assertIsInstance(run["error"], ApplicationValidationError)
                    if mutation in {"required_empty", "mandatory_error"}:
                        self.assertEqual(str(run["error"]), "Mock form validation failed")
                    else:
                        self.assertEqual(
                            str(run["error"]),
                            "Mock submitted payload validation failed")

    def test_readback_identity_gate_and_confirmation_required_field_gate(self):
        # Post-autofill identity/contact changes are rejected by the pre-click
        # readback validator itself, before the review payload guard can run.
        identity = self._run_flow(mutation="contact")
        self.assertIsInstance(identity["error"], ApplicationValidationError)
        self.assertEqual(
            str(identity["error"]), "Mock identity or contact validation failed")
        self.assertEqual(identity["application"]["state"], "REVIEW_REQUIRED")
        self.assertEqual(identity["request_counts"], {"review": 0, "submit": 0})
        self.assertEqual(identity["receipt"], {"status": "not_found"})
        self.assertEqual(self._audits(identity, "SUBMITTING"), [])
        self.assertEqual(self._audits(identity, "APPLICATION_SUBMITTED"), [])

        # An empty required field on the review/confirmation stage is rejected
        # by the confirmation validator before policy authorization or submit.
        confirmation = self._run_flow(mutation="confirmation_required_empty")
        self.assertIsInstance(confirmation["error"], ApplicationValidationError)
        self.assertEqual(
            str(confirmation["error"]), "Mock review validation failed")
        self.assertEqual(confirmation["application"]["state"], "REVIEW_REQUIRED")
        self.assertEqual(confirmation["request_counts"], {"review": 1, "submit": 0})
        self.assertEqual(confirmation["receipt"], {"status": "not_found"})
        self.assertEqual(confirmation["decisions"], [])
        self.assertEqual(self._audits(confirmation, "SUBMITTING"), [])
        self.assertEqual(self._audits(confirmation, "APPLICATION_SUBMITTED"), [])

    def test_mock_ats_blocks_payload_tampering_and_policy_denial(self):
        # 1/4/5/6: Click-time tampering of required answers or uploaded PDFs
        # must be rejected before the review POST reaches the mock ATS.
        for mutation in (
            "review_tamper_country",
            "review_tamper_remote",
            "review_tamper_resume",
            "review_tamper_cover",
        ):
            with self.subTest(mutation=mutation):
                blocked = self._run_flow(mutation=mutation, confirm_questions=fixture_approvals)
                self.assertIsInstance(blocked["error"], ApplicationValidationError)
                if mutation == "review_tamper_country":
                    self.assertEqual(len(blocked["requests"]), 1)
                    self.assertEqual(_multipart_fields(blocked["requests"][0])["country"], "Canada")
                    self.assertIn("payload validation failed", str(blocked["error"]))
                self.assertEqual(blocked["application"]["state"], "REVIEW_REQUIRED")
                self.assertEqual(blocked["request_counts"], {"review": 0, "submit": 0})
                self.assertEqual(blocked["receipt"], {"status": "not_found"})
                self.assertEqual(blocked["attempts"][0]["state"], "REVIEW_REQUIRED")
                self.assertEqual(self._audits(blocked, "SUBMITTING"), [])
                self.assertEqual(self._audits(blocked, "APPLICATION_SUBMITTED"), [])

        # 10: A denied authorization decision must stop cleanly at POLICY_GATE
        # before any submit click or SUBMITTING audit.
        denied = self._run_flow(mutation="policy_denied", confirm_questions=fixture_approvals)
        self.assertIsNone(denied["error"])
        self.assertEqual(len(denied["decisions"]), 1)
        self.assertFalse(denied["decisions"][0]["allowed"])
        self.assertEqual(denied["decisions"][0]["reasons"], ["POLICY_BLOCKED"])
        self.assertEqual(denied["application"]["state"], "REVIEW_REQUIRED")
        self.assertIn("POLICY_GATE", denied["application"]["trace"])
        self.assertEqual(denied["request_counts"], {"review": 1, "submit": 0})
        self.assertEqual(denied["receipt"], {"status": "not_found"})
        self.assertEqual(denied["attempts"][0]["state"], "REVIEW_REQUIRED")
        self.assertEqual(self._audits(denied, "SUBMITTING"), [])
        self.assertEqual(self._audits(denied, "APPLICATION_SUBMITTED"), [])


if __name__ == "__main__":
    unittest.main()
