"""Synthetic Chromium acceptance for reviewed resume workspace persistence/export."""
from importlib.util import find_spec
import copy
import json
import re
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]


class ResumeWorkspaceConnectedFlowTests(unittest.TestCase):
    def test_preview_review_save_history_and_exact_txt_download(self):
        if not (ROOT / "apps" / "web" / "dist" / "index.html").is_file():
            self.skipTest("NOT_RUN: build the web app before browser acceptance")
        if find_spec("playwright") is None or find_spec("sqlalchemy") is None:
            self.skipTest("NOT_RUN: local browser dependencies unavailable")
        from playwright.sync_api import expect, sync_playwright
        import uvicorn
        from apps.api.main import create_app
        from fixtures.browser_ports import bound_browser_socket
        from fixtures.mock_server import fixture_server
        from packages.persistence import models as m
        from packages.persistence.store import Store
        from services.discovery.pipeline import discover
        from tests.integration.test_spine import PROFILE

        with tempfile.TemporaryDirectory(prefix="mjobs-resume-workspace-browser-") as directory:
            output = Path(directory)
            store = Store(f"sqlite:///{(output / 'workspace.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profile = dict(PROFILE, id="resume-workspace-browser-profile", name="Synthetic Resume User", facts=[
                {"id":"approved-experience","kind":"experience","text":"Maintained approved production systems.","source":"synthetic browser fixture","verified":True,"user_approved":True,"confidence":100},
                {"id":"approved-linux","kind":"skill","text":"Linux administration.","source":"synthetic browser fixture","verified":True,"user_approved":True,"confidence":100},
                {"id":"approved-summary","kind":"summary","text":"Synthetic approved systems support summary.","source":"synthetic browser fixture","verified":True,"user_approved":True,"confidence":100},
            ])
            foreign = dict(PROFILE, id="resume-workspace-foreign-profile", name="Synthetic Foreign Resume User", facts=[
                {"id":"foreign-summary","kind":"summary","text":"Foreign synthetic database support summary.","source":"synthetic browser fixture","verified":True,"user_approved":True,"confidence":100},
            ])
            store.save_profile(profile)
            store.save_profile(foreign)
            original_facts = copy.deepcopy(store.profile(profile["id"])["facts"])
            foreign_facts = copy.deepcopy(store.profile(foreign["id"])["facts"])
            with fixture_server() as origin:
                discover(store, origin, profile["id"])
                discover(store, origin, foreign["id"])
            job = next(row for row in store.jobs(profile["id"]) if row["requisition"] == "A")
            foreign_job = next(row for row in store.jobs(foreign["id"]) if row["requisition"] == "A")
            with store.engine.begin() as connection:
                connection.execute(m.jobs.update().where(m.jobs.c.id == job["id"]).values(
                    skills=["Linux", "Kubernetes"],
                ))
            sock = bound_browser_socket()
            server_origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, "http://127.0.0.1:1", output, "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
            thread = threading.Thread(target=server.run, kwargs={"sockets":[sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("local API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context(accept_downloads=True)
                    external = []
                    captured_workspace_responses = {}
                    forwarded_workspace_bodies = {}
                    transport_fault = {"empty_sections_once": False}
                    workspace_paths = {
                        f"/profiles/{profile['id']}/jobs/{job['id']}/resume-workspace",
                        f"/profiles/{foreign['id']}/jobs/{foreign_job['id']}/resume-workspace",
                    }
                    preview_paths = {path + "/preview" for path in workspace_paths}
                    def local_only(route):
                        request = route.request
                        path = urlsplit(request.url).path
                        if urlsplit(request.url).netloc != urlsplit(server_origin).netloc:
                            external.append(request.url)
                            route.abort()
                        elif ((request.method in {"GET", "PUT"} and path in workspace_paths)
                              or (request.method == "POST" and path in preview_paths)):
                            # Forward each real local request once and retain its actual
                            # bytes before Chromium can discard the response body.
                            self.assertNotIn(request, captured_workspace_responses)
                            submitted = copy.deepcopy(request.post_data_json) if request.method in {"POST", "PUT"} else None
                            fetch_args = {"timeout": 8000, "max_redirects": 0, "max_retries": 0}
                            if (request.method == "PUT" and transport_fault["empty_sections_once"]
                                    and path == f"/profiles/{profile['id']}/jobs/{job['id']}/resume-workspace"):
                                transport_fault["empty_sections_once"] = False
                                submitted = dict(submitted, sections=[])
                                fetch_args["post_data"] = json.dumps(submitted)
                            forwarded_workspace_bodies[request] = submitted
                            forwarded = route.fetch(**fetch_args)
                            body = forwarded.body()
                            captured_workspace_responses[request] = (forwarded.status, body)
                            route.fulfill(response=forwarded, body=body)
                            forwarded.dispose()
                        else:
                            route.continue_()

                    def workspace_response_json(response, expected_status=200):
                        self.assertIn(response.request, captured_workspace_responses)
                        status, body = captured_workspace_responses[response.request]
                        self.assertEqual(response.status, status)
                        self.assertEqual(status, expected_status, body.decode("utf-8", errors="replace"))
                        return json.loads(body)
                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    workspace_requests = []
                    def record_workspace_request(request):
                        path = urlsplit(request.url).path
                        if "/resume-workspace" in path and request.method in {"POST", "PUT"}:
                            workspace_requests.append((request.method, path, request.post_data_json))
                    page.on("request", record_workspace_request)
                    page.goto(server_origin)
                    page.get_by_label("Active profile", exact=True).select_option(profile["id"])
                    page.get_by_role("navigation").get_by_role("button", name="Jobs", exact=False).click()
                    page.locator(".job-card").filter(has_text=job["title"]).first.click()
                    workspace = page.get_by_role("region", name="Resume workspace", exact=True)
                    expect(workspace).to_be_visible()
                    template_options = workspace.get_by_label("Resume template", exact=True).locator("option")
                    expect(template_options).to_have_count(3)
                    catalog_response = page.request.get(server_origin + "/resume-workspace/templates")
                    self.assertEqual(catalog_response.status, 200, catalog_response.text())
                    catalog = catalog_response.json()["templates"]
                    self.assertEqual(template_options.evaluate_all("options => options.map(option => option.value)"),
                                     [template["template_id"] for template in catalog])
                    catalog_versions = {template["template_id"]: template["version"] for template in catalog}

                    def preview_draft(editor):
                        path = f"/profiles/{profile['id']}/jobs/{job['id']}/resume-workspace/preview"
                        with page.expect_response(lambda response:
                                response.request.method == "POST" and urlsplit(response.url).path == path) as reply:
                            editor.get_by_role("button", name="Preview this resume", exact=True).click()
                        response = reply.value
                        response_body = workspace_response_json(response)
                        submitted = response.request.post_data_json
                        self.assertEqual(submitted["expected_template_version"], catalog_versions[submitted["template_id"]])
                        if "expected_workspace_version" in submitted:
                            self.assertEqual(response_body["base_workspace_version"],
                                             submitted["expected_workspace_version"])
                        coverage = editor.get_by_role("region", name="Keyword coverage analysis", exact=True)
                        expect(coverage).to_be_visible()
                        expect(coverage).to_contain_text("Linux: SUPPORTED · approved fact approved-linux")
                        expect(coverage).to_contain_text("Kubernetes: UNKNOWN")
                        expect(coverage).not_to_contain_text("Kubernetes: SUPPORTED")
                        preview_text = editor.locator("pre").first
                        expect(preview_text).to_contain_text("Maintained approved production systems.")
                        expect(preview_text).to_contain_text("Linux administration.")
                        expect(preview_text).not_to_contain_text("Kubernetes")
                        expect(editor.get_by_label("I reviewed this resume workspace preview", exact=True)).not_to_be_checked()
                        expect(editor.get_by_role("button", name="Save reviewed version", exact=True)).to_be_disabled()
                        return response.request.post_data_json, response_body

                    first_request, first_preview = preview_draft(workspace)
                    self.assertNotIn("expected_workspace_version", first_request)
                    preview_text = workspace.locator("pre").first
                    self.assertEqual(store.count("resume_workspace_revisions"), 0)
                    self.assertEqual(store.count("documents"), 0)
                    self.assertEqual(store.count("applications"), 0)
                    reviewed_text = preview_text.inner_text()
                    workspace.get_by_label("I reviewed this resume workspace preview", exact=True).check()
                    workspace.get_by_role("button", name="Save reviewed version", exact=True).click()
                    expect(workspace.get_by_text("Version 1", exact=False)).to_be_visible()
                    with page.expect_download() as downloaded:
                        workspace.get_by_role("link", name="Download TXT", exact=True).click()
                    txt_file = downloaded.value
                    self.assertEqual(Path(txt_file.path()).read_text(encoding="utf-8"), reviewed_text)
                    with page.expect_download() as downloaded:
                        workspace.get_by_role("link", name="Download DOCX", exact=True).click()
                    docx_file = downloaded.value
                    from docx import Document
                    import io
                    self.assertEqual([p.text for p in Document(io.BytesIO(Path(docx_file.path()).read_bytes())).paragraphs], reviewed_text.splitlines())
                    with page.expect_download() as downloaded:
                        workspace.get_by_role("link", name="Download PDF", exact=True).click()
                    pdf_file = downloaded.value
                    from pypdf import PdfReader
                    pdf_text = " ".join(page.extract_text() for page in PdfReader(pdf_file.path()).pages)
                    self.assertTrue(all(line in pdf_text for line in reviewed_text.splitlines()), pdf_text)
                    self.assertEqual(store.count("resume_workspace_revisions"), 1)
                    scoped_path = f"/profiles/{profile['id']}/jobs/{job['id']}/resume-workspace"
                    first_history = page.request.get(server_origin + scoped_path)
                    self.assertEqual(first_history.status, 200, first_history.text())
                    first_version = first_history.json()["current"]
                    self.assertEqual(first_version["rendered_text"], reviewed_text)
                    page.reload()
                    page.get_by_label("Active profile", exact=True).select_option(profile["id"])
                    page.get_by_role("navigation").get_by_role("button", name="Jobs", exact=False).click()
                    page.locator(".job-card").filter(has_text=job["title"]).first.click()
                    workspace = page.get_by_role("region", name="Resume workspace", exact=True)
                    expect(workspace.get_by_text("Version 1", exact=False)).to_be_visible()
                    # Recompute the unchanged default draft without restoring an earlier approval.
                    expect(workspace.get_by_role("button", name="Save reviewed version", exact=True)).to_be_disabled()
                    second_request, second_preview = preview_draft(workspace)
                    self.assertEqual(
                        {key: value for key, value in second_request.items()
                         if key != "expected_workspace_version"}, first_request)
                    self.assertEqual(second_request["expected_workspace_version"], 1)
                    self.assertEqual(second_preview["base_workspace_version"], 1)
                    for key in ("keyword_alignment", "source_refs", "rendered_text", "preview_fingerprint"):
                        self.assertEqual(second_preview[key], first_preview[key], key)
                    self.assertEqual(store.count("resume_workspace_revisions"), 1)

                    # Recover the archived connected layout assertions through
                    # the current draft-preview and explicit reviewed-save UI.
                    rows = workspace.locator(":scope > ol").first.locator(":scope > li")
                    expect(rows.locator("label")).to_have_text(["Summary", "Experience", "Skills"])
                    workspace.get_by_label("Resume template", exact=True).select_option(
                        "approved-skill-order-headings-v1")
                    expect(rows.locator("label")).to_have_text(["Summary", "Skills", "Experience"])
                    workspace.get_by_role("button", name="Move Skills up", exact=True).click()
                    expect(rows.locator("label")).to_have_text(["Skills", "Summary", "Experience"])
                    workspace.get_by_role("checkbox", name="Summary", exact=True).uncheck()
                    expect(workspace.get_by_role("checkbox", name="Summary", exact=True)).not_to_be_checked()
                    expect(workspace.get_by_label("I reviewed this resume workspace preview", exact=True)).to_have_count(0)
                    expect(workspace.get_by_role("button", name="Save reviewed version", exact=True)).to_be_disabled()
                    self.assertEqual(len([request for request in workspace_requests if request[0] == "PUT"]), 1)

                    layout_request, layout_preview = preview_draft(workspace)
                    expected_sections = [
                        {"section_id": "skill", "visible": True, "position": 0, "fact_ids": ["approved-linux"]},
                        {"section_id": "summary", "visible": False, "position": 1, "fact_ids": ["approved-summary"]},
                        {"section_id": "experience", "visible": True, "position": 2, "fact_ids": ["approved-experience"]},
                    ]
                    self.assertEqual(layout_request["template_id"], "approved-skill-order-headings-v1")
                    self.assertEqual(layout_request["sections"], expected_sections)
                    self.assertEqual(layout_preview["sections"], expected_sections)
                    self.assertEqual([section["section_id"] for section in layout_preview["rendered_sections"]],
                                     ["skill", "experience"])
                    self.assertEqual([fact["fact_id"] for fact in layout_preview["source_refs"]["facts"]],
                                     ["approved-linux", "approved-experience"])
                    self.assertEqual(layout_preview["keyword_alignment"]["selected_fact_ids"],
                                     ["approved-linux", "approved-experience"])
                    layout_text = workspace.locator("pre").first.inner_text()
                    self.assertEqual(layout_text, layout_preview["rendered_text"])
                    self.assertLess(layout_text.index("Linux administration."),
                                    layout_text.index("Maintained approved production systems."))
                    self.assertNotIn("Synthetic approved systems support summary.", layout_text)
                    self.assertEqual(store.count("resume_workspace_revisions"), 1)
                    self.assertEqual(len([request for request in workspace_requests if request[0] == "PUT"]), 1)
                    workspace.get_by_label("I reviewed this resume workspace preview", exact=True).check()
                    with page.expect_response(lambda response:
                            response.request.method == "PUT" and urlsplit(response.url).path == scoped_path) as reply:
                        workspace.get_by_role("button", name="Save reviewed version", exact=True).click()
                    saved_response = reply.value
                    saved_body = workspace_response_json(saved_response)
                    saved_request = saved_response.request.post_data_json
                    self.assertEqual(saved_request["expected_version"], 1)
                    self.assertEqual(saved_request["sections"], expected_sections)
                    self.assertEqual(saved_request["preview_fingerprint"], layout_preview["preview_fingerprint"])
                    self.assertTrue(saved_request["reviewed"])
                    second_version = saved_body["workspace_revision"]
                    self.assertEqual(second_version["version"], 2)
                    self.assertEqual(second_version["profile_id"], profile["id"])
                    self.assertEqual(second_version["job_id"], job["id"])
                    self.assertEqual(second_version["template_id"], layout_request["template_id"])
                    self.assertEqual(second_version["sections"], expected_sections)
                    self.assertEqual(second_version["rendered_text"], layout_text)
                    self.assertEqual(second_version["source_refs"], layout_preview["source_refs"])
                    expect(workspace.get_by_text("Version 2", exact=False)).to_be_visible()
                    workspace.get_by_text("Compare with version 1", exact=True).click()
                    expect(workspace.locator("details[open] pre")).to_contain_text(
                        "− Synthetic approved systems support summary.")
                    self.assertEqual(store.count("resume_workspace_revisions"), 2)
                    persisted = page.request.get(server_origin + scoped_path)
                    self.assertEqual(persisted.status, 200, persisted.text())
                    self.assertEqual(persisted.json()["versions"], [first_version, second_version])
                    self.assertEqual(persisted.json()["current"], second_version)

                    # Reload proves immutable history/diff persistence; it does
                    # not claim an editable historical-layout restore action.
                    page.reload()
                    page.get_by_label("Active profile", exact=True).select_option(profile["id"])
                    page.get_by_role("navigation").get_by_role("button", name="Jobs", exact=False).click()
                    page.locator(".job-card").filter(has_text=job["title"]).first.click()
                    workspace = page.get_by_role("region", name="Resume workspace", exact=True)
                    expect(workspace.get_by_text(re.compile(r"^Version 1 ·"))).to_be_visible()
                    expect(workspace.get_by_text("Version 2", exact=False)).to_be_visible()
                    expect(workspace.get_by_role("button", name="Save reviewed version", exact=True)).to_be_disabled()
                    workspace.get_by_text("Compare with version 1", exact=True).click()
                    expect(workspace.locator("details[open] pre")).to_contain_text(
                        "− Synthetic approved systems support summary.")

                    # A second mounted profile must have neither this history
                    # nor its source facts, and previewing it remains read-only.
                    foreign_path = f"/profiles/{foreign['id']}/jobs/{foreign_job['id']}/resume-workspace"
                    with page.expect_response(lambda response:
                            response.request.method == "GET" and urlsplit(response.url).path == foreign_path) as reply:
                        page.get_by_label("Active profile", exact=True).select_option(foreign["id"])
                        page.get_by_role("navigation").get_by_role("button", name="Jobs", exact=False).click()
                        page.locator(".job-card").filter(has_text=foreign_job["title"]).first.click()
                    foreign_history = reply.value
                    foreign_history_body = workspace_response_json(foreign_history)
                    self.assertIsNone(foreign_history_body["current"])
                    self.assertEqual(foreign_history_body["versions"], [])
                    workspace = page.get_by_role("region", name="Resume workspace", exact=True)
                    expect(workspace.get_by_text("Version 1", exact=False)).to_have_count(0)
                    expect(workspace.get_by_text("Version 2", exact=False)).to_have_count(0)
                    with page.expect_response(lambda response:
                            response.request.method == "POST" and urlsplit(response.url).path == foreign_path + "/preview") as reply:
                        workspace.get_by_role("button", name="Preview this resume", exact=True).click()
                    foreign_response = reply.value
                    foreign_preview = workspace_response_json(foreign_response)
                    self.assertEqual(foreign_preview["profile_id"], foreign["id"])
                    self.assertEqual(foreign_preview["job_id"], foreign_job["id"])
                    self.assertEqual([fact["fact_id"] for fact in foreign_preview["source_refs"]["facts"]],
                                     ["foreign-summary"])
                    expect(workspace.locator("pre").first).to_have_text(foreign_preview["rendered_text"])
                    expect(workspace.locator("pre").first).to_contain_text("Foreign synthetic database support summary.")
                    for fact in original_facts:
                        expect(workspace.locator("pre").first).not_to_contain_text(fact["text"])
                    expect(workspace.get_by_label("I reviewed this resume workspace preview", exact=True)).not_to_be_checked()
                    expect(workspace.get_by_role("button", name="Save reviewed version", exact=True)).to_be_disabled()
                    puts = [request for request in workspace_requests if request[0] == "PUT"]
                    self.assertEqual(len(puts), 2)
                    self.assertTrue(all(path == scoped_path for _, path, _ in puts))
                    self.assertEqual(store.count("resume_workspace_revisions"), 2)
                    self.assertEqual(store.profile(profile["id"])["facts"], original_facts)
                    self.assertEqual(store.profile(foreign["id"])["facts"], foreign_facts)
                    self.assertEqual(store.count("documents"), 0)
                    self.assertEqual(store.count("applications"), 0)
                    self.assertFalse(external, external)
                    # Recover stale current-profile rejection through the real editor,
                    # without changing facts or adding an automatic retry action.
                    page.get_by_label("Active profile", exact=True).select_option(profile["id"])
                    page.get_by_role("navigation").get_by_role("button", name="Jobs", exact=False).click()
                    page.locator(".job-card").filter(has_text=job["title"]).first.click()
                    workspace = page.get_by_role("region", name="Resume workspace", exact=True)
                    expect(workspace.get_by_text("Version 2", exact=False)).to_be_visible()
                    workspace.get_by_label("Resume template", exact=True).select_option(
                        "approved-fact-selection-headings-v1")
                    stale_request, stale_preview = preview_draft(workspace)
                    self.assertEqual(stale_request["template_id"], "approved-fact-selection-headings-v1")
                    workspace.get_by_label("I reviewed this resume workspace preview", exact=True).check()
                    old_profile = store.profile(profile["id"])
                    changed_profile = copy.deepcopy(old_profile)
                    changed_profile["facts"] = copy.deepcopy(profile["facts"])
                    changed_profile["name"] = "Synthetic Resume User Current"
                    store.save_profile(changed_profile, expected_version=old_profile["version"],
                                       require_expected_version=True)
                    current_profile = store.profile(profile["id"])
                    self.assertNotEqual(current_profile["version"], old_profile["version"])
                    def canonical_facts(rows):
                        return sorted(({key: value for key, value in row.items() if key not in {"id", "version"}}
                                       for row in rows), key=lambda row: row["fact_id"])
                    self.assertEqual(canonical_facts(current_profile["facts"]), canonical_facts(original_facts))
                    current_facts = copy.deepcopy(current_profile["facts"])
                    with page.expect_response(lambda response:
                            response.request.method == "PUT" and urlsplit(response.url).path == scoped_path) as reply:
                        workspace.get_by_role("button", name="Save reviewed version", exact=True).click()
                    stale_response = reply.value
                    stale_body = workspace_response_json(stale_response, expected_status=409)
                    self.assertEqual(stale_body["detail"]["code"], "RESUME_WORKSPACE_PROFILE_STALE")
                    self.assertEqual(stale_response.request.post_data_json["profile_version"], old_profile["version"])
                    expect(workspace.get_by_role("alert")).to_contain_text("Save could not be confirmed")
                    expect(workspace.get_by_role("button", name="Save reviewed version", exact=True)).to_be_disabled()
                    expect(workspace.get_by_text("Version 3", exact=False)).to_have_count(0)
                    self.assertEqual(store.count("resume_workspace_revisions"), 2)
                    rejected_history = page.request.get(server_origin + scoped_path)
                    self.assertEqual(rejected_history.status, 200, rejected_history.text())
                    self.assertEqual(rejected_history.json()["versions"], [first_version, second_version])

                    page.reload()
                    page.get_by_label("Active profile", exact=True).select_option(profile["id"])
                    page.get_by_role("navigation").get_by_role("button", name="Jobs", exact=False).click()
                    page.locator(".job-card").filter(has_text=job["title"]).first.click()
                    workspace = page.get_by_role("region", name="Resume workspace", exact=True)
                    expect(workspace.get_by_text("Version 2", exact=False)).to_be_visible()
                    fresh_request, fresh_preview = preview_draft(workspace)
                    self.assertEqual(fresh_request["expected_profile_version"], current_profile["version"])
                    self.assertEqual(fresh_preview["profile_version"], current_profile["version"])
                    self.assertNotEqual(fresh_preview["preview_fingerprint"], stale_preview["preview_fingerprint"])
                    self.assertEqual(store.count("resume_workspace_revisions"), 2)
                    workspace.get_by_label("I reviewed this resume workspace preview", exact=True).check()

                    # Corrupt one real transport body only; retain the valid UI intent
                    # so explicit reconciliation and retry can prove its stable ID.
                    transport_fault["empty_sections_once"] = True
                    with page.expect_response(lambda response:
                            response.request.method == "PUT" and urlsplit(response.url).path == scoped_path) as reply:
                        workspace.get_by_role("button", name="Save reviewed version", exact=True).click()
                    malformed_response = reply.value
                    workspace_response_json(malformed_response, expected_status=422)
                    self.assertFalse(transport_fault["empty_sections_once"])
                    valid_intent = malformed_response.request.post_data_json
                    self.assertTrue(valid_intent["sections"])
                    malformed_wire_body = forwarded_workspace_bodies[malformed_response.request]
                    self.assertEqual(malformed_wire_body, dict(valid_intent, sections=[]))
                    self.assertEqual(valid_intent["profile_version"], current_profile["version"])
                    self.assertEqual(valid_intent["expected_version"], 2)
                    self.assertEqual(valid_intent["preview_fingerprint"], fresh_preview["preview_fingerprint"])
                    expect(workspace.get_by_role("alert")).to_contain_text("Save could not be confirmed")
                    expect(workspace.get_by_role("button", name="Save reviewed version", exact=True)).to_be_disabled()
                    expect(workspace.get_by_text("Version 3", exact=False)).to_have_count(0)
                    self.assertEqual(store.count("resume_workspace_revisions"), 2)
                    before_reconcile_puts = len([request for request in workspace_requests if request[0] == "PUT"])
                    with page.expect_response(lambda response:
                            response.request.method == "GET" and urlsplit(response.url).path == scoped_path) as reply:
                        workspace.get_by_role("button", name="Reload workspace", exact=True).click()
                    reconciled = workspace_response_json(reply.value)
                    self.assertEqual(reconciled["versions"], [first_version, second_version])
                    expect(workspace.get_by_role("button", name="Save reviewed version", exact=True)).to_be_enabled()
                    self.assertEqual(len([request for request in workspace_requests if request[0] == "PUT"]),
                                     before_reconcile_puts)
                    self.assertEqual(store.count("resume_workspace_revisions"), 2)
                    with page.expect_response(lambda response:
                            response.request.method == "PUT" and urlsplit(response.url).path == scoped_path) as reply:
                        workspace.get_by_role("button", name="Save reviewed version", exact=True).click()
                    retry_response = reply.value
                    retried = workspace_response_json(retry_response)
                    self.assertEqual(retry_response.request.post_data_json, valid_intent)
                    self.assertEqual(forwarded_workspace_bodies[retry_response.request], valid_intent)
                    third_version = retried["workspace_revision"]
                    self.assertEqual(third_version["version"], 3)
                    self.assertEqual(third_version["profile_version"], current_profile["version"])
                    self.assertEqual(third_version["preview_fingerprint"], fresh_preview["preview_fingerprint"])
                    expect(workspace.get_by_text("Version 3", exact=False)).to_be_visible()
                    expect(workspace.get_by_label("I reviewed this resume workspace preview", exact=True)).not_to_be_checked()
                    expect(workspace.get_by_role("button", name="Save reviewed version", exact=True)).to_be_disabled()
                    final_history = page.request.get(server_origin + scoped_path)
                    self.assertEqual(final_history.status, 200, final_history.text())
                    self.assertEqual(final_history.json()["versions"], [first_version, second_version, third_version])
                    self.assertEqual(final_history.json()["current"], third_version)
                    puts = [request for request in workspace_requests if request[0] == "PUT"]
                    self.assertEqual(len(puts), 5)
                    self.assertTrue(all(path == scoped_path for _, path, _ in puts))
                    self.assertEqual(store.count("resume_workspace_revisions"), 3)
                    self.assertEqual(store.profile(profile["id"])["facts"], current_facts)
                    self.assertEqual(store.profile(foreign["id"])["facts"], foreign_facts)
                    self.assertEqual(store.count("documents"), 0)
                    self.assertEqual(store.count("applications"), 0)
                    self.assertFalse(external, external)
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
