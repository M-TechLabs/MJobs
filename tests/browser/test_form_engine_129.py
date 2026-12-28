"""Headless Chromium tests for MJ-REQ-128 (#129) live DOM analysis and review flow.

Proves what live DOM analysis extracts, what it deliberately suppresses
(label, nearby text, section heading, fieldset legend), and that unsafe or
missing text context fails closed and is held for human review.
"""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import update
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter
from services.applications.form_analysis import analyze_form_page
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company
from workers.tasks import execute_operation


ROOT = Path(__file__).resolve().parents[2]
GREENHOUSE_ROUTE = "https://boards.greenhouse.io/example/jobs/129128"


def _watch_form_events(page):
    page.evaluate("""() => {
      const form = document.querySelector('form');
      window.__formEngine129Events = {click: 0, input: 0, change: 0, submit: 0};
      for (const name of Object.keys(window.__formEngine129Events)) {
        form.addEventListener(name, event => {
          window.__formEngine129Events[name]++;
          if (name === 'submit') event.preventDefault();
        }, true);
      }
    }""")


def _form_snapshot(page):
    return page.evaluate("""() => {
      const form = document.querySelector('form');
      return {
        controls: Array.from(form.querySelectorAll('input,select,textarea')).map(node => ({
          id: node.id, name: node.name, value: node.value,
          checked: Boolean(node.checked), selectedIndex: node.selectedIndex,
        })),
        events: {...window.__formEngine129Events},
      };
    }""")


