"""Connected browser witness for one-click reviewed-answer kit preparation (#465)."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.tracking.applications import set_application_pipeline_status
from sqlalchemy import select, update
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


ROOT = Path(__file__).resolve().parents[2]
PROFILE_ID = "fixture"
JOB_ID = "kit-465-reviewed-job"
COMPANY_ID = "kit-465-reviewed-company"
ROUTE_ID = "kit-465-reviewed-route"
APPLICATION_ID = identity(JOB_ID, PROFILE_ID)
TITLE = "Synthetic Kit Reviewed Answer Engineer"
QUESTION = "Preferred working language?"
FIRST_ANSWER = "English fixture"
EDITED_ANSWER = "English and Spanish fixture"
SECOND_QUESTION = "Preferred working arrangement?"
SECOND_ANSWER = "Remote fixture"
RETAINED_FIXTURE_BASE = ROOT / "test-tmp"
RETAINED_FIXTURE_PARENT = (
    RETAINED_FIXTURE_BASE / "application-kit-reviewed-answers-465"
)
RETAINED_FIXTURE_PREFIX = "fixture-"
MAX_RETAINED_FIXTURE_PATH_CHARS = 240
IDENTITY_FIELDS = ("schema", "profile", "job", "artifacts", "context_states", "mode")


def _resign_manifest(manifest):
    canonical = json.dumps(
        {key: manifest.get(key) for key in IDENTITY_FIELDS},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    manifest["manifest_id"] = digest
    manifest["identity_sha256"] = digest
    return digest


def _retained_fixture_directory():
    """Create one unique bounded fixture root without removing it on exit."""
    parent = RETAINED_FIXTURE_PARENT
    if RETAINED_FIXTURE_BASE.is_symlink() or parent.is_symlink():
        raise AssertionError("Retained fixture parent must not be a symlink")
    parent.mkdir(parents=True, exist_ok=True)
    expected = (
        ROOT / "test-tmp" / "application-kit-reviewed-answers-465"
    ).resolve()
    if parent.resolve() != expected:
        raise AssertionError("Retained fixture parent escaped test-tmp")
    path = Path(tempfile.mkdtemp(prefix=RETAINED_FIXTURE_PREFIX, dir=parent))
    if path.resolve().parent != expected or path.is_symlink():
        raise AssertionError("Retained fixture directory escaped test-tmp")
    if len(str(path)) > MAX_RETAINED_FIXTURE_PATH_CHARS:
        raise AssertionError("Retained fixture path exceeded bounded length")
    return path


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before connected browser acceptance")
class ApplicationKitReviewedAnswer465BrowserTests(unittest.TestCase):
    def setUp(self):
        self.root = _retained_fixture_directory()
        self.store = Store(f"sqlite:///{(self.root / 'kit.sqlite').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile["id"] = PROFILE_ID
        profile["name"] = "Synthetic Kit Applicant"
        self.store.save_profile(profile)
        self.version = self.store.profile(PROFILE_ID)["version"]
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": COMPANY_ID,
                "name": "Synthetic Kit Systems",
                "domain": "kit.example.test",
            })
            upsert(connection, m.jobs, {
                "id": JOB_ID,
                "company_id": COMPANY_ID,
                "requisition": "kit-465-reviewed",
                "title": TITLE,
                "description": "Responsibilities: Build and maintain Python services.",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": ROUTE_ID,
                "job_id": JOB_ID,
                "company_id": COMPANY_ID,
                "provider": "mock-ats",
                "tenant": "kit-465-reviewed",
                "requisition": "kit-465-reviewed",
                "url": "http://127.0.0.1:1/jobs/kit-465-reviewed",
            })
            connection.execute(m.applications.insert().values(
                id=APPLICATION_ID,
                job_id=JOB_ID,
                route_id=ROUTE_ID,
                profile_id=PROFILE_ID,
                profile_version=self.version,
                state="PREPARED",
                target="MOCK",
                fact_ids=[],
                trace=[],
                created_at="2026-12-26T00:00:00Z",
            ))
        verify_job_company(self.store, {
            "id": JOB_ID,
            "company_id": COMPANY_ID,
            "company": "Synthetic Kit Systems",
        })
        set_application_pipeline_status(
            self.store, PROFILE_ID, APPLICATION_ID, "APPLIED", "kit-reviewed-status")

    def tearDown(self):
        self.store.engine.dispose()

    def _expected_bytes(self, text, question=QUESTION):
        return f"Question: {question}\nAnswer: {text}\n".encode("utf-8")

    def _download_draft(self, page, region, manifest, text, question=QUESTION):
        artifact = manifest["artifacts"]["draft_answers"]
        with page.expect_download() as observed:
            region.get_by_role(
                "button", name="Download Draft answers TXT", exact=True).click()
        download = observed.value
        self.assertIsNone(download.failure())
        self.assertEqual(
            download.suggested_filename,
            f"application-answer-export-v{artifact['version']}.txt",
        )
        content = Path(download.path()).read_bytes()
        self.assertEqual(content, self._expected_bytes(text, question))
        self.assertEqual(
            hashlib.sha256(content).hexdigest(), artifact["sha256"]["txt"])
        return content

    def _start_server(self):
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        server = uvicorn.Server(uvicorn.Config(
            app, log_level="error", timeout_graceful_shutdown=3))
        thread = threading.Thread(
            target=run_owned_browser_server, args=(server,),
            kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                sock.close()
                self.fail("Application kit reviewed-answer API did not start")
            time.sleep(0.02)
        return server, thread, sock, origin

    @staticmethod
    def _stop_server(server, thread, sock):
        server.should_exit = True
        if thread.ident is not None:
            thread.join(timeout=5)
        sock.close()
        if thread.is_alive():
            raise AssertionError(
                "Application kit reviewed-answer API did not stop")

    def _context_page(self, playwright, origin, *, collect):
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(
            accept_downloads=True, viewport={"width": 1440, "height": 900})
        context.add_init_script(
            "localStorage.setItem('mjobs-profile', 'fixture');")
        origin_netloc = urlsplit(origin).netloc
        local, external = [], []
        collect["local"], collect["external"] = local, external

        def local_only(route):
            request = route.request
            parsed = urlsplit(request.url)
            if parsed.scheme in {"blob", "data"}:
                route.continue_()
                return
            if parsed.netloc != origin_netloc:
                external.append((request.method, parsed.netloc, parsed.path))
                route.abort()
                return
            local.append((request.method, request.url, request.post_data))
            route.continue_()

        context.route("**/*", local_only)
        page = context.new_page()
        page.set_default_timeout(10000)
        return browser, context, page

    def _open_application(self, page, origin):
        page.goto(origin, wait_until="domcontentloaded")
        page.get_by_role(
            "navigation", name="Main navigation"
        ).get_by_role("button", name="Applications").click()
        card = page.locator(
            ".application-pipeline .job-card"
        ).filter(has_text=TITLE)
        expect(card).to_be_visible()
        card.click()
        region = page.get_by_role(
            "region", name="Application kit review", exact=True)
        expect(region).to_be_visible()
        return region

    def _prepare_through_editor(
            self, page, origin, question, answer, *, expected_manifest_version=None):
        kit = page.get_by_role(
            "region", name="Application kit review", exact=True)
        answers = page.get_by_role(
            "region", name="Kit reviewed answers", exact=True)
        expect(answers.get_by_role(
            "button", name="Add kit answer", exact=True)).to_be_enabled()
        answers.get_by_role(
            "button", name="Add kit answer", exact=True).click()
        editor = answers.get_by_role(
            "group", name="Kit answer 1", exact=True)
        editor.get_by_role(
            "textbox", name="Kit question", exact=True).fill(question)
        editor.get_by_role(
            "textbox", name="Kit answer", exact=True).fill(answer)
        editor.get_by_role(
            "checkbox", name="I reviewed this exact answer for this kit",
            exact=True).check()
        expect(kit).to_contain_text("1 reviewed answer")
        manifest_path = (
            f"/profiles/{PROFILE_ID}/applications/{APPLICATION_ID}"
            "/application-kit-manifest"
        )
        with page.expect_response(
            lambda response: response.url == origin + manifest_path
            and response.request.method == "POST"
        ) as response_info:
            kit.get_by_role(
                "button", name="Prepare kit for review", exact=True).click()
        response = response_info.value
        self.assertEqual(response.status, 200)
        expected_body = {
            "generate": True,
            "expected_profile_version": self.version,
            "answers": [{
                "question": question, "text": answer, "reviewed": True,
            }],
        }
        if expected_manifest_version is not None:
            expected_body["expected_manifest_version"] = expected_manifest_version
        self.assertEqual(response.request.post_data_json, expected_body)
        return kit, response.json()

    def test_reviewed_answer_kit_survives_api_store_restart_and_readback(self):
        base = f"/profiles/{PROFILE_ID}/applications/{APPLICATION_ID}"
        manifest_path = base + "/application-kit-manifest"
        versions_path = base + "/application-kit-manifests"
        first_bytes = (
            f"Question: {QUESTION}\nAnswer: {FIRST_ANSWER}\n").encode("utf-8")
        second_bytes = (
            f"Question: {SECOND_QUESTION}\nAnswer: {SECOND_ANSWER}\n"
        ).encode("utf-8")

        server, thread, sock, origin = self._start_server()
        try:
            with sync_playwright() as playwright:
                browser, context, page = self._context_page(
                    playwright, origin, collect={})
                try:
                    self._open_application(page, origin)
                    kit, first = self._prepare_through_editor(
                        page, origin, QUESTION, FIRST_ANSWER)
                    self.assertEqual(first["manifest_version"], 1)
                    draft = first["artifacts"]["draft_answers"]
                    self.assertEqual(draft["version"], 1)
                    self.assertEqual(draft["sha256"]["txt"], hashlib.sha256(
                        first_bytes).hexdigest())
                    self.assertEqual(draft["answers"], [{
                        "answer_id": f"{draft['artifact_id']}#1",
                        "version": 1,
                        "review_required": False,
                    }])
                    self.assertEqual(
                        self._download_draft(page, kit, first, FIRST_ANSWER),
                        first_bytes,
                    )
                finally:
                    context.close()
                    browser.close()
        finally:
            self._stop_server(server, thread, sock)
        self.store.engine.dispose()

        self.store = Store(
            f"sqlite:///{(self.root / 'kit.sqlite').as_posix()}")
        server, thread, sock, origin = self._start_server()
        try:
            collected = {}
            with sync_playwright() as playwright:
                browser, context, page = self._context_page(
                    playwright, origin, collect=collected)
                page_errors = []
                page.on("pageerror",
                        lambda error: page_errors.append(str(error)))
                try:
                    kit = self._open_application(page, origin)
                    expect(kit.get_by_role("status")).to_contain_text(
                        "Saved kit version 1")
                    expect(kit).to_contain_text(
                        "Submission and sending are not authorized from this review.")
                    with page.expect_download() as observed:
                        kit.get_by_role(
                            "button", name="Download kit manifest",
                            exact=True).click()
                    manifest_download = observed.value
                    self.assertIsNone(manifest_download.failure())
                    self.assertEqual(
                        manifest_download.suggested_filename,
                        "application-kit-manifest-v1.json",
                    )
                    self.assertEqual(json.loads(
                        Path(manifest_download.path()).read_text(
                            encoding="utf-8")), first)
                    self.assertEqual(
                        self._download_draft(page, kit, first, FIRST_ANSWER),
                        first_bytes,
                    )
                    self.assertNotIn(FIRST_ANSWER, kit.inner_text())
                    self.assertEqual(kit.get_by_role(
                        "button",
                        name=re.compile("submit|send|apply", re.IGNORECASE),
                    ).count(), 0)
                    self.assertEqual(collected["external"], [])
                    self.assertTrue(all(
                        method in {"GET", "HEAD"}
                        for method, _, _ in collected["local"]
                    ))

                    kit, second = self._prepare_through_editor(
                        page, origin, SECOND_QUESTION, SECOND_ANSWER,
                        expected_manifest_version=1)
                    self.assertEqual(second["manifest_version"], 2)
                    self.assertNotEqual(
                        second["manifest_id"], first["manifest_id"])
                    second_draft = second["artifacts"]["draft_answers"]
                    self.assertEqual(second_draft["version"], 2)
                    self.assertNotEqual(
                        second_draft["artifact_id"], draft["artifact_id"])
                    self.assertEqual(
                        second_draft["sha256"]["txt"],
                        hashlib.sha256(second_bytes).hexdigest(),
                    )
                    self.assertEqual(
                        self._download_draft(
                            page, kit, second, SECOND_ANSWER, SECOND_QUESTION),
                        second_bytes,
                    )
                    self.assertEqual(
                        page.request.get(
                            f"{origin}{versions_path}/1").json(), first)
                    self.assertEqual(
                        page.request.get(
                            f"{origin}/profiles/{PROFILE_ID}/documents/"
                            f"{draft['artifact_id']}/txt").body(),
                        first_bytes,
                    )
                    expect(kit.get_by_role("status")).to_contain_text(
                        "Saved kit version 2")
                    self.assertEqual(kit.get_by_role(
                        "button",
                        name=re.compile("submit|send|apply", re.IGNORECASE),
                    ).count(), 0)
                    post_restart_writes = [
                        (method, urlsplit(url).path)
                        for method, url, _ in collected["local"]
                        if method not in {"GET", "HEAD"}
                    ]
                    self.assertEqual(
                        post_restart_writes, [("POST", manifest_path)])
                    self.assertFalse(any(
                        re.search(r"/(submit|send|apply)(?:/|$|\?)",
                                  urlsplit(url).path, re.IGNORECASE)
                        for _, url, _ in collected["local"]
                    ))
                    self.assertEqual(collected["external"], [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()
                    browser.close()
        finally:
            self._stop_server(server, thread, sock)

        with self.store.engine.connect() as connection:
            application = connection.execute(select(m.applications).where(
                m.applications.c.id == APPLICATION_ID)).mappings().one()
            self.assertEqual(application["state"], "PREPARED")
            self.assertIsNone(application["submitted_at"])
            self.assertIsNone(application["confirmation"])
            self.assertEqual(connection.execute(select(m.operations)).all(), [])
            self.assertEqual(connection.execute(select(m.attempts)).all(), [])
            rows = connection.execute(select(
                m.application_kit_manifests.c.manifest_version,
            ).where(
                m.application_kit_manifests.c.application_id == APPLICATION_ID,
            ).order_by(
                m.application_kit_manifests.c.manifest_version,
            )).scalars().all()
            self.assertEqual(rows, [1, 2])

    def test_reopened_manifest_refuses_concurrent_prepare_and_retains_operator_text(self):
        base = f"/profiles/{PROFILE_ID}/applications/{APPLICATION_ID}"
        manifest_path = base + "/application-kit-manifest"
        versions_path = base + "/application-kit-manifests"
        operator_question = SECOND_QUESTION
        operator_answer = SECOND_ANSWER
        concurrent_question = "Concurrent question?"
        concurrent_answer = "Concurrent fixture"
        concurrent_bytes = (
            f"Question: {concurrent_question}\nAnswer: {concurrent_answer}\n"
        ).encode("utf-8")
        initial_bytes = (
            f"Question: {QUESTION}\nAnswer: {FIRST_ANSWER}\n").encode("utf-8")

        server, thread, sock, origin = self._start_server()
        try:
            with sync_playwright() as playwright:
                browser, context, page = self._context_page(
                    playwright, origin, collect={})
                try:
                    self._open_application(page, origin)
                    kit, first = self._prepare_through_editor(
                        page, origin, QUESTION, FIRST_ANSWER)
                    self.assertEqual(first["manifest_version"], 1)
                    self.assertEqual(
                        self._download_draft(page, kit, first, FIRST_ANSWER),
                        initial_bytes,
                    )
                finally:
                    context.close()
                    browser.close()
        finally:
            self._stop_server(server, thread, sock)
        self.store.engine.dispose()

        self.store = Store(
            f"sqlite:///{(self.root / 'kit.sqlite').as_posix()}")
        server, thread, sock, origin = self._start_server()
        try:
            collected = {}
            with sync_playwright() as playwright:
                browser, context, page = self._context_page(
                    playwright, origin, collect=collected)
                page_errors = []
                page.on("pageerror",
                        lambda error: page_errors.append(str(error)))
                try:
                    kit = self._open_application(page, origin)
                    expect(kit.get_by_role("status")).to_contain_text(
                        "Saved kit version 1")
                    answers = page.get_by_role(
                        "region", name="Kit reviewed answers", exact=True)
                    expect(answers.get_by_role(
                        "button", name="Add kit answer", exact=True)).to_be_enabled()
                    answers.get_by_role(
                        "button", name="Add kit answer", exact=True).click()
                    editor = answers.get_by_role(
                        "group", name="Kit answer 1", exact=True)
                    question_field = editor.get_by_role(
                        "textbox", name="Kit question", exact=True)
                    answer_field = editor.get_by_role(
                        "textbox", name="Kit answer", exact=True)
                    question_field.fill(operator_question)
                    answer_field.fill(operator_answer)
                    reviewed = editor.get_by_role(
                        "checkbox",
                        name="I reviewed this exact answer for this kit",
                        exact=True)
                    reviewed.check()
                    expect(kit).to_contain_text("1 reviewed answer")

                    concurrent_request = Request(
                        origin + manifest_path,
                        data=json.dumps({
                            "generate": True,
                            "expected_profile_version": self.version,
                            "expected_manifest_version": 1,
                            "answers": [{
                                "question": concurrent_question,
                                "text": concurrent_answer,
                                "reviewed": True,
                            }],
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urlopen(concurrent_request, timeout=10) as response:
                        self.assertEqual(response.status, 200)
                        concurrent = json.loads(response.read())
                    self.assertEqual(concurrent["manifest_version"], 2)
                    self.assertEqual(
                        concurrent["artifacts"]["draft_answers"]["sha256"]["txt"],
                        hashlib.sha256(concurrent_bytes).hexdigest(),
                    )

                    with page.expect_response(
                        lambda response: response.url == origin + manifest_path
                        and response.request.method == "POST"
                    ) as response_info:
                        kit.get_by_role(
                            "button", name="Prepare kit for review",
                            exact=True).click()
                    refused_response = response_info.value
                    self.assertEqual(refused_response.status, 409)
                    self.assertEqual(
                        refused_response.json()["detail"]["code"],
                        "APPLICATION_KIT_MANIFEST_CHANGED",
                    )
                    self.assertEqual(
                        refused_response.request.post_data_json.get(
                            "expected_manifest_version"), 1)
                    expect(kit.get_by_role("alert")).to_contain_text(
                        "review your answers again")
                    expect(reviewed).not_to_be_checked()
                    expect(question_field).to_have_value(operator_question)
                    expect(answer_field).to_have_value(operator_answer)
                    expect(kit).not_to_contain_text("1 reviewed answer")
                    expect(kit.get_by_role("status")).to_contain_text(
                        "Saved kit version 2")
                    expect(kit).not_to_contain_text(
                        "Selected artifact failed integrity check")
                    self.assertEqual(
                        self._download_draft(
                            page, kit, concurrent, concurrent_answer,
                            concurrent_question),
                        concurrent_bytes,
                    )
                    self.assertEqual(kit.get_by_role(
                        "button",
                        name=re.compile("submit|send|apply", re.IGNORECASE),
                    ).count(), 0)
                    self.assertEqual(
                        page.request.get(
                            f"{origin}{versions_path}/latest").json(),
                        concurrent,
                    )
                    self.assertEqual(
                        page.request.get(f"{origin}{versions_path}/1").json(),
                        first,
                    )
                    self.assertEqual(
                        page.request.get(f"{origin}{versions_path}/3").status,
                        404,
                    )
                    self.assertEqual(
                        page.request.get(
                            f"{origin}/profiles/{PROFILE_ID}/documents/"
                            f"{first['artifacts']['draft_answers']['artifact_id']}/txt"
                        ).body(),
                        initial_bytes,
                    )
                    self.assertEqual(
                        page.request.get(
                            f"{origin}/profiles/{PROFILE_ID}/documents/"
                            f"{concurrent['artifacts']['draft_answers']['artifact_id']}/txt"
                        ).body(),
                        concurrent_bytes,
                    )
                    writes = [
                        (method, urlsplit(url).path, body)
                        for method, url, body in collected["local"]
                        if method not in {"GET", "HEAD"}
                    ]
                    self.assertEqual(
                        [(method, path) for method, path, _ in writes],
                        [("POST", manifest_path)],
                    )
                    self.assertEqual(
                        json.loads(writes[0][2]),
                        {
                            "generate": True,
                            "expected_profile_version": self.version,
                            "expected_manifest_version": 1,
                            "answers": [{
                                "question": operator_question,
                                "text": operator_answer,
                                "reviewed": True,
                            }],
                        },
                    )
                    self.assertFalse(any(
                        re.search(r"/(submit|send|apply)(?:/|$|\?)",
                                  urlsplit(url).path, re.IGNORECASE)
                        for _, url, _ in collected["local"]
                    ))
                    self.assertEqual(collected["external"], [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()
                    browser.close()
        finally:
            self._stop_server(server, thread, sock)

        with self.store.engine.connect() as connection:
            application = connection.execute(select(m.applications).where(
                m.applications.c.id == APPLICATION_ID)).mappings().one()
            self.assertEqual(application["state"], "PREPARED")
            self.assertIsNone(application["submitted_at"])
            self.assertIsNone(application["confirmation"])
            self.assertEqual(connection.execute(select(m.operations)).all(), [])
            self.assertEqual(connection.execute(select(m.attempts)).all(), [])
            rows = connection.execute(select(
                m.application_kit_manifests.c.manifest_version,
            ).where(
                m.application_kit_manifests.c.application_id == APPLICATION_ID,
            ).order_by(
                m.application_kit_manifests.c.manifest_version,
            )).scalars().all()
            self.assertEqual(rows, [1, 2])

    def test_reopened_partial_invalid_artifact_readback_retains_valid_artifacts_and_edits(self):
        base = f"/profiles/{PROFILE_ID}/applications/{APPLICATION_ID}"
        manifest_path = base + "/application-kit-manifest"
        versions_path = base + "/application-kit-manifests"
        first_bytes = (
            f"Question: {QUESTION}\nAnswer: {FIRST_ANSWER}\n").encode("utf-8")

        server, thread, sock, origin = self._start_server()
        try:
            with sync_playwright() as playwright:
                browser, context, page = self._context_page(
                    playwright, origin, collect={})
                try:
                    self._open_application(page, origin)
                    kit, first = self._prepare_through_editor(
                        page, origin, QUESTION, FIRST_ANSWER)
                    self.assertEqual(first["manifest_version"], 1)
                    for name in ("tailored_resume", "cover_letter",
                                 "draft_answers", "follow_up"):
                        self.assertIn(
                            first["artifacts"][name]["state"],
                            {"ready", "review_required"},
                        )
                    self.assertEqual(
                        self._download_draft(page, kit, first, FIRST_ANSWER),
                        first_bytes,
                    )
                finally:
                    context.close()
                    browser.close()
        finally:
            self._stop_server(server, thread, sock)
        self.store.engine.dispose()

        self.store = Store(
            f"sqlite:///{(self.root / 'kit.sqlite').as_posix()}")
        with self.store.engine.begin() as connection:
            cover_id = connection.execute(select(m.documents.c.id).where(
                m.documents.c.application_id == APPLICATION_ID,
                m.documents.c.kind == "cover-letter",
            )).scalar_one()
            connection.execute(update(m.documents).where(
                m.documents.c.id == cover_id,
            ).values(sha256={"txt": "not-a-digest"}))
        server, thread, sock, origin = self._start_server()
        try:
            collected = {}
            with sync_playwright() as playwright:
                browser, context, page = self._context_page(
                    playwright, origin, collect=collected)
                page_errors = []
                page.on("pageerror",
                        lambda error: page_errors.append(str(error)))
                try:
                    kit = self._open_application(page, origin)
                    expect(kit.get_by_role("status")).to_contain_text(
                        "Saved kit version 1")
                    expect(kit).to_contain_text(
                        "Some items need your review before use.")
                    expect(kit).to_contain_text(
                        "Cover letter: Selected artifact failed integrity check")
                    self.assertEqual(kit.get_by_role(
                        "button",
                        name=re.compile("Download Cover letter", re.IGNORECASE),
                    ).count(), 0)
                    expect(kit.get_by_role(
                        "button", name="Download Tailored resume TXT",
                        exact=True)).to_be_visible()
                    expect(kit.get_by_role(
                        "button", name="Download Draft answers TXT",
                        exact=True)).to_be_visible()
                    expect(kit.get_by_role(
                        "button", name="Download Follow-up draft TXT",
                        exact=True)).to_be_visible()
                    self.assertEqual(
                        self._download_draft(page, kit, first, FIRST_ANSWER),
                        first_bytes,
                    )
                    with page.expect_download() as resume_download:
                        kit.get_by_role(
                            "button", name="Download Tailored resume TXT",
                            exact=True).click()
                    resume_observed = resume_download.value
                    self.assertIsNone(resume_observed.failure())
                    resume_bytes = Path(resume_observed.path()).read_bytes()
                    self.assertEqual(
                        hashlib.sha256(resume_bytes).hexdigest(),
                        first["artifacts"]["tailored_resume"]["sha256"]["txt"],
                    )

                    answers = page.get_by_role(
                        "region", name="Kit reviewed answers", exact=True)
                    expect(answers.get_by_role(
                        "button", name="Add kit answer",
                        exact=True)).to_be_enabled()
                    answers.get_by_role(
                        "button", name="Add kit answer",
                        exact=True).click()
                    editor = answers.get_by_role(
                        "group", name="Kit answer 1", exact=True)
                    question_field = editor.get_by_role(
                        "textbox", name="Kit question", exact=True)
                    answer_field = editor.get_by_role(
                        "textbox", name="Kit answer", exact=True)
                    question_field.fill(SECOND_QUESTION)
                    answer_field.fill(SECOND_ANSWER)
                    reviewed = editor.get_by_role(
                        "checkbox",
                        name="I reviewed this exact answer for this kit",
                        exact=True)
                    reviewed.check()
                    expect(kit).to_contain_text("1 reviewed answer")

                    with page.expect_response(
                        lambda response: response.url == origin + manifest_path
                        and response.request.method == "POST"
                    ) as response_info:
                        kit.get_by_role(
                            "button", name="Prepare kit for review",
                            exact=True).click()
                    refused = response_info.value
                    self.assertEqual(refused.status, 409)
                    self.assertEqual(
                        refused.json()["detail"]["code"],
                        "APPLICATION_KIT_MANIFEST_CHANGED",
                    )
                    self.assertEqual(
                        refused.request.post_data_json,
                        {
                            "generate": True,
                            "expected_profile_version": self.version,
                            "expected_manifest_version": 1,
                            "answers": [{
                                "question": SECOND_QUESTION,
                                "text": SECOND_ANSWER,
                                "reviewed": True,
                            }],
                        },
                    )
                    expect(kit.get_by_role("alert")).to_contain_text(
                        "review your answers again")
                    expect(reviewed).not_to_be_checked()
                    expect(question_field).to_have_value(SECOND_QUESTION)
                    expect(answer_field).to_have_value(SECOND_ANSWER)
                    expect(kit.get_by_role("status")).to_contain_text(
                        "Saved kit version 1")
                    expect(kit).to_contain_text(
                        "Cover letter: Selected artifact failed integrity check")
                    self.assertEqual(kit.get_by_role(
                        "button",
                        name=re.compile("Download Cover letter", re.IGNORECASE),
                    ).count(), 0)
                    expect(kit.get_by_role(
                        "button", name="Download Tailored resume TXT",
                        exact=True)).to_be_visible()
                    expect(kit.get_by_role(
                        "button", name="Download Draft answers TXT",
                        exact=True)).to_be_visible()
                    expect(kit.get_by_role(
                        "button", name="Download Follow-up draft TXT",
                        exact=True)).to_be_visible()
                    with page.expect_download() as resumed_download:
                        kit.get_by_role(
                            "button", name="Download Tailored resume TXT",
                            exact=True).click()
                    resumed_observed = resumed_download.value
                    self.assertIsNone(resumed_observed.failure())
                    self.assertEqual(
                        Path(resumed_observed.path()).read_bytes(),
                        resume_bytes,
                    )
                    self.assertEqual(
                        page.request.get(
                            f"{origin}{versions_path}/latest").json()[
                            "invalid_artifacts"],
                        ["cover_letter"],
                    )
                    self.assertEqual(kit.get_by_role(
                        "button",
                        name=re.compile("submit|send|apply", re.IGNORECASE),
                    ).count(), 0)
                    writes = [
                        (method, urlsplit(url).path)
                        for method, url, _ in collected["local"]
                        if method not in {"GET", "HEAD"}
                    ]
                    self.assertEqual(
                        writes, [("POST", manifest_path)])
                    self.assertEqual(collected["external"], [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()
                    browser.close()
        finally:
            self._stop_server(server, thread, sock)

        with self.store.engine.connect() as connection:
            application = connection.execute(select(m.applications).where(
                m.applications.c.id == APPLICATION_ID)).mappings().one()
            self.assertEqual(application["state"], "PREPARED")
            self.assertIsNone(application["submitted_at"])
            self.assertIsNone(application["confirmation"])
            self.assertEqual(connection.execute(select(m.operations)).all(), [])
            self.assertEqual(connection.execute(select(m.attempts)).all(), [])
            rows = connection.execute(select(
                m.application_kit_manifests.c.manifest_version,
            ).where(
                m.application_kit_manifests.c.application_id == APPLICATION_ID,
            ).order_by(
                m.application_kit_manifests.c.manifest_version,
            )).scalars().all()
            self.assertEqual(rows, [1])

    def test_reopened_invalid_answer_artifact_regenerated_by_reviewed_edit_advances_lineage(self):
        base = f"/profiles/{PROFILE_ID}/applications/{APPLICATION_ID}"
        manifest_path = base + "/application-kit-manifest"
        versions_path = base + "/application-kit-manifests"
        edited_bytes = self._expected_bytes(EDITED_ANSWER, SECOND_QUESTION)

        server, thread, sock, origin = self._start_server()
        try:
            with sync_playwright() as playwright:
                browser, context, page = self._context_page(
                    playwright, origin, collect={})
                try:
                    self._open_application(page, origin)
                    kit, first = self._prepare_through_editor(
                        page, origin, QUESTION, FIRST_ANSWER)
                    self.assertEqual(first["manifest_version"], 1)
                    for name in ("tailored_resume", "cover_letter",
                                 "draft_answers", "follow_up"):
                        self.assertIn(
                            first["artifacts"][name]["state"],
                            {"ready", "review_required"},
                        )
                    follow_up = first["artifacts"]["follow_up"]
                    response = page.request.get(f"{origin}{versions_path}/1/follow-up")
                    self.assertEqual(response.status, 200)
                    follow_up_bytes = response.body()
                    self.assertEqual(
                        hashlib.sha256(follow_up_bytes).hexdigest(),
                        follow_up["sha256"]["txt"],
                    )
                finally:
                    context.close()
                    browser.close()
        finally:
            self._stop_server(server, thread, sock)
        self.store.engine.dispose()

        self.store = Store(
            f"sqlite:///{(self.root / 'kit.sqlite').as_posix()}")
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.application_kit_manifests).where(
                m.application_kit_manifests.c.application_id == APPLICATION_ID,
                m.application_kit_manifests.c.manifest_version == 1,
            )).mappings().one()
            row_id = row["id"]
            failed = deepcopy(dict(row["manifest"]))
        failed_draft = failed["artifacts"]["draft_answers"]
        failed_draft["states"] = ["generation_failed", "unsupported"]
        failed_draft["generation_error"] = "ANSWER_EXPORT_FAILED"
        failed_draft["review_required"] = True
        failed_id = _resign_manifest(failed)
        with self.store.engine.begin() as connection:
            connection.execute(m.application_kit_manifests.update().where(
                m.application_kit_manifests.c.id == row_id,
            ).values(manifest=failed, manifest_id=failed_id))

        server, thread, sock, origin = self._start_server()
        try:
            collected = {}
            with sync_playwright() as playwright:
                browser, context, page = self._context_page(
                    playwright, origin, collect=collected)
                page_errors = []
                page.on("pageerror",
                        lambda error: page_errors.append(str(error)))
                try:
                    kit = self._open_application(page, origin)
                    expect(kit.get_by_role("status")).to_contain_text(
                        "Saved kit version 1")
                    expect(kit).to_contain_text(
                        "Some items need your review before use.")
                    expect(kit).to_contain_text(
                        "Draft answers: Selected artifact failed integrity check")
                    self.assertEqual(kit.get_by_role(
                        "button",
                        name=re.compile("Download Draft answers", re.IGNORECASE),
                    ).count(), 0)
                    expect(kit.get_by_role(
                        "button", name="Download Tailored resume TXT",
                        exact=True)).to_be_visible()
                    expect(kit.get_by_role(
                        "button", name="Download Cover letter TXT",
                        exact=True)).to_be_visible()
                    expect(kit.get_by_role(
                        "button", name="Download Follow-up draft TXT",
                        exact=True)).to_be_visible()
                    partial = page.request.get(
                        f"{origin}{versions_path}/latest").json()
                    self.assertEqual(partial["manifest_id"], failed_id)
                    self.assertEqual(partial["invalid_artifacts"], ["draft_answers"])
                    for name in ("tailored_resume", "cover_letter", "follow_up"):
                        self.assertEqual(
                            partial["artifacts"][name], first["artifacts"][name])
                    with page.expect_download() as resume_download:
                        kit.get_by_role(
                            "button", name="Download Tailored resume TXT",
                            exact=True).click()
                    resume_observed = resume_download.value
                    self.assertIsNone(resume_observed.failure())
                    self.assertEqual(
                        hashlib.sha256(Path(resume_observed.path()).read_bytes()).hexdigest(),
                        first["artifacts"]["tailored_resume"]["sha256"]["txt"],
                    )
                    with page.expect_download() as cover_download:
                        kit.get_by_role(
                            "button", name="Download Cover letter TXT",
                            exact=True).click()
                    cover_observed = cover_download.value
                    self.assertIsNone(cover_observed.failure())
                    self.assertEqual(
                        hashlib.sha256(Path(cover_observed.path()).read_bytes()).hexdigest(),
                        first["artifacts"]["cover_letter"]["sha256"]["txt"],
                    )

                    kit, second = self._prepare_through_editor(
                        page, origin, SECOND_QUESTION, EDITED_ANSWER,
                        expected_manifest_version=1)
                    self.assertEqual(second["manifest_version"], 2)
                    self.assertNotIn("invalid_artifacts", second)
                    self.assertNotEqual(second["manifest_id"], failed_id)
                    self.assertEqual(second["profile"], first["profile"])
                    self.assertEqual(second["job"], first["job"])
                    for name in ("tailored_resume", "cover_letter", "follow_up"):
                        self.assertEqual(
                            second["artifacts"][name], first["artifacts"][name], name)
                    draft = second["artifacts"]["draft_answers"]
                    self.assertEqual(draft["version"], 2)
                    self.assertNotIn("generation_failed", draft["states"])
                    self.assertEqual(
                        draft["sha256"]["txt"],
                        hashlib.sha256(edited_bytes).hexdigest(),
                    )

                    expect(kit.get_by_role("status")).to_contain_text(
                        "Saved kit version 2")
                    expect(kit).not_to_contain_text(
                        "Selected artifact failed integrity check")
                    self.assertEqual(
                        self._download_draft(
                            page, kit, second, EDITED_ANSWER, SECOND_QUESTION),
                        edited_bytes,
                    )
                    answers = page.get_by_role(
                        "region", name="Kit reviewed answers", exact=True)
                    editor = answers.get_by_role(
                        "group", name="Kit answer 1", exact=True)
                    expect(editor.get_by_role(
                        "textbox", name="Kit question", exact=True
                    )).to_have_value(SECOND_QUESTION)
                    expect(editor.get_by_role(
                        "textbox", name="Kit answer", exact=True
                    )).to_have_value(EDITED_ANSWER)
                    expect(editor.get_by_role(
                        "checkbox",
                        name="I reviewed this exact answer for this kit",
                        exact=True,
                    )).to_be_checked()
                    expect(kit).to_contain_text("1 reviewed answer")
                    self.assertEqual(
                        page.request.get(
                            f"{origin}{versions_path}/1").json(), partial)
                    for version in (1, 2):
                        response = page.request.get(
                            f"{origin}{versions_path}/{version}/follow-up")
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.body(), follow_up_bytes)
                    self.assertEqual(kit.get_by_role(
                        "button",
                        name=re.compile("submit|send|apply", re.IGNORECASE),
                    ).count(), 0)
                    writes = [
                        (method, urlsplit(url).path)
                        for method, url, _ in collected["local"]
                        if method not in {"GET", "HEAD"}
                    ]
                    self.assertEqual(writes, [("POST", manifest_path)])
                    self.assertEqual(collected["external"], [])

                    with self.store.engine.begin() as connection:
                        connection.execute(update(m.jobs).where(
                            m.jobs.c.id == JOB_ID,
                        ).values(title="Synthetic Kit Changed After Regeneration"))
                    for version in (1, 2):
                        changed = page.request.get(
                            f"{origin}{versions_path}/{version}/follow-up")
                        self.assertEqual(changed.status, 409)
                        self.assertEqual(
                            changed.json()["detail"]["code"],
                            "APPLICATION_KIT_FOLLOW_UP_CHANGED",
                        )
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()
                    browser.close()
        finally:
            self._stop_server(server, thread, sock)

        with self.store.engine.connect() as connection:
            application = connection.execute(select(m.applications).where(
                m.applications.c.id == APPLICATION_ID)).mappings().one()
            self.assertEqual(application["state"], "PREPARED")
            self.assertIsNone(application["submitted_at"])
            self.assertIsNone(application["confirmation"])
            self.assertEqual(connection.execute(select(m.operations)).all(), [])
            self.assertEqual(connection.execute(select(m.attempts)).all(), [])
            rows = connection.execute(select(
                m.application_kit_manifests.c.manifest_version,
                m.application_kit_manifests.c.manifest_id,
            ).where(
                m.application_kit_manifests.c.application_id == APPLICATION_ID,
            ).order_by(
                m.application_kit_manifests.c.manifest_version,
            )).all()
            self.assertEqual([row[0] for row in rows], [1, 2])
            self.assertEqual(rows[0][1], failed_id)
            self.assertEqual(rows[1][1], second["manifest_id"])

    def test_reopened_partial_repair_conflict_shows_winning_version_and_retains_operator_text(self):
        base = f"/profiles/{PROFILE_ID}/applications/{APPLICATION_ID}"
        manifest_path = base + "/application-kit-manifest"
        versions_path = base + "/application-kit-manifests"
        operator_question = SECOND_QUESTION
        operator_answer = SECOND_ANSWER
        winner_question = "Winner repair question?"
        winner_answer = "Winner repair answer"
        winner_bytes = self._expected_bytes(winner_answer, winner_question)

        server, thread, sock, origin = self._start_server()
        try:
            with sync_playwright() as playwright:
                browser, context, page = self._context_page(
                    playwright, origin, collect={})
                try:
                    self._open_application(page, origin)
                    kit, first = self._prepare_through_editor(
                        page, origin, QUESTION, FIRST_ANSWER)
                    self.assertEqual(first["manifest_version"], 1)
                    for name in ("tailored_resume", "cover_letter",
                                 "draft_answers", "follow_up"):
                        self.assertIn(
                            first["artifacts"][name]["state"],
                            {"ready", "review_required"},
                        )
                    response = page.request.get(
                        f"{origin}{versions_path}/1/follow-up")
                    self.assertEqual(response.status, 200)
                    follow_up_bytes = response.body()
                    self.assertEqual(
                        hashlib.sha256(follow_up_bytes).hexdigest(),
                        first["artifacts"]["follow_up"]["sha256"]["txt"],
                    )
                finally:
                    context.close()
                    browser.close()
        finally:
            self._stop_server(server, thread, sock)
        self.store.engine.dispose()

        self.store = Store(
            f"sqlite:///{(self.root / 'kit.sqlite').as_posix()}")
        with self.store.engine.begin() as connection:
            cover_id = connection.execute(select(m.documents.c.id).where(
                m.documents.c.application_id == APPLICATION_ID,
                m.documents.c.kind == "cover-letter",
            )).scalar_one()
            connection.execute(update(m.documents).where(
                m.documents.c.id == cover_id,
            ).values(sha256={"txt": "not-a-digest"}))
            row = connection.execute(select(m.application_kit_manifests).where(
                m.application_kit_manifests.c.application_id == APPLICATION_ID,
                m.application_kit_manifests.c.manifest_version == 1,
            )).mappings().one()
            row_id = row["id"]
            failed = deepcopy(dict(row["manifest"]))
        failed_draft = failed["artifacts"]["draft_answers"]
        failed_draft["states"] = ["generation_failed", "unsupported"]
        failed_draft["generation_error"] = "ANSWER_EXPORT_FAILED"
        failed_draft["review_required"] = True
        failed_id = _resign_manifest(failed)
        with self.store.engine.begin() as connection:
            connection.execute(m.application_kit_manifests.update().where(
                m.application_kit_manifests.c.id == row_id,
            ).values(manifest=failed, manifest_id=failed_id))

        server, thread, sock, origin = self._start_server()
        try:
            collected = {}
            with sync_playwright() as playwright:
                browser, context, page = self._context_page(
                    playwright, origin, collect=collected)
                page_errors = []
                page.on("pageerror",
                        lambda error: page_errors.append(str(error)))
                try:
                    kit = self._open_application(page, origin)
                    expect(kit.get_by_role("status")).to_contain_text(
                        "Saved kit version 1")
                    expect(kit).to_contain_text(
                        "Cover letter: Selected artifact failed integrity check")
                    expect(kit).to_contain_text(
                        "Draft answers: Selected artifact failed integrity check")
                    expect(kit.get_by_role(
                        "button", name="Download Tailored resume TXT",
                        exact=True)).to_be_visible()
                    expect(kit.get_by_role(
                        "button", name="Download Follow-up draft TXT",
                        exact=True)).to_be_visible()
                    self.assertEqual(kit.get_by_role(
                        "button",
                        name=re.compile("Download Cover letter", re.IGNORECASE),
                    ).count(), 0)
                    self.assertEqual(kit.get_by_role(
                        "button",
                        name=re.compile("Download Draft answers", re.IGNORECASE),
                    ).count(), 0)
                    partial = page.request.get(
                        f"{origin}{versions_path}/latest").json()
                    self.assertEqual(partial["manifest_id"], failed_id)
                    self.assertEqual(
                        partial["invalid_artifacts"],
                        ["cover_letter", "draft_answers"],
                    )
                    self.assertEqual(
                        partial["artifacts"]["tailored_resume"],
                        first["artifacts"]["tailored_resume"],
                    )
                    self.assertEqual(
                        partial["artifacts"]["follow_up"],
                        first["artifacts"]["follow_up"],
                    )
                    answers = page.get_by_role(
                        "region", name="Kit reviewed answers", exact=True)
                    expect(answers.get_by_role(
                        "button", name="Add kit answer",
                        exact=True)).to_be_enabled()
                    answers.get_by_role(
                        "button", name="Add kit answer",
                        exact=True).click()
                    editor = answers.get_by_role(
                        "group", name="Kit answer 1", exact=True)
                    question_field = editor.get_by_role(
                        "textbox", name="Kit question", exact=True)
                    answer_field = editor.get_by_role(
                        "textbox", name="Kit answer", exact=True)
                    question_field.fill(operator_question)
                    answer_field.fill(operator_answer)
                    reviewed = editor.get_by_role(
                        "checkbox",
                        name="I reviewed this exact answer for this kit",
                        exact=True)
                    reviewed.check()
                    expect(kit).to_contain_text("1 reviewed answer")

                    winner_request = Request(
                        origin + manifest_path,
                        data=json.dumps({
                            "generate": True,
                            "expected_profile_version": self.version,
                            "expected_manifest_version": 1,
                            "answers": [{
                                "question": winner_question,
                                "text": winner_answer,
                                "reviewed": True,
                            }],
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urlopen(winner_request, timeout=10) as response:
                        self.assertEqual(response.status, 200)
                        winner = json.loads(response.read())
                    self.assertEqual(winner["manifest_version"], 2)
                    self.assertNotIn("invalid_artifacts", winner)
                    self.assertEqual(
                        winner["artifacts"]["cover_letter"]["state"], "missing")
                    self.assertEqual(
                        winner["artifacts"]["cover_letter"]["generation_error"],
                        "DOCUMENT_DIGEST_INVALID",
                    )
                    self.assertEqual(
                        winner["artifacts"]["tailored_resume"],
                        first["artifacts"]["tailored_resume"],
                    )
                    self.assertEqual(
                        winner["artifacts"]["follow_up"],
                        first["artifacts"]["follow_up"],
                    )
                    self.assertEqual(
                        winner["artifacts"]["draft_answers"]["version"], 2)
                    self.assertEqual(
                        winner["artifacts"]["draft_answers"]["sha256"]["txt"],
                        hashlib.sha256(winner_bytes).hexdigest(),
                    )

                    with page.expect_response(
                        lambda response: response.url == origin + manifest_path
                        and response.request.method == "POST"
                    ) as response_info:
                        kit.get_by_role(
                            "button", name="Prepare kit for review",
                            exact=True).click()
                    refused_response = response_info.value
                    self.assertEqual(refused_response.status, 409)
                    self.assertEqual(
                        refused_response.json()["detail"]["code"],
                        "APPLICATION_KIT_MANIFEST_CHANGED",
                    )
                    self.assertEqual(
                        refused_response.request.post_data_json,
                        {
                            "generate": True,
                            "expected_profile_version": self.version,
                            "expected_manifest_version": 1,
                            "answers": [{
                                "question": operator_question,
                                "text": operator_answer,
                                "reviewed": True,
                            }],
                        },
                    )
                    expect(kit.get_by_role("alert")).to_contain_text(
                        "review your answers again")
                    expect(kit.get_by_role("status")).to_contain_text(
                        "Saved kit version 2")
                    expect(kit).not_to_contain_text(
                        "Selected artifact failed integrity check")
                    expect(kit).to_contain_text(
                        "Cover letter: Not prepared yet (missing)")
                    expect(kit).to_contain_text(
                        "Generation failed. Check your inputs and try again.")
                    expect(reviewed).not_to_be_checked()
                    expect(question_field).to_have_value(operator_question)
                    expect(answer_field).to_have_value(operator_answer)
                    expect(kit).not_to_contain_text("1 reviewed answer")
                    self.assertEqual(kit.get_by_role(
                        "button",
                        name=re.compile("Download Cover letter", re.IGNORECASE),
                    ).count(), 0)
                    expect(kit.get_by_role(
                        "button", name="Download Tailored resume TXT",
                        exact=True)).to_be_visible()
                    expect(kit.get_by_role(
                        "button", name="Download Follow-up draft TXT",
                        exact=True)).to_be_visible()
                    self.assertEqual(
                        self._download_draft(
                            page, kit, winner, winner_answer, winner_question),
                        winner_bytes,
                    )
                    with page.expect_download() as resume_download:
                        kit.get_by_role(
                            "button", name="Download Tailored resume TXT",
                            exact=True).click()
                    resume_observed = resume_download.value
                    self.assertIsNone(resume_observed.failure())
                    self.assertEqual(
                        hashlib.sha256(
                            Path(resume_observed.path()).read_bytes()).hexdigest(),
                        first["artifacts"]["tailored_resume"]["sha256"]["txt"],
                    )
                    self.assertEqual(
                        page.request.get(f"{origin}{versions_path}/1").json(),
                        partial,
                    )
                    self.assertEqual(
                        page.request.get(f"{origin}{versions_path}/2").json(),
                        winner,
                    )
                    self.assertEqual(
                        page.request.get(
                            f"{origin}{versions_path}/latest").json(),
                        winner,
                    )
                    self.assertEqual(
                        page.request.get(f"{origin}{versions_path}/3").status,
                        404,
                    )
                    for version in (1, 2):
                        follow_up = page.request.get(
                            f"{origin}{versions_path}/{version}/follow-up")
                        self.assertEqual(follow_up.status, 200)
                        self.assertEqual(follow_up.body(), follow_up_bytes)
                    self.assertEqual(kit.get_by_role(
                        "button",
                        name=re.compile("submit|send|apply", re.IGNORECASE),
                    ).count(), 0)
                    writes = [
                        (method, urlsplit(url).path)
                        for method, url, _ in collected["local"]
                        if method not in {"GET", "HEAD"}
                    ]
                    self.assertEqual(writes, [("POST", manifest_path)])
                    self.assertEqual(collected["external"], [])
                    with self.store.engine.begin() as connection:
                        connection.execute(update(m.jobs).where(
                            m.jobs.c.id == JOB_ID,
                        ).values(
                            title="Synthetic Kit Changed After Partial Repair"))
                    for version in (1, 2):
                        changed = page.request.get(
                            f"{origin}{versions_path}/{version}/follow-up")
                        self.assertEqual(changed.status, 409)
                        self.assertEqual(
                            changed.json()["detail"]["code"],
                            "APPLICATION_KIT_FOLLOW_UP_CHANGED",
                        )
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()
                    browser.close()
        finally:
            self._stop_server(server, thread, sock)

        with self.store.engine.connect() as connection:
            application = connection.execute(select(m.applications).where(
                m.applications.c.id == APPLICATION_ID)).mappings().one()
            self.assertEqual(application["state"], "PREPARED")
            self.assertIsNone(application["submitted_at"])
            self.assertIsNone(application["confirmation"])
            self.assertEqual(connection.execute(select(m.operations)).all(), [])
            self.assertEqual(connection.execute(select(m.attempts)).all(), [])
            rows = connection.execute(select(
                m.application_kit_manifests.c.manifest_version,
                m.application_kit_manifests.c.manifest_id,
            ).where(
                m.application_kit_manifests.c.application_id == APPLICATION_ID,
            ).order_by(
                m.application_kit_manifests.c.manifest_version,
            )).all()
            self.assertEqual([row[0] for row in rows], [1, 2])
            self.assertEqual(rows[0][1], failed_id)
            self.assertEqual(rows[1][1], winner["manifest_id"])

    def test_one_click_prepare_download_and_edit_from_kit_reviewed_answers(self):
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        server = uvicorn.Server(uvicorn.Config(
            app, log_level="error", timeout_graceful_shutdown=3))
        thread = threading.Thread(
            target=run_owned_browser_server, args=(server,),
            kwargs={"sockets": [sock]}, daemon=True)
        try:
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Application kit reviewed-answer API did not start")
                time.sleep(0.02)

            local_requests = []
            external_requests = []
            page_errors = []
            manifest_path = f"/profiles/{PROFILE_ID}/applications/{APPLICATION_ID}/application-kit-manifest"
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    context = browser.new_context(
                        accept_downloads=True, viewport={"width": 1440, "height": 900},
                    )
                    try:
                        context.add_init_script(
                            "localStorage.setItem('mjobs-profile', 'fixture');")
                        origin_netloc = urlsplit(origin).netloc

                        def local_only(route):
                            request = route.request
                            parsed = urlsplit(request.url)
                            if parsed.scheme in {"blob", "data"}:
                                route.continue_()
                                return
                            if parsed.netloc != origin_netloc:
                                external_requests.append(
                                    (request.method, parsed.netloc, parsed.path))
                                route.abort()
                                return
                            local_requests.append((
                                request.method, request.url, request.post_data))
                            route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.set_default_timeout(10000)
                        page.on("pageerror",
                                lambda error: page_errors.append(str(error)))
                        page.goto(origin, wait_until="domcontentloaded")
                        page.get_by_role(
                            "navigation", name="Main navigation"
                        ).get_by_role("button", name="Applications").click()
                        card = page.locator(
                            ".application-pipeline .job-card"
                        ).filter(has_text=TITLE)
                        expect(card).to_be_visible()
                        card.click()

                        kit = page.get_by_role(
                            "region", name="Application kit review", exact=True)
                        answers = page.get_by_role(
                            "region", name="Kit reviewed answers", exact=True)
                        expect(kit).to_be_visible()
                        expect(answers).to_be_visible()
                        expect(answers.get_by_role(
                            "button", name="Add kit answer", exact=True)).to_be_enabled()
                        answers.get_by_role(
                            "button", name="Add kit answer", exact=True).click()
                        editor = answers.get_by_role(
                            "group", name="Kit answer 1", exact=True)
                        editor.get_by_role(
                            "textbox", name="Kit question", exact=True).fill(QUESTION)
                        text = editor.get_by_role(
                            "textbox", name="Kit answer", exact=True)
                        text.fill(FIRST_ANSWER)
                        reviewed = editor.get_by_role(
                            "checkbox", name="I reviewed this exact answer for this kit",
                            exact=True)
                        expect(reviewed).not_to_be_checked()
                        reviewed.check()
                        expect(kit).to_contain_text("1 reviewed answer")
                        expect(kit).to_contain_text("Nothing will be sent or submitted.")

                        with page.expect_response(
                            lambda response: response.url == origin + manifest_path
                            and response.request.method == "POST"
                        ) as first_response_info:
                            kit.get_by_role(
                                "button", name="Prepare kit for review", exact=True).click()
                        first_response = first_response_info.value
                        self.assertEqual(first_response.status, 200)
                        self.assertEqual(first_response.request.post_data_json, {
                            "generate": True,
                            "expected_profile_version": self.version,
                            "answers": [{
                                "question": QUESTION, "text": FIRST_ANSWER, "reviewed": True,
                            }],
                        })
                        first = first_response.json()
                        self.assertEqual(first["manifest_version"], 1)
                        self.assertEqual(first["application_id"], APPLICATION_ID)
                        self.assertEqual(first["profile"], {"id": PROFILE_ID, "version": self.version})
                        self.assertEqual(first["job"]["id"], JOB_ID)
                        self.assertEqual(first["mode"], "PREPARATION_ONLY")
                        self.assertIs(first["submission_authorized"], False)
                        self.assertIs(first["send_authorized"], False)
                        draft = first["artifacts"]["draft_answers"]
                        self.assertEqual(draft["version"], 1)
                        self.assertEqual(draft["profile_version"], self.version)
                        self.assertEqual(draft["job_fingerprint"], first["job"]["fingerprint"])
                        self.assertEqual(draft["sha256"]["txt"], hashlib.sha256(
                            self._expected_bytes(FIRST_ANSWER)).hexdigest())
                        first_download = self._download_draft(
                            page, kit, first, FIRST_ANSWER)
                        expect(kit).to_contain_text("Saved kit version 1")
                        expect(kit).to_contain_text("Ready for your review")
                        expect(kit).to_contain_text("Unsupported artifact")
                        expect(kit).to_contain_text("Pending fact approval")
                        self.assertEqual(kit.get_by_role(
                            "button",
                            name=re.compile("submit|send|apply", re.IGNORECASE),
                        ).count(), 0)
                        self.assertNotIn(FIRST_ANSWER, kit.inner_text())

                        text.fill(EDITED_ANSWER)
                        expect(reviewed).not_to_be_checked()
                        reviewed.check()
                        with page.expect_response(
                            lambda response: response.url == origin + manifest_path
                            and response.request.method == "POST"
                        ) as second_response_info:
                            kit.get_by_role(
                                "button", name="Prepare kit for review", exact=True).click()
                        second_response = second_response_info.value
                        self.assertEqual(second_response.status, 200)
                        self.assertEqual(second_response.request.post_data_json, {
                            "generate": True,
                            "expected_profile_version": self.version,
                            "expected_manifest_version": 1,
                            "answers": [{
                                "question": QUESTION, "text": EDITED_ANSWER, "reviewed": True,
                            }],
                        })
                        second = second_response.json()
                        self.assertEqual(second["manifest_version"], 2)
                        self.assertNotEqual(second["manifest_id"], first["manifest_id"])
                        edited_draft = second["artifacts"]["draft_answers"]
                        self.assertEqual(edited_draft["version"], 2)
                        self.assertNotEqual(
                            edited_draft["artifact_id"], draft["artifact_id"])
                        self.assertEqual(edited_draft["sha256"]["txt"], hashlib.sha256(
                            self._expected_bytes(EDITED_ANSWER)).hexdigest())
                        self.assertEqual(
                            page.request.get(
                                f"{origin}{manifest_path}s/1").json(), first)
                        self.assertEqual(
                            page.request.get(
                                f"{origin}{manifest_path}s/latest").json(), second)
                        self.assertEqual(
                            page.request.get(
                                f"{origin}/profiles/{PROFILE_ID}/documents/"
                                f"{draft['artifact_id']}/txt").body(), first_download)
                        second_download = self._download_draft(
                            page, kit, second, EDITED_ANSWER)
                        self.assertNotEqual(second_download, first_download)

                        page.reload(wait_until="domcontentloaded")
                        kit = page.get_by_role(
                            "region", name="Application kit review", exact=True)
                        expect(kit).to_contain_text("Saved kit version 2")
                        self._download_draft(page, kit, second, EDITED_ANSWER)
                        self.assertEqual(page_errors, [])
                        self.assertEqual(external_requests, [])
                        writes = [
                            (method, urlsplit(url).path, body)
                            for method, url, body in local_requests
                            if method not in {"GET", "HEAD"}
                        ]
                        self.assertEqual(
                            [(method, path) for method, path, _ in writes],
                            [("POST", manifest_path)] * 2,
                        )
                        self.assertIn('"generate":true', writes[0][2].replace(" ", ""))
                        self.assertFalse(any(
                            re.search(r"/(submit|send|apply)(?:/|$|\?)",
                                      urlsplit(url).path, re.IGNORECASE)
                            for _, url, _ in local_requests
                        ))
                    finally:
                        context.close()
                finally:
                    browser.close()

            with self.store.engine.connect() as connection:
                application = connection.execute(select(m.applications).where(
                    m.applications.c.id == APPLICATION_ID)).mappings().one()
                self.assertEqual(application["state"], "PREPARED")
                self.assertIsNone(application["submitted_at"])
                self.assertIsNone(application["confirmation"])
                operations = connection.execute(select(m.operations)).all()
                self.assertEqual(operations, [])
                attempts = connection.execute(select(m.attempts)).all()
                self.assertEqual(attempts, [])
                rows = connection.execute(select(m.application_kit_manifests).where(
                    m.application_kit_manifests.c.application_id == APPLICATION_ID,
                ).order_by(m.application_kit_manifests.c.manifest_version)).mappings().all()
                self.assertEqual([row["manifest_version"] for row in rows], [1, 2])
        finally:
            server.should_exit = True
            if thread.ident is not None:
                thread.join(timeout=10)
            sock.close()
            self.assertFalse(thread.is_alive(),
                             "Application kit reviewed-answer API did not stop")


if __name__ == "__main__":
    unittest.main()
