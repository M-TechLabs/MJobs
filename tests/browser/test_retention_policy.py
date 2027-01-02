"""Connected browser acceptance for saved retention policy settings."""
from datetime import datetime, timedelta, timezone
import os
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from workers.transient_retention import CONFIG_ENV
from cli.ui_navigation import navigate_to_tab

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class RetentionPolicyBrowserTests(unittest.TestCase):
    def test_activity_saves_and_reloads_policy_without_running_cleanup(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-retention-policy-browser-") as directory:
            root = Path(directory).resolve()
            managed = root / "transient" / "screenshots"
            managed.mkdir(parents=True)
            stale = managed / "synthetic-stale.png"
            stale.write_bytes(b"synthetic artifact; browser test never runs worker")
            old = (datetime.now(timezone.utc) - timedelta(days=60)).timestamp()
            os.utime(stale, (old, old))
            summary = root / ".retention" / "last-sweep.json"
            output_dir = root / "output"
            output_dir.mkdir()
            config = {
                "configured_root": str(root),
                "allowed_roots": [str(root)],
                "rules": [{
                    "id": "browser-screenshots",
                    "category": "DEBUG_SCREENSHOT",
                    "relative_root": "transient/screenshots",
                    "pattern": "*.png",
                    "max_age_days": 30,
                }],
                "summary_path": str(summary),
                "dry_run": False,
                "prune_enabled": True,
            }
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            store.migrate()
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", output_dir,
                           operation_mode="PERSONAL"),
                log_level="error",
            ))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            with patch.dict(os.environ, {CONFIG_ENV: json.dumps(config)}):
                thread.start()
                try:
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated retention API did not start")
                        time.sleep(0.02)

                    external = []
                    policy_methods = []
                    data_flow_methods = []
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        context = browser.new_context()

                        def local_only(route):
                            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                external.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.set_default_timeout(10000)
                        page.on("request", lambda request: policy_methods.append(
                            (request.method, urlsplit(request.url).path))
                            if urlsplit(request.url).path in {
                                "/retention/policy", "/retention/preview"} else None)
                        page.on("request", lambda request: data_flow_methods.append(
                            (request.method, urlsplit(request.url).path))
                            if urlsplit(request.url).path == "/retention/data-flow" else None)
                        page.goto(origin, wait_until="domcontentloaded")
                        with page.expect_response(lambda response:
                                response.request.method == "GET"
                                and urlsplit(response.url).path == "/retention/policy") as initial:
                            navigate_to_tab(page, "Activity")
                        initial_response = initial.value
                        self.assertEqual(initial_response.status, 200, initial_response.text())
                        self.assertFalse(initial_response.json()["enabled"])
                        self.assertTrue(initial_response.json()["pruning_allowed"])

                        panel = page.get_by_role("region", name="Retention settings")
                        preview = page.get_by_role("region", name="Transient data retention")

                        def open_retention_settings(*, expect_closed=False):
                            disclosure = page.locator("details.activity-settings-disclosure")
                            expect(disclosure).to_have_count(1)
                            expect(disclosure.locator("summary")).to_be_visible()
                            if expect_closed:
                                self.assertFalse(disclosure.evaluate("element => element.open"),
                                                 "Retention settings are secondary and start on demand")
                            if not disclosure.evaluate("element => element.open"):
                                disclosure.locator("summary").click()
                            self.assertTrue(disclosure.evaluate("element => element.open"))

                        open_retention_settings(expect_closed=True)

                        def assert_privacy_disclosure():
                            disclosure = panel.get_by_role(
                                "group", name="Data storage, external transfers, and secret handling")
                            expect(disclosure).to_be_visible()
                            expect(disclosure).to_contain_text(
                                "This view lists operator-configured transient rules for Debug screenshots. "
                                "These rules apply only within the server-configured root and file patterns.")
                            expect(disclosure).to_contain_text(
                                "The server determines which files match when it evaluates those rules.")
                            expect(disclosure).to_contain_text(
                                "Employer-source Verify cards show the saved HTTPS origin before you choose Verify; collection can contact configured source endpoints when you run it or scheduled monitoring runs.")
                            expect(disclosure).to_contain_text(
                                "A saved OpenAI credential sends requests to https://api.openai.com only when an OpenAI evaluation is explicitly requested.")
                            expect(disclosure).to_contain_text(
                                "The AI plan shows its selected provider.")
                            expect(disclosure).to_contain_text(
                                "A disabled AI provider makes no model calls during preview.")
                            expect(disclosure).to_contain_text(
                                "Runtime-configured AI plans identify the provider but do not record its destination, so review the configured service before evaluation.")
                            expect(disclosure).to_contain_text(
                                "Gmail verification uses Google’s Gmail service only after a read-only connection is configured and you choose Scan.")
                            expect(disclosure).to_contain_text(
                                "A scan checks up to 10 recent message headers and may fetch matching message bodies.")
                            expect(disclosure).to_contain_text(
                                "A local fictional-job fixture does not contact an employer.")
                            expect(disclosure).to_contain_text(
                                "Local retention rules cover only the configured transient files. For AI scoring, provider retention and deletion are unknown. MJobs cleanup does not establish deletion of data sent to a provider.")
                            expect(disclosure).to_contain_text(
                                "Chromium session data is kept in an MJobs-managed browser profile isolated by application.")
                            expect(disclosure).to_contain_text(
                                "Transient cleanup rules reject protected path components such as \"tokens\" and \"sessions\", so this cleanup setting does not manage browser sessions or credentials.")
                            expect(disclosure).to_contain_text(
                                "This panel does not describe operator or system backup settings.")
                            expect(disclosure).to_contain_text(
                                "Viewing or saving these settings calls the MJobs settings API.")
                            expect(disclosure).to_contain_text(
                                "Application records use the configured database, which your deployment can host locally or remotely.")

                        assert_privacy_disclosure()
                        self.assertEqual(data_flow_methods, [], "data-flow readback waits for explicit user action")
                        with page.expect_response(lambda response:
                                response.request.method == "GET"
                                and urlsplit(response.url).path == "/retention/data-flow") as data_flow_response:
                            panel.get_by_role("button", name="Show data-flow policy").click()
                        self.assertEqual(data_flow_response.value.status, 200, data_flow_response.value.text())
                        data_flow = panel.get_by_role("status", name="Verified data-flow policy")
                        expect(data_flow).to_be_visible()
                        expect(data_flow).to_contain_text("Storage uses the configured workspace and database.")
                        expect(data_flow).to_contain_text("Application browser sessions are isolated.")
                        expect(data_flow).to_contain_text("The server stores saved credentials in encrypted form.")
                        expect(data_flow).to_contain_text("Provider retention is unknown.")
                        expect(data_flow).to_contain_text("This policy describes available workflows.")
                        expect(data_flow).to_contain_text("Review the saved origin on the source’s Verify card.")
                        expect(data_flow).to_contain_text("Source collection can run manually or on a configured schedule.")
                        expect(data_flow).to_contain_text("Review the selected provider in the AI plan.")
                        expect(data_flow).to_contain_text("It can receive job title, company, job description, and deterministic match score.")
                        expect(data_flow).to_contain_text("A Gmail scan sends the saved refresh token and configured OAuth client credentials to Google to request read-only access.")
                        expect(data_flow).to_contain_text("Gmail scanning is an explicit action to Google Gmail.")
                        expect(data_flow).to_contain_text("Disconnecting Gmail removes the saved token from MJobs and requests revocation from Google when OAuth is configured.")
                        self.assertEqual(data_flow_methods, [("GET", "/retention/data-flow")])
                        expect(panel).to_contain_text("Maximum age")
                        enabled = panel.get_by_role("checkbox", name="Enable scheduled cleanup")
                        self.assertFalse(enabled.is_checked())
                        panel.get_by_role("spinbutton", name="Maximum age for Debug screenshots").fill("12")
                        enabled.check()
                        panel.get_by_role("checkbox", name=(
                            "I understand cleanup applies only to operator-configured transient rules. File eligibility depends on the server-configured root and path guards."
                        )).check()

                        with page.expect_response(lambda response:
                                response.request.method == "PUT"
                                and urlsplit(response.url).path == "/retention/policy") as saved:
                            panel.get_by_role("button", name="Save retention settings").click()
                        saved_response = saved.value
                        self.assertEqual(saved_response.status, 200, saved_response.text())
                        saved_policy = saved_response.json()
                        self.assertTrue(saved_policy["enabled"])
                        self.assertTrue(saved_policy["pruning_allowed"])
                        self.assertEqual(saved_policy["revision"], 1)
                        self.assertEqual(saved_policy["rules"][0]["max_age_days"], 12)
                        expect(preview).to_contain_text("Cleanup permission: Allowed by saved settings")
                        expect(preview).to_contain_text("Saved policy revision: 1")
                        self.assertTrue(stale.is_file(), "saving policy never invokes cleanup")
                        self.assertFalse(summary.exists(), "policy save must not write a sweep receipt")

                        page.reload(wait_until="domcontentloaded")
                        with page.expect_response(lambda response:
                                response.request.method == "GET"
                                and urlsplit(response.url).path == "/retention/policy") as reloaded:
                            navigate_to_tab(page, "Activity")
                        reloaded_response = reloaded.value
                        self.assertEqual(reloaded_response.status, 200, reloaded_response.text())
                        self.assertEqual(reloaded_response.json()["revision"], 1)
                        self.assertTrue(reloaded_response.json()["enabled"])
                        self.assertEqual(reloaded_response.json()["rules"][0]["max_age_days"], 12)
                        panel = page.get_by_role("region", name="Retention settings")
                        open_retention_settings()
                        assert_privacy_disclosure()
                        expect(panel.get_by_role("button", name="Show data-flow policy")).to_be_visible()
                        expect(panel.get_by_role("status", name="Verified data-flow policy")).to_have_count(0)
                        self.assertEqual(data_flow_methods, [("GET", "/retention/data-flow")],
                                         "reload does not automatically fetch data-flow details")
                        expect(panel.get_by_role("checkbox", name="Enable scheduled cleanup")).to_be_checked()
                        expect(panel.get_by_role("spinbutton", name="Maximum age for Debug screenshots")).to_have_value("12")
                        self.assertTrue(stale.is_file(), "reload reads saved settings but does not clean files")

                        panel.get_by_role("checkbox", name="Enable scheduled cleanup").uncheck()
                        panel.get_by_role("checkbox", name=(
                            "I understand cleanup applies only to operator-configured transient rules. File eligibility depends on the server-configured root and path guards."
                        )).check()
                        with page.expect_response(lambda response:
                                response.request.method == "PUT"
                                and urlsplit(response.url).path == "/retention/policy") as disabled:
                            panel.get_by_role("button", name="Save retention settings").click()
                        disabled_response = disabled.value
                        self.assertEqual(disabled_response.status, 200, disabled_response.text())
                        self.assertFalse(disabled_response.json()["enabled"])
                        self.assertEqual(disabled_response.json()["revision"], 2)
                        expect(preview).to_contain_text("Cleanup permission: Disabled by saved settings")
                        expect(preview).to_contain_text("Saved policy revision: 2")
                        expect(preview).not_to_contain_text("Allowed by saved settings")
                        expect(preview).not_to_contain_text("Delete listed temporary data")
                        self.assertTrue(stale.is_file(), "saving or previewing disabled policy never cleans files")
                        self.assertFalse(summary.exists())
                        self.assertGreaterEqual(policy_methods.count(("GET", "/retention/policy")), 2)
                        self.assertEqual(policy_methods.count(("PUT", "/retention/policy")), 2)
                        self.assertGreaterEqual(policy_methods.count(("GET", "/retention/preview")), 4)
                        self.assertTrue(all(
                            (method == "GET" and path in {"/retention/policy", "/retention/preview"})
                            or (method == "PUT" and path == "/retention/policy")
                            for method, path in policy_methods
                        ), "retention UI may only read policy/preview or save settings")
                        self.assertFalse(external, "browser requests must remain local")
                        context.close()
                        browser.close()
                finally:
                    server.should_exit = True
                    thread.join(timeout=10)
                    sock.close()
                    store.engine.dispose()
                    self.assertFalse(thread.is_alive(), "Isolated retention API must stop")


if __name__ == "__main__":
    unittest.main()
