"""Connected Chromium acceptance for profile-scoped pipeline preparation."""
from copy import deepcopy
from contextlib import contextmanager
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select, update
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE
from cli.ui_navigation import navigate_to_tab


ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def _cleanup_preserving_failure(actions):
    """Run every fixture cleanup without hiding the original assertion error."""
    failures = []
    try:
        yield
    except BaseException as error:
        failures.append(error)
    finally:
        for action in actions:
            try:
                action()
            except BaseException as error:
                failures.append(error)
    if len(failures) > 1:
        raise BaseExceptionGroup("Browser fixture and cleanup failures", failures)
    if failures:
        raise failures[0]


class PipelineWorkbenchFixtureCleanupTests(unittest.TestCase):
    def test_original_and_cleanup_errors_survive_and_later_guards_run(self):
        original = AssertionError("synthetic functional failure")
        teardown = AssertionError("synthetic teardown failure")
        calls = []

        def fail_cleanup():
            calls.append("cleanup")
            raise teardown

        with self.assertRaises(BaseExceptionGroup) as caught:
            with _cleanup_preserving_failure([
                fail_cleanup, lambda: calls.append("network guard"),
            ]):
                raise original
        self.assertEqual(caught.exception.exceptions, (original, teardown))
        self.assertEqual(calls, ["cleanup", "network guard"])

    def test_original_error_is_preserved_when_cleanup_succeeds(self):
        original = AssertionError("synthetic functional failure")
        calls = []
        with self.assertRaises(AssertionError) as caught:
            with _cleanup_preserving_failure([lambda: calls.append("closed")]):
                raise original
        self.assertIs(caught.exception, original)
        self.assertEqual(calls, ["closed"])

    def test_cleanup_failure_cannot_turn_a_successful_body_into_a_pass(self):
        refusal = AssertionError("synthetic network guard refusal")

        def fail_guard():
            raise refusal

        with self.assertRaises(AssertionError) as caught:
            with _cleanup_preserving_failure([fail_guard]):
                pass
        self.assertIs(caught.exception, refusal)


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class PipelineWorkbenchBrowserTests(unittest.TestCase):
    def test_pipeline_prepare_queues_and_refreshes_profile_scoped_status(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-pipeline-workbench-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'pipeline-workbench.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(deepcopy(PROFILE))
            store.save_profile({
                **deepcopy(PROFILE), "id": "other-profile",
                "name": "Other Synthetic Profile", "email": "other@example.test",
            })
            self._seed_profile_job(store, "fixture", "a" * 64,
                                    "Synthetic Pipeline Engineer", "Synthetic Pipeline Employer")
            self._seed_profile_job(store, "other-profile", "b" * 64,
                                    "Foreign Synthetic Role", "Foreign Synthetic Employer")

            with store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.id == "a" * 64).values(
                    attributes={"status": "CLOSED"}))

            app = create_app(
                store, "http://127.0.0.1:1", root,
                "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True,
            )
            external_requests = []
            forbidden_writes = []
            page_errors = []

            def stop_api():
                server.should_exit = True
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive(), "Isolated browser API must stop")

            with _cleanup_preserving_failure([
                stop_api, sock.close, store.engine.dispose,
                lambda: self.assertEqual(page_errors, []),
                lambda: self.assertEqual(external_requests, []),
                lambda: self.assertEqual(forbidden_writes, []),
            ]):
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated pipeline workbench API did not start")
                    time.sleep(0.02)

                browser_cleanup = []
                with sync_playwright() as playwright, _cleanup_preserving_failure(browser_cleanup):
                    browser = playwright.chromium.launch(headless=True)
                    browser_cleanup.append(browser.close)
                    context = browser.new_context(viewport={"width": 1365, "height": 1000})
                    browser_cleanup.insert(0, context.close)
                    context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external_requests.append(route.request.url)
                            route.abort()
                        elif route.request.method not in {"GET", "HEAD", "OPTIONS"} and not (
                            route.request.method == "POST"
                            and urlsplit(route.request.url).path
                            == "/profiles/fixture/pipeline-workbench/" + "a" * 64 + "/prepare"
                        ):
                            forbidden_writes.append((
                                route.request.method, urlsplit(route.request.url).path,
                            ))
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(10000)
                    page.on("pageerror", lambda error: page_errors.append(str(error)))
                    response = page.goto(origin, wait_until="domcontentloaded")
                    self.assertIsNotNone(response)
                    self.assertEqual(response.status, 200)
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")

                    navigate_to_tab(page, "Pipeline")
                    workbench = page.get_by_role("region", name="Pipeline workbench")
                    expect(workbench).to_be_visible()
                    expect(workbench.get_by_role(
                        "combobox", name="Group by readiness", exact=True,
                    )).to_be_visible()
                    expect(workbench).to_contain_text("Synthetic Pipeline Engineer")
                    expect(workbench).to_contain_text("Synthetic Pipeline Employer")
                    expect(workbench).not_to_contain_text("Foreign Synthetic")
                    prepare_button = workbench.get_by_role(
                        "button", name="Prepare application documents", exact=True,
                    )
                    expect(workbench).to_contain_text(
                        "This job is marked closed, filled, expired, or removed.")
                    expect(prepare_button).to_have_count(0)
                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "Pipeline")
                    expect(workbench).to_contain_text(
                        "This job is marked closed, filled, expired, or removed.")
                    expect(prepare_button).to_have_count(0)
                    with store.engine.begin() as connection:
                        self.assertEqual(connection.execute(select(m.operations.c.id).where(
                            m.operations.c.kind == "PREPARE")).all(), [])
                        connection.execute(update(m.jobs).where(m.jobs.c.id == "a" * 64).values(
                            attributes={"status": "ACTIVE"}))
                    workbench.get_by_role("button", name="Refresh readiness", exact=True).click()
                    expect(workbench).not_to_contain_text(
                        "This job is marked closed, filled, expired, or removed.")
                    expect(prepare_button).to_be_enabled()

                    endpoint = "/profiles/fixture/pipeline-workbench/" + "a" * 64 + "/prepare"
                    with page.expect_response(lambda value:
                            value.request.method == "POST" and
                            urlsplit(value.url).path == endpoint) as queued:
                        prepare_button.click()
                    self.assertEqual(queued.value.status, 202, queued.value.text())
                    accepted = queued.value.json()
                    self.assertTrue(accepted["request_id"])
                    self.assertEqual(accepted["job_id"], "a" * 64)
                    self.assertEqual(accepted["state"], "QUEUED")
                    self.assertEqual(accepted["next_action"], "REFRESH_WORKBENCH")
                    self.assertTrue(accepted["operation_id"])
                    self.assertNotIn("private", queued.value.text().casefold())
                    expect(workbench.get_by_text(
                        "Preparation queued. It has not been submitted.", exact=True,
                    )).to_be_visible()

                    with page.expect_response(lambda value:
                            value.request.method == "GET" and
                            urlsplit(value.url).path == "/profiles/fixture/pipeline-workbench") as refreshed:
                        workbench.get_by_role("button", name="Refresh readiness", exact=True).click()
                    self.assertEqual(refreshed.value.status, 200, refreshed.value.text())
                    payload = refreshed.value.json()
                    self.assertEqual(payload["profile_id"], "fixture")
                    self.assertEqual(payload["items"][0]["job_id"], "a" * 64)
                    self.assertEqual(payload["items"][0]["stage"], "PREPARING")
                    self.assertNotIn("b" * 64, {item["job_id"] for item in payload["items"]})
                    expect(workbench).to_contain_text("Preparation in progress")
                    expect(workbench).not_to_contain_text("Foreign Synthetic")

                    with store.engine.connect() as connection:
                        rows = list(connection.execute(select(m.operations).where(
                            m.operations.c.kind == "PREPARE",
                        )).mappings())
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["entity_id"], "fixture")
                    self.assertEqual(rows[0]["params"]["job_id"], "a" * 64)
                    self.assertEqual(rows[0]["params"]["request_id"], accepted["request_id"])
                    self.assertNotIn("private=synthetic", repr(payload))
                    self.assertNotIn("example.test", repr(payload))

                    with store.engine.begin() as connection:
                        connection.execute(update(m.matches).where(
                            m.matches.c.job_id == "a" * 64,
                            m.matches.c.profile_id == "fixture",
                        ).values(score=None))
                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "Pipeline")
                    workbench = page.get_by_role("region", name="Pipeline workbench")
                    unscored = workbench.get_by_text("Unknown score — not treated as zero", exact=True)
                    expect(unscored).to_be_visible()
                    for width in (390, 1024, 1030, 1040, 1200, 1280, 1440):
                        page.set_viewport_size({"width": width, "height": 900})
                        document_width = page.evaluate("document.documentElement.scrollWidth")
                        self.assertLessEqual(
                            document_width, width,
                            f"Pipeline page overflows horizontally at {width}px: {document_width}px",
                        )
                        match_cell = workbench.locator(".pipeline-cell-match").filter(
                            has_text="Unknown score — not treated as zero",
                        )
                        cell_rect = match_cell.bounding_box()
                        chip_rect = match_cell.locator(".status-chip").bounding_box()
                        self.assertIsNotNone(cell_rect)
                        self.assertIsNotNone(chip_rect)
                        self.assertLessEqual(
                            chip_rect["x"] + chip_rect["width"],
                            cell_rect["x"] + cell_rect["width"] + 1,
                            f"Unscored chip exceeds its match track at {width}px",
                        )

    @staticmethod
    def _seed_profile_job(store, profile_id, job_id, title, company_name):
        profile_version = store.profile(profile_id)["version"]
        company_id = f"company-{profile_id}"
        route_id = f"route-{profile_id}"
        with store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=company_id, name=company_name,
                domain=f"{profile_id}.example.test",
            ))
            connection.execute(m.jobs.insert().values(
                id=job_id, company_id=company_id, requisition=f"REQ-{profile_id}",
                title=title, description="Synthetic role for local browser acceptance.",
                skills=["python"], location="Remote", remote_type="REMOTE",
                attributes={},
            ))
            connection.execute(m.matches.insert().values(
                id=f"match-{profile_id}", job_id=job_id, profile_id=profile_id,
                profile_version=profile_version, score=88, missing=[],
                components={"skills": 88},
            ))
            connection.execute(m.routes.insert().values(
                id=route_id, job_id=job_id, company_id=company_id,
                provider="greenhouse", tenant=f"tenant-{profile_id}",
                requisition=f"REQ-{profile_id}",
                url=f"https://jobs.example.test/{profile_id}?private=synthetic",
            ))


if __name__ == "__main__":
    unittest.main()