class FormEngine129BrowserTests(unittest.TestCase):
    def test_live_dom_extracts_safe_attributes_and_suppresses_text_context(self):
        html = """<!doctype html><html><body><form>
          <section><h2></h2>
            <fieldset><legend></legend>
              <label for="full-name"></label>
              <input id="full-name" name="full_name" type="text"
                     placeholder="Enter full name" aria-label="Applicant full name"
                     value="PRIVATE_NAME_VALUE">
              <p>PRIVATE_NEARBY_PARAGRAPH_TEXT</p>
              <span>PRIVATE_NEARBY_SPAN_TEXT</span>
              <label for="country"></label>
              <select id="country" name="country">
                <option value="private-us">United States</option>
                <option value="private-ca">Canada</option>
              </select>
              <label for="work_authorization"></label>
              <input id="work_authorization" name="work_authorization" type="text"
                     value="PRIVATE_WORK_AUTH_VALUE">
              <label for="api_token"></label>
              <input id="api_token" name="api_token" type="password"
                     value="PRIVATE_PASSWORD_VALUE">
            </fieldset>
          </section>
          <button type="submit">Submit</button>
        </form></body></html>"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(html, wait_until="load")
                _watch_form_events(page)
                before = _form_snapshot(page)

                result = analyze_form_page(page)
                after = _form_snapshot(page)
            finally:
                browser.close()

        self.assertEqual(result["status"], "PASS", result)
        self.assertIsNone(result["reason"])
        self.assertEqual(after, before)
        self.assertEqual(after["events"], {"click": 0, "input": 0, "change": 0, "submit": 0})

        by_id = {field["id"]: field for field in result["fields"]}
        full_name = by_id["full-name"]
        self.assertEqual(full_name["tag"], "input")
        self.assertEqual(full_name["name"], "full_name")
        self.assertEqual(full_name["placeholder"], "Enter full name")
        self.assertEqual(full_name["aria_label"], "Applicant full name")
        self.assertEqual(full_name["input_type"], "text")
        # Deliberately suppressed text context sources must remain empty/null.
        self.assertEqual(full_name["labels"], [])
        self.assertIsNone(full_name["nearby_text"])
        self.assertIsNone(full_name["section_heading"])
        self.assertIsNone(full_name["fieldset_legend"])

        self.assertEqual(by_id["country"]["options"], ["United States", "Canada"])
        self.assertEqual(by_id["work_authorization"]["sensitivity"], "SENSITIVE")
        self.assertEqual(by_id["api_token"]["sensitivity"], "CREDENTIAL")

        # Sensitive and credential fields hold the analysis for review.
        self.assertTrue(GreenhouseApplicationAdapter.requires_human_review(result))
        self.assertFalse(GreenhouseApplicationAdapter.requires_human_review(
            {"status": "PASS", "fields": [full_name]}))

        serialized = json.dumps(result, sort_keys=True)
        for suppressed in (
                "PRIVATE_NAME_VALUE", "PRIVATE_WORK_AUTH_VALUE",
                "PRIVATE_PASSWORD_VALUE", "private-us", "private-ca",
                "PRIVATE_NEARBY_PARAGRAPH_TEXT", "PRIVATE_NEARBY_SPAN_TEXT"):
            self.assertNotIn(suppressed, serialized)

    def test_live_dom_holds_unsafe_text_context_for_review(self):
        cases = (
            (
                "rendered_label",
                """<form><label for="field">SUPPRESSED_LABEL_CONTEXT</label>
                   <input id="field" name="field" type="text" value="PRIVATE_VAL"></form>""",
                ("SUPPRESSED_LABEL_CONTEXT", "PRIVATE_VAL"),
            ),
            (
                "nested_label_span",
                """<form><label for="field"><span>SUPPRESSED_NESTED_LABEL</span></label>
                   <input id="field" name="field" type="text" value="PRIVATE_VAL"></form>""",
                ("SUPPRESSED_NESTED_LABEL", "PRIVATE_VAL"),
            ),
            (
                "section_heading",
                """<form><section><h2>SUPPRESSED_HEADING_CONTEXT</h2>
                   <input id="field" name="field" type="text" value="PRIVATE_VAL"></section></form>""",
                ("SUPPRESSED_HEADING_CONTEXT", "PRIVATE_VAL"),
            ),
            (
                "fieldset_legend",
                """<form><fieldset><legend>SUPPRESSED_LEGEND_CONTEXT</legend>
                   <input id="field" name="field" type="text" value="PRIVATE_VAL"></fieldset></form>""",
                ("SUPPRESSED_LEGEND_CONTEXT", "PRIVATE_VAL"),
            ),
            (
                "later_section_heading",
                """<form><section><h2></h2><h2>SUPPRESSED_LATER_HEADING</h2>
                   <input id="field" name="field" type="text" value="PRIVATE_VAL"></section></form>""",
                ("SUPPRESSED_LATER_HEADING", "PRIVATE_VAL"),
            ),
            (
                "nested_fieldset_outer_legend",
                """<form><fieldset><legend>SUPPRESSED_OUTER_LEGEND</legend>
                   <fieldset><legend></legend>
                   <input id="field" name="field" type="text" value="PRIVATE_VAL"></fieldset></fieldset></form>""",
                ("SUPPRESSED_OUTER_LEGEND", "PRIVATE_VAL"),
            ),
            (
                "ambiguous_legends",
                """<form><fieldset><legend></legend><legend>SUPPRESSED_SECOND_LEGEND</legend>
                   <input id="field" name="field" type="text" value="PRIVATE_VAL"></fieldset></form>""",
                ("SUPPRESSED_SECOND_LEGEND", "PRIVATE_VAL"),
            ),
        )
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                for case_name, markup, markers in cases:
                    with self.subTest(case=case_name):
                        page = browser.new_page()
                        page.set_content(f"<!doctype html><html><body>{markup}</body></html>",
                                         wait_until="load")
                        _watch_form_events(page)
                        before = _form_snapshot(page)

                        result = analyze_form_page(page)
                        after = _form_snapshot(page)
                        page.close()

                        self.assertEqual(result, {
                            "status": "UNKNOWN",
                            "reason": "UNSAFE_TEXT_CONTEXT",
                            "fields": [],
                        })
                        self.assertTrue(GreenhouseApplicationAdapter.requires_human_review(result))
                        self.assertEqual(after, before)
                        serialized = json.dumps(result, sort_keys=True)
                        for marker in markers:
                            self.assertNotIn(marker, serialized)
            finally:
                browser.close()

    def test_live_dom_holds_missing_context_unidentifiable_control_for_review(self):
        cases = (
            ("empty_control", "<form><input type='text'></form>", ()),
            ("value_only_control",
             "<form><input type='text' value='PRIVATE_VALUE_ONLY'></form>",
             ("PRIVATE_VALUE_ONLY",)),
        )
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                for case_name, markup, markers in cases:
                    with self.subTest(case=case_name):
                        page = browser.new_page()
                        page.set_content(f"<!doctype html><html><body>{markup}</body></html>",
                                         wait_until="load")
                        _watch_form_events(page)
                        before = _form_snapshot(page)

                        result = analyze_form_page(page)
                        after = _form_snapshot(page)
                        page.close()

                        self.assertEqual(result, {
                            "status": "UNKNOWN",
                            "reason": "UNIDENTIFIABLE_CONTROL",
                            "fields": [],
                        })
                        self.assertTrue(GreenhouseApplicationAdapter.requires_human_review(result))
                        self.assertEqual(after, before)
                        serialized = json.dumps(result, sort_keys=True)
                        for marker in markers:
                            self.assertNotIn(marker, serialized)
            finally:
                browser.close()

    def test_static_duplicate_label_targets_match_real_dom_ownership_and_fail_closed(self):
        from services.applications.adapters.generic_html import GenericHTMLApplicationAdapter
        from services.applications.form_review import analyze_form_html

        cases = (
            (
                "disabled-first",
                '<form id="application">'
                '<fieldset disabled><legend>Archived contact</legend>'
                '<label for="contact">Social Security number</label>'
                '<input id="contact" name="archived_contact" type="text"></fieldset>'
                '<fieldset><legend>Current contact</legend>'
                '<label for="contact">Email</label>'
                '<input id="contact" name="current_contact" type="text" '
                'aria-label="Current contact"></fieldset>'
                '</form>',
                [
                    {"name": "archived_contact", "disabled": True,
                     "labels": ["Social Security number", "Email"]},
                    {"name": "current_contact", "disabled": False, "labels": []},
                ],
                "AMBIGUOUS_FIELD",
            ),
            (
                "enabled-first",
                '<form id="application">'
                '<fieldset><legend>Current contact</legend>'
                '<label for="contact">Email</label>'
                '<input id="contact" name="current_contact" type="text"></fieldset>'
                '<fieldset disabled><legend>Archived contact</legend>'
                '<label for="contact">Social Security number</label>'
                '<input id="contact" name="archived_contact" type="text"></fieldset>'
                '</form>',
                [
                    {"name": "current_contact", "disabled": False,
                     "labels": ["Email", "Social Security number"]},
                    {"name": "archived_contact", "disabled": True, "labels": []},
                ],
                "SENSITIVE_FIELD",
            ),
        )
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                for name, markup, ownership, review_reason in cases:
                    with self.subTest(case=name):
                        page.set_content(
                            f"<!doctype html><html><body>{markup}</body></html>",
                            wait_until="load",
                        )
                        observed = page.evaluate(
                            """() => Array.from(
                              document.querySelectorAll('input,select,textarea')
                            ).map(element => ({
                              name: element.name,
                              disabled: element.matches(':disabled'),
                              labels: Array.from(element.labels || [])
                                .map(label => label.textContent.trim()),
                            }))"""
                        )
                        self.assertEqual(observed, ownership)
                        review = analyze_form_html(
                            "greenhouse", markup, route_url=GREENHOUSE_ROUTE,
                        )
                        self.assertEqual(review["status"], "REVIEW_REQUIRED")
                        self.assertEqual(
                            review["reason"], "AMBIGUOUS_CONTROL_IDENTITY",
                        )
                        self.assertEqual(
                            [field["review_reason"] for field in review["fields"]],
                            [review_reason],
                        )
                        generic = GenericHTMLApplicationAdapter().analyze_form(
                            markup,
                        )
                        self.assertEqual(generic["status"], "UNKNOWN")
                        self.assertEqual(
                            generic["reason"], "AMBIGUOUS_CONTROL_IDENTITY",
                        )
                        self.assertEqual(
                            [field["review_reason"]
                             for field in generic["fields"]],
                            [review_reason],
                        )
                        self.assertNotIn(
                            "Social Security number", json.dumps(review),
                        )
                        self.assertNotIn(
                            "Social Security number", json.dumps(generic),
                        )
            finally:
                browser.close()

    def test_connected_review_flow_classifies_via_context_and_suppresses_text(self):
        self.assertTrue((ROOT / "apps/web/dist/index.html").is_file(),
                        "Build apps/web before running connected browser review test")
        suppressed_markers = (
            "SUPPRESSED_LABEL_FULL_NAME",
            "SUPPRESSED_NEARBY_HELP_TEXT",
            "Work authorization status",
            "Salary expectations",
            "PRIVATE_CURRENT_VALUE",
        )
        form_html = f"""<!doctype html><html><body><form>
          <label for="full_name">SUPPRESSED_LABEL_FULL_NAME</label>
          <input id="full_name" name="full_name" type="text" value="PRIVATE_CURRENT_VALUE">
          <p>SUPPRESSED_NEARBY_HELP_TEXT</p>
          <fieldset>
            <legend>Work authorization status</legend>
            <input id="status_q" name="status_q" type="text">
          </fieldset>
          <section>
            <h2>Salary expectations</h2>
            <input id="comp_q" name="comp_q" type="text">
          </section>
        </form></body></html>""".encode("utf-8")

        with tempfile.TemporaryDirectory(prefix="mjobs-form-engine-129-") as directory:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'form-engine-129.db').as_posix()}"
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            with fixture_server(close_connections=True) as fixture:
                discover(store, fixture, "fixture")
                job = next(row for row in store.jobs("fixture") if row["requisition"] == "B")
                verify_job_company(store, job)
                application_id = prepare(store, job["id"], "fixture", root)
            application = store.application(application_id)
            with store.engine.begin() as connection:
                connection.execute(update(m.routes).where(
                    m.routes.c.id == application["route_id"],
                ).values(
                    provider="greenhouse", tenant="example",
                    requisition="129128", url=GREENHOUSE_ROUTE,
                ))
                connection.execute(update(m.applications).where(
                    m.applications.c.id == application_id,
                ).values(target="REAL"))

            before_attempts = store.count("application_attempts")
            app = create_app(store, "http://127.0.0.1:1", root,
                             operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", access_log=False))
            thread = threading.Thread(
                target=run_owned_browser_server, args=(server,),
                kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            external_requests, errors = [], []
            try:
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated form-engine-129 API did not start")
                    time.sleep(0.02)

                class FixtureResponse:
                    url = GREENHOUSE_ROUTE
                    headers = {"content-type": "text/html; charset=utf-8"}
                    content = form_html

                class FixturePublicClient:
                    def __init__(self, website, check=None, total_timeout=None):
                        self.website = website
                        self.check = check

                    def allowed(self, url):
                        return url == GREENHOUSE_ROUTE

                    def get(self, url):
                        if url != GREENHOUSE_ROUTE:
                            raise AssertionError("Review worker requested an unexpected URL")
                        if self.check:
                            self.check()
                        return FixtureResponse()

                    def close(self):
                        pass

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context(viewport={"width": 1365, "height": 950})
                    context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external_requests.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.on("pageerror", lambda error: errors.append(str(error)))

                    page.goto(origin, wait_until="domcontentloaded")
                    page.get_by_role("navigation", name="Main navigation").get_by_role(
                        "button", name="Applications", exact=False).click()
                    pipeline = page.get_by_role("region", name="Application pipeline")
                    pipeline.get_by_role("button", name=job["title"], exact=False).click()

                    review = page.get_by_role("region", name="Application form review")
                    inspect = review.get_by_role(
                        "button", name="Inspect form fields (read-only)", exact=True)
                    expect(inspect).to_be_visible()

                    review_path = (
                        f"/profiles/fixture/applications/{application_id}/form-reviews")
                    with page.expect_response(lambda response:
                            response.request.method == "POST"
                            and urlsplit(response.url).path == review_path) as queued_response:
                        inspect.click()
                    queued = queued_response.value
                    self.assertEqual(queued.status, 202, queued.text())
                    request_id = queued.json()["request_id"]
                    operation_id = queued.json()["operation_id"]

                    with patch.dict(os.environ, {
                        "MJOBS_OPERATION_MODE": "FIXTURE",
                        "MJOBS_DATABASE_URL": database_url,
                        "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                        "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
                        "MJOBS_OUTPUT_DIR": str(root / "documents"),
                    }), patch("workers.tasks.PublicCompanyClient", FixturePublicClient):
                        result = execute_operation(operation_id)
                    self.assertEqual(result["status"], "COMPLETED", result)

                    fields_region = review.locator('[aria-label="Inspected form fields"]')
                    expect(fields_region).to_contain_text("full_name")
                    expect(fields_region).to_contain_text("status_q")
                    expect(fields_region).to_contain_text("comp_q")
                    expect(fields_region.locator("li").filter(has_text="status_q")).to_contain_text(
                        "Review required")
                    expect(fields_region.locator("li").filter(has_text="comp_q")).to_contain_text(
                        "Review required")
                    page_html = page.content()
                    for marker in suppressed_markers:
                        self.assertNotIn(marker, page_html)

                    durable = page.request.get(f"{origin}{review_path}/{request_id}")
                    self.assertEqual(durable.status, 200, durable.text())
                    payload = durable.json()
                    self.assertEqual(payload["state"], "COMPLETED")
                    self.assertEqual(payload["analysis"]["status"], "REVIEW_REQUIRED")
                    fields_by_name = {
                        field["name"]: field for field in payload["analysis"]["fields"]
                    }
                    self.assertIsNone(fields_by_name["full_name"]["review_reason"])
                    self.assertEqual(fields_by_name["status_q"]["review_reason"], "SENSITIVE_FIELD")
                    self.assertEqual(fields_by_name["comp_q"]["review_reason"], "SENSITIVE_FIELD")
                    durable_text = durable.text()
                    for marker in suppressed_markers:
                        self.assertNotIn(marker, durable_text)

                    page.reload(wait_until="domcontentloaded")
                    page.get_by_role("navigation", name="Main navigation").get_by_role(
                        "button", name="Applications", exact=False).click()
                    pipeline = page.get_by_role("region", name="Application pipeline")
                    pipeline.get_by_role("button", name=job["title"], exact=False).click()
                    review = page.get_by_role("region", name="Application form review")
                    fields_region = review.locator('[aria-label="Inspected form fields"]')
                    expect(fields_region.locator("li").filter(has_text="status_q")).to_contain_text(
                        "Review required")
                    expect(fields_region.locator("li").filter(has_text="comp_q")).to_contain_text(
                        "Review required")
                    reloaded_html = page.content()
                    for marker in suppressed_markers:
                        self.assertNotIn(marker, reloaded_html)

                    self.assertEqual(external_requests, [])
                    self.assertEqual(errors, [])
                    browser.close()
                self.assertEqual(store.count("application_attempts"), before_attempts)
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated form-engine-129 server must stop")


if __name__ == "__main__":
    unittest.main()
