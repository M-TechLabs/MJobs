"""Synthetic connected Learning-tab coverage; no real provider is contacted."""
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
from services.ai.providers import AIProviderError
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
PLAN_PATH = "/profiles/{profile_id}/skill-gap-heatmap/learning-plan"


class _SyntheticPlanRouter:
    calls = []
    release_second = threading.Event()
    second_finished = threading.Event()

    def __init__(self, _configuration):
        pass

    def generate_structured(self, *, prompt, result_model, **_kwargs):
        call_number = len(type(self).calls) + 1
        type(self).calls.append(prompt)
        if call_number == 2:
            type(self).release_second.wait(timeout=60)
            type(self).second_finished.set()
        if call_number == 3:
            raise AIProviderError("AI_PROVIDER_UNAVAILABLE")
        skill_id = "PYTHON" if "PYTHON" in prompt else "GO"
        return result_model.model_validate({"themes": [{
            "stage": "FOUNDATIONS", "skill_ids": [skill_id],
        }]})


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class SkillGapLearningPlanConnectedBrowserTests(unittest.TestCase):
    def test_profile_bound_plan_success_abort_and_fallbacks(self):
        _SyntheticPlanRouter.calls = []
        _SyntheticPlanRouter.release_second = threading.Event()
        _SyntheticPlanRouter.second_finished = threading.Event()
        directory = tempfile.TemporaryDirectory(prefix="mjobs-skill-gap-plan-browser-")
        store = Store(f"sqlite:///{(Path(directory.name) / 'browser.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile({**PROFILE, "id": "fixture", "name": "Profile A",
                            "email": "a@example.test"})
        store.save_profile({**PROFILE, "id": "other", "name": "Profile B",
                            "email": "b@example.test"})
        versions = {key: store.profile(key)["version"] for key in ("fixture", "other")}
        self._seed_match(store, "fixture", versions["fixture"], "python")
        self._seed_match(store, "other", versions["other"], "go")
        store.save_ai_task_settings("fixture", {
            "skill_gap_learning_plan": {"provider": "openai", "model": "synthetic-plan"},
        })

        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(
            create_app(store, "http://127.0.0.1:1", ROOT,
                       "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
            log_level="error",
        ))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        plan_requests = []
        unexpected_writes = []
        external_requests = []
        browser = context = None
        try:
            with patch("apps.api.skill_gap_heatmap.AITaskRouter", _SyntheticPlanRouter):
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Synthetic connected API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = None
                    try:
                        context = browser.new_context()

                        def local_only(route):
                            request = route.request
                            parsed = urlsplit(request.url)
                            if parsed.netloc != urlsplit(origin).netloc:
                                external_requests.append(request.url)
                                route.abort()
                            elif (request.method == "POST" and parsed.path.startswith("/profiles/")
                                  and parsed.path.endswith("/skill-gap-heatmap/learning-plan")):
                                plan_requests.append(request)
                                route.continue_()
                            elif request.method not in {"GET", "HEAD", "OPTIONS"}:
                                unexpected_writes.append((request.method, parsed.path))
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")
                        page = context.new_page()
                        page.set_default_timeout(8000)
                        page.goto(origin, wait_until="domcontentloaded")
                        expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                        navigate_to_tab(page, "Learning")
                        expect(page.get_by_role("heading", name="Skill gap heatmap", exact=True)).to_be_visible()
                        expect(page.get_by_role("heading", name="Python", exact=True)).to_be_visible()

                        plan_region = page.get_by_role("region", name="AI learning plan", exact=True)
                        generate = plan_region.get_by_role("button", name="Generate learning plan", exact=True)
                        with page.expect_request(lambda request: request.method == "POST"
                                and urlsplit(request.url).path == PLAN_PATH.format(profile_id="fixture")) as first:
                            generate.click()
                        self._assert_bound_request(first.value, "fixture", versions["fixture"])
                        expect(plan_region.get_by_role(
                            "list", name="Foundations learning skills", exact=True
                        )).to_contain_text("Python")

                        # Hold a second A response, switch to B, then release it and
                        # prove that stale plan output cannot cross profile scope.
                        with page.expect_request(lambda request: request.method == "POST"
                                and urlsplit(request.url).path == PLAN_PATH.format(profile_id="fixture")) as held:
                            generate.click()
                        self._assert_bound_request(held.value, "fixture", versions["fixture"])
                        active_profile = page.get_by_label("Active profile", exact=True)
                        with page.expect_response(lambda response: urlsplit(response.url).path
                                == "/profiles/other/skill-gap-heatmap"):
                            active_profile.select_option("other")
                        expect(active_profile).to_have_value("other")
                        expect(page.get_by_role("heading", name="Go", exact=True)).to_be_visible()
                        other_region = page.get_by_role("region", name="AI learning plan", exact=True)
                        with page.expect_request(lambda request: request.method == "POST"
                                and urlsplit(request.url).path == PLAN_PATH.format(profile_id="other")) as disabled:
                            other_region.get_by_role(
                                "button", name="Generate learning plan", exact=True).click()
                        self._assert_bound_request(disabled.value, "other", versions["other"])
                        expect(other_region.get_by_role("status")).to_contain_text("disabled")
                        _SyntheticPlanRouter.release_second.set()
                        self.assertTrue(_SyntheticPlanRouter.second_finished.wait(timeout=5))
                        expect(other_region.get_by_role(
                            "list", name="Foundations learning skills", exact=True
                        )).to_have_count(0)
                        expect(other_region.get_by_text("Python", exact=True)).to_have_count(0)
                        expect(page.get_by_role("heading", name="Go", exact=True)).to_be_visible()

                        # B's synthetic provider failure must leave its heatmap intact.
                        store.save_ai_task_settings("other", {
                            "skill_gap_learning_plan": {
                                "provider": "openai", "model": "synthetic-plan",
                            },
                        })
                        active_profile.select_option("fixture")
                        expect(page.get_by_role("heading", name="Python", exact=True)).to_be_visible()
                        with page.expect_response(lambda response: urlsplit(response.url).path
                                == "/profiles/other/skill-gap-heatmap"):
                            active_profile.select_option("other")
                        expect(page.get_by_role("heading", name="Go", exact=True)).to_be_visible()
                        other_region = page.get_by_role("region", name="AI learning plan", exact=True)
                        with page.expect_request(lambda request: request.method == "POST"
                                and urlsplit(request.url).path == PLAN_PATH.format(profile_id="other")) as unavailable:
                            other_region.get_by_role(
                                "button", name="Generate learning plan", exact=True).click()
                        self._assert_bound_request(unavailable.value, "other", versions["other"])
                        expect(other_region.get_by_role("status")).to_contain_text("unavailable")
                        expect(page.get_by_role("heading", name="Go", exact=True)).to_be_visible()
                        self.assertEqual(len(plan_requests), 4)
                        self.assertEqual(len(_SyntheticPlanRouter.calls), 3)
                        self.assertNotIn("GO", _SyntheticPlanRouter.calls[0])
                        self.assertNotIn("PYTHON", _SyntheticPlanRouter.calls[2])
                        self.assertEqual(unexpected_writes, [])
                        self.assertEqual(external_requests, [])
                    finally:
                        primary = sys.exception()
                        cleanup_errors = []
                        for resource in (context, browser):
                            if resource is not None:
                                try:
                                    resource.close()
                                except BaseException as error:
                                    cleanup_errors.append(error)
                        if cleanup_errors:
                            errors = ([primary] if primary is not None else []) + cleanup_errors
                            raise BaseExceptionGroup(
                                "Browser test and shutdown errors", errors,
                            )
        finally:
            _SyntheticPlanRouter.release_second.set()
            primary = sys.exception()
            cleanup_errors = []
            for cleanup in (
                lambda: setattr(server, "should_exit", True),
                lambda: thread.join(timeout=5),
                sock.close,
                store.engine.dispose,
                directory.cleanup,
            ):
                try:
                    cleanup()
                except BaseException as error:
                    cleanup_errors.append(error)
            if cleanup_errors:
                errors = ([primary] if primary is not None else []) + cleanup_errors
                raise BaseExceptionGroup("Fixture and browser test cleanup errors", errors)
        self.assertFalse(thread.is_alive(), "Synthetic connected API did not stop")

    @staticmethod
    def _assert_bound_request(request, profile_id, version):
        headers = {key.lower(): value for key, value in request.headers.items()}
        body = request.post_data_json
        if body != {"profile_version": version}:
            raise AssertionError(f"Unexpected request body: {body!r}")
        if headers.get("x-profile-id") != profile_id:
            raise AssertionError(f"Unexpected profile header: {headers.get('x-profile-id')!r}")

    @staticmethod
    def _seed_match(store, profile_id, profile_version, skill):
        suffix = f"{profile_id}-{skill}"
        company_id = f"learning-plan-company-{suffix}"
        job_id = f"learning-plan-job-{suffix}"
        with store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=company_id, name=f"Synthetic Employer {profile_id}",
                domain="example.test",
            ))
            connection.execute(m.jobs.insert().values(
                id=job_id, company_id=company_id, requisition=suffix,
                title="Synthetic systems role", description="Synthetic posting",
                skills=[skill], location="Remote", remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.matches.insert().values(
                id=f"learning-plan-match-{suffix}", job_id=job_id,
                profile_id=profile_id, profile_version=profile_version, score=42.0,
                missing=[skill], components={"requirements": [{
                    "skill": skill, "strength": "REQUIRED",
                    "profile_evidence": "NO_APPROVED_EVIDENCE",
                }]},
            ))


if __name__ == "__main__":
    unittest.main()
