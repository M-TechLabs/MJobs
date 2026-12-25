"""Headless browser fixture for MJ-REF-057 companion cover and resume tailoring.

Serves the source side panel inside a synthetic untrusted employer page and
mocks only the local MJobs HTTP API and Chrome extension APIs. No backend,
extension install, employer network access, or external submission occurs.
"""
import asyncio
import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import async_playwright, expect


ROOT = Path(__file__).resolve().parents[2]
EXTENSION = ROOT / "apps" / "browser-companion"
ORIGIN = "http://127.0.0.1:12891"
PROFILE_VERSION = "c" * 64
JOB_FINGERPRINT = "e" * 64
COVER_FINGERPRINT = "d" * 64


def test_companion_cover_and_resume_tailoring_preserves_job_and_version_identity():
    asyncio.run(asyncio.wait_for(_exercise_tailoring(), timeout=90))


def _fact_fingerprint(row):
    snapshot = {key: row.get(key) for key in (
        "fact_id", "kind", "text", "source", "confidence", "verified", "user_approved",
    )}
    return hashlib.sha256(
        json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


async def _exercise_tailoring():
    facts = [
        {"fact_id": "fact-sum", "id": "fact-sum", "kind": "summary", "source": "resume_upload",
         "text": "Ships reliable services", "confidence": 92, "verified": True, "user_approved": True},
        {"fact_id": "fact-skill", "id": "fact-skill", "kind": "skill", "source": "resume_upload",
         "text": "TypeScript and Python", "confidence": 90, "verified": True, "user_approved": True},
    ]
    facts_by_id = {fact["fact_id"]: fact for fact in facts}
    profile = {"id": "fixture", "name": "Synthetic Applicant", "version": PROFILE_VERSION, "facts": facts}
    job = {
        "id": "job-7", "title": "Systems Engineer", "company": "Example Employer",
        "alignment_fingerprint": JOB_FINGERPRINT,
        "cover_letter_preview_fingerprint": COVER_FINGERPRINT,
    }
    initial_sections = [
        {"section_id": "summary", "visible": True, "position": 0, "fact_ids": ["fact-sum"]},
        {"section_id": "skill", "visible": True, "position": 1, "fact_ids": ["fact-skill"]},
    ]
    workspace = {
        "current": {
            "id": "rev-2", "profile_id": "fixture", "job_id": "job-7", "version": 2,
            "profile_version": PROFILE_VERSION, "job_fingerprint": JOB_FINGERPRINT,
            "template_id": "verified-headings-v1", "sections": initial_sections,
            "preview_fingerprint": "2" * 64, "created_at": "2026-12-24T00:00:00Z",
        },
        "versions": [],
    }
    workspace["versions"].append(workspace["current"])
    api_calls, external, errors, injections = [], [], [], []
    cover_bodies, cover_review_bodies, preview_bodies, put_bodies = [], [], [], []
    preview_by_fingerprint = {}
    app_id = "1" * 64
    other_app_id = "9" * 64
    reviewed_cover_doc_id = "2" * 64
    cover_application = {
        "id": app_id, "profile_id": "fixture", "job_id": "job-7",
        "profile_version": PROFILE_VERSION, "document_version": 1, "state": "PREPARED",
    }
    application_documents = []
    last_cover_preview = None

    form = """<!doctype html><title>Systems Engineer</title>
    <style>body{display:flex;gap:20px}iframe{width:480px;height:1200px}form{width:420px}</style>
    <img src=x alt="" onerror="window.__pageCompromised=true">
    <script type="application/ld+json">{
      "@context": "https://schema.org", "@type": "JobPosting",
      "title": "Systems Engineer", "hiringOrganization": {"name": "Example Employer"},
      "jobLocation": {"address": {"addressLocality": "Remote"}},
      "description": "<p>Build durable services</p><img src=x onerror=window.__pageCompromised=true>"
    }</script>
    <form id="application">
      <label>Name<input id="name" autocomplete="name"></label>
      <button type="submit">Submit application</button>
    </form>
    <iframe id="companion" title="Companion fixture" src="/companion/sidepanel.html"></iframe>
    <script>
      window.__pageCompromised=false; window.fixtureEvents=[]; window.fixtureSubmits=0;
      for(const kind of ['input','change']) document.querySelector('#application').addEventListener(kind,
        event=>window.fixtureEvents.push([event.target.id,kind]));
      document.querySelector('#application').addEventListener('submit',event=>{event.preventDefault();window.fixtureSubmits+=1;});
    </script>"""

    def ok(body):
        return {"status": 200, "content_type": "application/json", "body": json.dumps(body)}

    def cover_preview(body):
        facts_out = []
        for fact in facts:
            facts_out.append({
                "fact_id": fact["fact_id"], "kind": fact["kind"], "source": fact["source"],
                "verified": True, "user_approved": True, "confidence": fact["confidence"],
                "sha256": _fact_fingerprint(fact), "matched_terms": ["TypeScript"],
            })
        return {
            "schema_version": 1, "status": "READY",
            "preview_text": f"Dear hiring manager ({body['style']}, {body['length']}),\nI build reliable services with TypeScript and Python.",
            "profile_id": "fixture", "profile_version": body["expected_profile_version"],
            "job_id": "job-7", "job_fingerprint": body["expected_job_fingerprint"],
            "fact_ids": [fact["fact_id"] for fact in facts],
            "source_fact_ids": [fact["fact_id"] for fact in facts],
            "source_fact_fingerprints": {fact["fact_id"]: _fact_fingerprint(fact) for fact in facts},
            "source_facts": facts_out,
            "matched_terms": {fact["fact_id"]: ["TypeScript"] for fact in facts},
            "responsibilities": ["Build reliable services"], "skills": ["TypeScript", "Python"],
            "skill_strengths": {"TypeScript": "REQUIRED", "Python": "PREFERRED"},
            "company_identity": "SOURCE_LISTED", "company_context": None,
            "company_claims": [],
            "company_context_evidence": {"included": False}, "company_context_caveat": "",
            "job_evidence": {}, "style": body["style"], "length": body["length"],
            "read_only": True, "document_created": False,
        }

    def revision_preview(version):
        refs = [{
            "fact_id": fact["fact_id"], "source": fact["source"], "kind": fact["kind"],
            "profile_version": PROFILE_VERSION, "fact_fingerprint": _fact_fingerprint(fact),
        } for fact in facts]
        return {
            "profile_id": "fixture", "job_id": "job-7", "workspace_version": version,
            "profile_version": PROFILE_VERSION, "job_fingerprint": JOB_FINGERPRINT,
            "template": {"version": "1"},
            "preview_text": f"Saved summary v{version}\nSaved skill v{version}",
            "rendered_sections": [], "source_refs": {"facts": refs},
            "read_only": True, "text_only": True, "document_generated": False,
        }

    def draft_preview(body):
        sections = [
            {"section_id": section["section_id"], "visible": section["visible"],
             "position": index, "fact_ids": list(section["fact_ids"])}
            for index, section in enumerate(body["sections"])
        ]
        refs, visible_ids = [], []
        for section in sections:
            if not section["visible"]:
                continue
            for fact_id in section["fact_ids"]:
                if fact_id not in visible_ids:
                    visible_ids.append(fact_id)
                fact = facts_by_id[fact_id]
                refs.append({
                    "fact_id": fact["fact_id"], "source": fact["source"], "kind": fact["kind"],
                    "profile_version": PROFILE_VERSION, "fact_fingerprint": _fact_fingerprint(fact),
                })
        rendered_text = "\n".join(
            f"{'Skills' if section['section_id'] == 'skill' else 'Summary'}: "
            + " | ".join(facts_by_id[fact_id]["text"] for fact_id in section["fact_ids"])
            for section in sections if section["visible"]
        )
        material = {
            "profile_id": "fixture", "profile_version": PROFILE_VERSION,
            "job_id": "job-7", "job_fingerprint": JOB_FINGERPRINT,
            "template_id": body["template_id"], "template_version": body["expected_template_version"],
            "sections": sections, "rendered_text": rendered_text,
            "source_refs": {"facts": refs},
        }
        fingerprint = hashlib.sha256(
            json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        response = {
            **material,
            "preview_fingerprint": fingerprint,
            "rendered_sections": [
                {"section_id": section["section_id"], "heading": section["section_id"],
                 "fact_ids": list(section["fact_ids"]),
                 "text": "\n".join(facts_by_id[fact_id]["text"] for fact_id in section["fact_ids"])}
                for section in sections if section["visible"]
            ],
            "keyword_alignment": {"matches": {}, "unmatched": {"skills": [], "responsibilities": []},
                                  "selected_fact_ids": visible_ids, "analysis_only": True},
            "read_only": True, "text_only": True, "ats_safe": True, "document_generated": False,
        }
        if "expected_workspace_version" in body:
            response["base_workspace_version"] = body["expected_workspace_version"]
        preview_by_fingerprint[fingerprint] = response
        return response

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 1200, "height": 1400})
        page = await context.new_page()
        page.set_default_timeout(10000)
        page.on("pageerror", lambda error: errors.append(str(error)))

        async def route_request(route):
            nonlocal last_cover_preview
            url = urlsplit(route.request.url)
            if url.netloc != urlsplit(ORIGIN).netloc:
                external.append(route.request.url)
                await route.abort()
                return
            method = route.request.method
            if url.path == "/employer":
                await route.fulfill(content_type="text/html", body=form)
                return
            if url.path == "/x":
                await route.fulfill(status=404, content_type="text/plain", body="not found")
                return
            if url.path.startswith("/companion/"):
                name = url.path.removeprefix("/companion/")
                assert name in {"sidepanel.html", "sidepanel.css", "sidepanel.js", "core.js", "draft-review.js"}
                content_type = {".html": "text/html", ".css": "text/css", ".js": "application/javascript"}[Path(name).suffix]
                await route.fulfill(content_type=content_type, body=(EXTENSION / name).read_text(encoding="utf-8"))
                return
            body = json.loads(route.request.post_data) if route.request.post_data else None
            api_calls.append((method, url.path, body))
            if url.path == "/profiles":
                assert method == "GET"
                await route.fulfill(**ok({"profiles": [{"id": "fixture", "name": "Synthetic Applicant"}]}))
            elif url.path == "/profiles/fixture":
                assert method == "GET"
                await route.fulfill(**ok(profile))
            elif url.path == "/profiles/fixture/document-library":
                assert method == "GET"
                await route.fulfill(**ok({"uploaded": [], "generated": []}))
            elif url.path == "/jobs":
                assert method == "GET" and url.query.startswith("title=Systems")
                await route.fulfill(**ok({"jobs": [{"id": "job-7", "title": "Systems Engineer", "company": "Example Employer"}]}))
            elif url.path == "/jobs/job-7":
                assert method == "GET" and url.query == "profile_id=fixture"
                await route.fulfill(**ok(job))
            elif url.path == "/profiles/fixture/jobs/job-7/cover-letter-preview":
                assert method == "POST"
                assert body["expected_profile_version"] == PROFILE_VERSION
                assert body["expected_job_fingerprint"] == COVER_FINGERPRINT
                cover_bodies.append(body)
                preview_payload = cover_preview(body)
                last_cover_preview = preview_payload
                await route.fulfill(**ok(preview_payload))
            elif url.path == "/applications":
                assert method == "GET" and url.query == "profile_id=fixture"
                await route.fulfill(**ok({"applications": [
                    cover_application,
                    {"id": other_app_id, "profile_id": "fixture", "job_id": "other-job",
                     "profile_version": PROFILE_VERSION, "document_version": 1, "state": "PREPARED"},
                    {"id": "8" * 64, "profile_id": "fixture", "job_id": "job-7",
                     "profile_version": PROFILE_VERSION, "document_version": 1, "state": "SUBMITTED"},
                ]}))
            elif url.path == f"/profiles/fixture/applications/{app_id}":
                assert method == "GET"
                await route.fulfill(**ok(cover_application))
            elif url.path == f"/profiles/fixture/applications/{app_id}/documents":
                assert method == "GET"
                await route.fulfill(**ok({"documents": application_documents}))
            elif url.path == f"/profiles/fixture/applications/{app_id}/cover-letter-reviews":
                assert method == "POST"
                cover_review_bodies.append(body)
                assert last_cover_preview is not None
                generated_text = last_cover_preview["preview_text"]
                reviewed_text = body["reviewed_text"]
                assert isinstance(reviewed_text, str) and reviewed_text.strip()
                preview_sha = hashlib.sha256(reviewed_text.encode("utf-8")).hexdigest()
                generated_sha = hashlib.sha256(generated_text.encode("utf-8")).hexdigest()
                assert body["preview_sha256"] == preview_sha
                assert body["expected_profile_version"] == PROFILE_VERSION
                assert body["expected_job_fingerprint"] == COVER_FINGERPRINT
                assert body["expected_base_document_version"] == 1
                assert body["style"] == last_cover_preview["style"]
                assert body["length"] == last_cover_preview["length"]
                sha_map = {
                    "docx": "3" * 64,
                    "pdf": "4" * 64,
                    "txt": hashlib.sha256((reviewed_text + "\n").encode("utf-8")).hexdigest(),
                }
                application_documents.append({
                    "id": reviewed_cover_doc_id, "kind": "cover-letter", "version": 2,
                    "application_id": app_id, "profile_id": "fixture", "job_id": "job-7",
                    "profile_version": PROFILE_VERSION,
                    "preview_text": reviewed_text, "preview_error": None,
                    "avoid_list_error": None, "missing_fact_ids": [],
                    "files": {
                        "docx": f"{PROFILE_VERSION}/reviewed-{reviewed_cover_doc_id}/cover-letter.docx",
                        "pdf": f"{PROFILE_VERSION}/reviewed-{reviewed_cover_doc_id}/cover-letter.pdf",
                        "txt": f"{PROFILE_VERSION}/reviewed-{reviewed_cover_doc_id}/cover-letter.txt",
                    },
                    "sha256": sha_map,
                    "generation_context": {
                        "review_status": "APPROVED", "base_document_version": 1,
                        "user_edited": True, "edited_text_sha256": preview_sha,
                        "generated_preview_sha256": generated_sha,
                        "profile_id": "fixture", "profile_version": PROFILE_VERSION,
                        "job_id": "job-7", "job_fingerprint": COVER_FINGERPRINT,
                        "reviewed_preview_sha256": preview_sha,
                        "approval_request_id": body["request_id"],
                        "style": body["style"], "length": body["length"],
                    },
                })
                await route.fulfill(status=201, content_type="application/json", body=json.dumps({
                    "application_id": app_id, "document_id": reviewed_cover_doc_id,
                    "base_document_version": 1, "version": 2,
                    "preview_sha256": preview_sha, "sha256": sha_map, "replayed": False,
                }))
            elif url.path == "/resume-workspace/templates":
                assert method == "GET"
                await route.fulfill(**ok({"templates": [{
                    "template_id": "verified-headings-v1", "version": "1", "display_name": "Classic",
                    "layout": {"section_order": ["summary", "experience", "skill", "education", "certification", "project"]},
                }]}))
            elif url.path == "/profiles/fixture/jobs/job-7/resume-workspace/revision-preview":
                assert method == "POST"
                await route.fulfill(**ok(revision_preview(body["workspace_version"])))
            elif url.path == "/profiles/fixture/jobs/job-7/resume-workspace/preview":
                assert method == "POST"
                preview_bodies.append(body)
                await route.fulfill(**ok(draft_preview(body)))
            elif url.path == "/profiles/fixture/jobs/job-7/resume-workspace" and method == "PUT":
                put_bodies.append(body)
                assert body["reviewed"] is True
                version = (body["expected_version"] or 0) + 1
                preview = preview_by_fingerprint[body["preview_fingerprint"]]
                row = {
                    "id": f"rev-{version}", "profile_id": "fixture", "job_id": "job-7", "version": version,
                    "profile_version": body["profile_version"], "job_fingerprint": body["job_fingerprint"],
                    "template_id": body["template_id"], "sections": body["sections"],
                    "preview_fingerprint": body["preview_fingerprint"], "request_id": body["request_id"],
                    "rendered_text": preview["rendered_text"], "source_refs": preview["source_refs"],
                    "created_at": "2026-12-24T00:00:00Z",
                }
                workspace["current"] = row
                workspace["versions"].append(row)
                await route.fulfill(**ok({"workspace_revision": row, "replayed": False}))
            elif url.path == "/profiles/fixture/jobs/job-7/resume-workspace":
                assert method == "GET"
                await route.fulfill(**ok({"profile_id": "fixture", "job_id": "job-7",
                                          "current": workspace["current"], "versions": workspace["versions"]}))
            else:
                raise AssertionError(f"Unexpected fixture route: {method} {url.path}")

        await context.route("**/*", route_request)

        async def inject(_source, request):
            injections.append(request)
            target = request["target"]
            assert target["tabId"] == 7
            result = await page.evaluate(
                "request => (0, eval)('(' + request.source + ')')(...(request.args || []))", request)
            return [{"frameId": 0, "documentId": "owned-fixture-document", "result": result}]

        await context.expose_binding("fixtureInject", inject)
        await context.add_init_script(f"""
            const local={{}}, session={{}};
            window.fixtureStorage={{local,session}};
            window.fixturePermissionGranted=false;
            window.fixtureTab={{id:7,url:{json.dumps(ORIGIN + '/employer')},incognito:false}};
            const storage=target=>({{get:async key=>({{[key]:target[key]}}),set:async values=>Object.assign(target,values),
              remove:async key=>{{delete target[key];}}}});
            window.chrome={{permissions:{{request:async()=>window.fixturePermissionGranted}},
              storage:{{local:storage(local),session:storage(session)}},
              tabs:{{query:async()=>[window.fixtureTab]}},
              scripting:{{executeScript:async options=>window.fixtureInject({{target:options.target,world:options.world,
                args:options.args,source:options.func.toString()}})}}}};
        """)

        try:
            await page.goto(ORIGIN + "/employer", wait_until="domcontentloaded")
            panel = page.frame_locator("#companion")
            companion = None
            for _ in range(100):
                companion = page.frame(url=ORIGIN + "/companion/sidepanel.html")
                if companion is not None:
                    break
                await page.wait_for_timeout(50)
            assert companion is not None
            assert api_calls == [] and injections == []
            await panel.get_by_label("MJobs API origin", exact=True).fill(ORIGIN)
            await panel.get_by_role("button", name="Connect", exact=True).click()
            await expect(panel.locator("#status")).to_contain_text("was not granted")
            assert api_calls == []
            await companion.evaluate("window.fixturePermissionGranted = true")
            await panel.get_by_role("button", name="Connect", exact=True).click()
            await expect(panel.locator("#status")).to_contain_text("Connected to the local MJobs API")
            await panel.get_by_label("Career profile", exact=True).select_option("fixture")
            await expect(panel.locator("#materials-summary")).to_contain_text("0 uploaded")
            await expect(panel.locator("#cover-preview-button")).to_be_disabled()
            await expect(panel.locator("#resume-edit-load-button")).to_be_disabled()

            await companion.evaluate("window.fixtureTab.url = 'chrome://settings'")
            await panel.get_by_role("button", name="Capture current page", exact=True).click()
            await expect(panel.locator("#status")).to_contain_text("does not allow capture")
            assert injections == []
            await companion.evaluate("window.fixtureTab.url = %s" % json.dumps(ORIGIN + "/employer"))
            await panel.get_by_role("button", name="Capture current page", exact=True).click()
            await expect(panel.locator("#job-title")).to_have_value("Systems Engineer")
            await expect(panel.locator("#match-button")).to_be_enabled()
            await panel.get_by_role("button", name="Check for an existing MJobs job", exact=True).click()
            await expect(panel.locator("#resolution-result")).to_contain_text("Exact canonical match")
            assert len(injections) == 1
            await expect(panel.locator("#cover-preview-button")).to_be_enabled()
            await expect(panel.locator("#resume-edit-load-button")).to_be_enabled()
            assert not any(path.endswith("cover-letter-preview") or "resume-workspace" in path
                           for _, path, _ in api_calls)

            await panel.get_by_role("button", name="Load cover letter draft", exact=True).click()
            await expect(panel.locator("#cover-result")).to_be_visible()
            await expect(panel.locator("#cover-after")).to_contain_text("professional, normal")
            await expect(panel.locator("#cover-facts")).to_contain_text("fact-sum")
            await expect(panel.locator("#cover-facts")).to_contain_text("2 approved facts verified")
            await expect(panel.locator("#cover-diff")).to_contain_text("No earlier preview to compare.")
            first_cover = await panel.locator("#cover-after").text_content()
            await panel.get_by_label("Cover letter style", exact=True).select_option("warm")
            await panel.get_by_label("Cover letter length", exact=True).select_option("concise")
            await panel.get_by_role("button", name="Load cover letter draft", exact=True).click()
            await expect(panel.locator("#cover-after")).to_contain_text("warm, concise")
            await expect(panel.locator("#cover-before")).to_have_text(first_cover)
            await expect(panel.locator("#cover-diff")).to_contain_text("\u2212 Dear hiring manager")
            await expect(panel.locator("#cover-diff")).to_contain_text("+ Dear hiring manager")
            assert [(body["style"], body["length"]) for body in cover_bodies] == [
                ("professional", "normal"), ("warm", "concise"),
            ]
            assert all(body["expected_profile_version"] == PROFILE_VERSION
                       and body["expected_job_fingerprint"] == COVER_FINGERPRINT
                       for body in cover_bodies)
            assert not any(path.endswith("cover-letter-reviews") or "/applications" in path
                           for _, path, _ in api_calls)
            assert not any(method in {"PUT", "DELETE", "PATCH"} for method, _, _ in api_calls)
            panel_text = await page.frame(url=ORIGIN + "/companion/sidepanel.html").locator("body").inner_text()
            assert "onerror" not in panel_text and "__pageCompromised" not in panel_text

            second_cover = await panel.locator("#cover-after").text_content()
            await expect(panel.locator("#cover-editor")).to_have_value(second_cover)
            await expect(panel.locator("#cover-edit-preview-button")).to_be_enabled()
            edited_cover = f"{second_cover}\n\nTypeScript and Python"
            await panel.locator("#cover-editor").fill(edited_cover)
            await panel.get_by_role("button", name="Preview edited draft", exact=True).click()
            await expect(panel.locator("#cover-before")).to_have_text(second_cover)
            await expect(panel.locator("#cover-after")).to_have_text(edited_cover)
            await expect(panel.locator("#cover-diff")).to_contain_text("+ TypeScript and Python")
            await expect(panel.locator("#cover-edit-status")).to_contain_text("Edited draft preview ready.")

            await panel.get_by_role("button", name="Load existing application to save", exact=True).click()
            await expect(panel.locator("#cover-approval-fields")).to_be_visible()
            options = await panel.locator("#cover-application-select option").evaluate_all(
                "els => els.map(el => el.value)")
            assert options == [app_id]
            await expect(panel.locator("#cover-save-button")).to_be_disabled()
            assert cover_review_bodies == []
            await panel.locator("#cover-reviewed").check()
            await expect(panel.locator("#cover-save-button")).to_be_enabled()
            await panel.get_by_role("button", name="Approve and save reviewed cover letter", exact=True).click()
            await expect(panel.locator("#cover-save-status")).to_contain_text(
                "Approved and saved reviewed cover letter revision 2")
            await expect(panel.locator("#cover-save-status")).to_contain_text(app_id)
            assert len(cover_review_bodies) == 1
            assert cover_review_bodies[0]["request_id"].startswith("cover-letter-review:")
            assert cover_review_bodies[0]["style"] == "warm"
            assert cover_review_bodies[0]["length"] == "concise"
            assert cover_review_bodies[0]["reviewed_text"] == edited_cover
            assert cover_review_bodies[0]["preview_sha256"] == hashlib.sha256(
                edited_cover.encode("utf-8")
            ).hexdigest()
            await expect(panel.locator("#cover-save-button")).to_be_disabled()
            await expect(panel.locator("#cover-reviewed")).to_be_disabled()

            await panel.get_by_role("button", name="Load resume draft for editing", exact=True).click()
            await expect(panel.locator("#resume-edit-fields")).to_be_visible()
            await expect(panel.locator("#resume-template-select")).to_have_value("verified-headings-v1")
            await expect(panel.locator("#resume-section-visible-summary")).to_be_checked()
            await expect(panel.locator("#resume-fact-skill-fact-skill")).to_be_checked()
            await panel.get_by_role("button", name="Move Skills up", exact=True).click()
            await expect(panel.locator("#resume-section-up-skill")).to_be_disabled()
            await panel.get_by_role("button", name="Preview edited resume", exact=True).click()
            await expect(panel.locator("#resume-preview-result")).to_be_visible()
            await expect(panel.locator("#resume-preview-before")).to_have_text("Saved summary v2\nSaved skill v2")
            await expect(panel.locator("#resume-preview-after")).to_have_text(
                "Skills: TypeScript and Python\nSummary: Ships reliable services")
            await expect(panel.locator("#resume-preview-diff")).to_contain_text("Saved summary v2")
            await expect(panel.locator("#resume-preview-diff")).to_contain_text("+ Skills: TypeScript and Python")
            await expect(panel.locator("#resume-preview-facts")).to_contain_text("2 approved facts verified")
            await expect(panel.locator("#resume-save-button")).to_be_disabled()
            assert len(preview_bodies) == 1
            preview_body = preview_bodies[0]
            assert preview_body["expected_workspace_version"] == 2
            assert preview_body["expected_profile_version"] == PROFILE_VERSION
            assert preview_body["expected_job_fingerprint"] == JOB_FINGERPRINT
            assert preview_body["expected_template_version"] == "1"
            assert [(row["section_id"], row["visible"], row["position"]) for row in preview_body["sections"]] == [
                ("skill", True, 0), ("summary", True, 1),
            ]
            assert put_bodies == []
            await panel.locator("#resume-edit-reviewed").check()
            await expect(panel.locator("#resume-save-button")).to_be_enabled()
            await panel.get_by_role("button", name="Save reviewed resume revision", exact=True).click()
            await expect(panel.locator("#resume-save-status")).to_contain_text("Saved reviewed resume revision 3")
            assert len(put_bodies) == 1
            put = put_bodies[0]
            assert put["expected_version"] == 2
            assert put["reviewed"] is True
            assert put["profile_version"] == PROFILE_VERSION
            assert put["job_fingerprint"] == JOB_FINGERPRINT
            assert put["template_id"] == "verified-headings-v1"
            assert put["preview_fingerprint"] in preview_by_fingerprint
            assert [(row["section_id"], row["visible"], row["position"]) for row in put["sections"]] == [
                ("skill", True, 0), ("summary", True, 1),
            ]
            assert isinstance(put["request_id"], str) and len(put["request_id"]) == 36
            assert workspace["current"]["version"] == 3
            assert any(
                method == "POST" and path.endswith("/resume-workspace/revision-preview")
                and body and body.get("workspace_version") == 3
                for method, path, body in api_calls
            )
            assert len(injections) == 1
            assert await page.evaluate("window.fixtureEvents") == []
            assert await page.evaluate("window.fixtureSubmits") == 0
            stored = await companion.evaluate("window.fixtureStorage")
            assert stored == {
                "local": {"backendOrigin": ORIGIN, "profileId": "fixture"},
                "session": {},
            }
            assert external == []
            assert errors == []
        finally:
            await context.close()
            await browser.close()
