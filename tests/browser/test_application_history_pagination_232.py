"""Guarded mounted browser proof for scoped Pipeline application history."""
import copy
import gc
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import threading
import time
from urllib.parse import parse_qsl, urlsplit
import unittest

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


ROOT=Path(__file__).resolve().parents[2]
_OPT_IN="MJOBS_RUN_APPLICATION_HISTORY_232"


@unittest.skipUnless(os.environ.get(_OPT_IN)=="1",f"Set {_OPT_IN}=1 for guarded browser acceptance")
@unittest.skipUnless((ROOT/"apps/web/dist/index.html").is_file(),"Build apps/web before browser acceptance")
class ApplicationHistoryPagination232BrowserTests(unittest.TestCase):
    def test_pipeline_history_pages_are_bounded_and_restore_an_older_application(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-application-history-232-") as directory:
            root=Path(directory)
            store=Store(f"sqlite:///{(root/'history.db').as_posix()}")
            store.migrate();store.bind_workspace_mode("PERSONAL")
            store.save_profile(copy.deepcopy(PROFILE))
            profile_version=store.profile("fixture")["version"]
            company_id="history-company"
            base=datetime(2026,1,1,tzinfo=timezone.utc)
            with store.engine.begin() as connection:
                connection.execute(m.companies.insert().values(
                    id=company_id,name="Synthetic History Employer",domain="history.example.invalid",
                ))
                applications=[]
                for index in range(205):
                    job_id=f"history-job-{index:03d}"
                    route_id=f"history-route-{index:03d}"
                    requisition=f"history-req-{index:03d}"
                    connection.execute(m.jobs.insert().values(
                        id=job_id,company_id=company_id,requisition=requisition,
                        title=f"Synthetic role {index:03d}",description="Synthetic fixture posting",
                        skills=[],location="Remote",remote_type="REMOTE",attributes={},
                    ))
                    connection.execute(m.routes.insert().values(
                        id=route_id,job_id=job_id,company_id=company_id,provider="fixture",
                        tenant="history-fixture",requisition=requisition,url="http://127.0.0.1:1/apply",
                    ))
                    applications.append({
                        "id":f"history-app-{index:03d}","job_id":job_id,"route_id":route_id,
                        "profile_id":"fixture","profile_version":profile_version,
                        "state":"PREPARED","target":"MOCK","fact_ids":[],"trace":[],
                        "document_version":1,
                        "created_at":(base+timedelta(days=index//5)).isoformat(),
                    })
                connection.execute(m.applications.insert(),applications)

            app=create_app(store,"http://127.0.0.1:1",root/"output",
                           redis_url="redis://127.0.0.1:1/0",operation_mode="PERSONAL")
            sock=bound_browser_socket()
            origin=f"http://127.0.0.1:{sock.getsockname()[1]}"
            server=uvicorn.Server(uvicorn.Config(app,log_level="error"))
            thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
            application_reads=[]
            history_reads=[]
            targeted_reads=[]
            external_requests=[]
            try:
                thread.start()
                deadline=time.monotonic()+10
                while not server.started:
                    if not thread.is_alive() or time.monotonic()>deadline:
                        self.fail("Isolated browser API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser=playwright.chromium.launch(headless=True)
                    context=browser.new_context(viewport={"width":1365,"height":1000})

                    def local_only(route):
                        if urlsplit(route.request.url).netloc!=urlsplit(origin).netloc:
                            external_requests.append(route.request.url);route.abort()
                        else:route.continue_()

                    context.route("**/*",local_only)
                    page=context.new_page()
                    page_errors=[]
                    page.on("pageerror",lambda error:page_errors.append(str(error)))

                    closing = False

                    def record_history(response):
                        if closing or page.is_closed() or context.is_closed():
                            return
                        parsed = urlsplit(response.url)
                        if response.request.method != "GET" or parsed.path != "/applications":
                            return
                        query = dict(parse_qsl(parsed.query))
                        try:
                            payload = response.json()
                        except Exception:
                            # Browser reload/shutdown can evict an in-flight
                            # response body after navigation; never hide errors
                            # while the page is still active and idle.
                            if closing or page.is_closed() or context.is_closed():
                                return
                            raise
                        if query.get("view") == "history":
                            if query.get("history_application_id"):
                                targeted_reads.append((query, payload))
                            else:
                                history_reads.append((query, payload))
                        else:
                            application_reads.append((query, payload))

                    page.on("response", record_history)
                    try:
                        page.goto(origin,wait_until="domcontentloaded")
                        page.locator("#active-profile").select_option("fixture")
                        page.locator("details.workspace-tools > summary").click()
                        page.get_by_role("button",name="Pipeline",exact=True).click()

                        history=page.get_by_role("region",name="Application history",exact=True)
                        expect(history).to_contain_text("Page 1 · showing 40 of 205 applications")
                        expect(history.get_by_role("button",name="Open application: Synthetic History Employer — Synthetic role 204")).to_be_visible()
                        pagination=history.get_by_role("region",name="Application history pagination")
                        for page_number in range(2,7):
                            pagination.get_by_role("button",name="Next applications").click()
                            expect(history).to_contain_text(f"Page {page_number} · showing {5 if page_number==6 else 40} of 205 applications")
                        expect(history.get_by_role("button",name="Open application: Synthetic History Employer — Synthetic role 000")).to_be_visible()
                        history.get_by_role("button",name="Open application: Synthetic History Employer — Synthetic role 000").click()
                        expect(page.get_by_role("heading",name="Application details")).to_be_visible()
                        self.assertEqual(page.evaluate("localStorage.getItem('mjobs-selected-application:fixture')"),"history-app-000")

                        page.reload(wait_until="domcontentloaded")
                        expect(page.get_by_role("heading",name="Application details")).to_be_visible()
                        self.assertEqual(page.evaluate("localStorage.getItem('mjobs-selected-application:fixture')"),"history-app-000")
                        self.assertTrue(application_reads)
                        self.assertTrue(history_reads)
                        self.assertTrue(targeted_reads,"Older saved selection should use a profile-scoped summary lookup")
                        self.assertEqual(application_reads[0][1].keys(),{"applications","pending_count"})
                        self.assertEqual(len(application_reads[0][1]["applications"]),200)
                        for query,payload in history_reads:
                            self.assertEqual(query.get("profile_id"),"fixture")
                            self.assertEqual(query.get("limit"),"40")
                            self.assertEqual(payload.get("profile_id"),"fixture")
                            self.assertEqual(payload.get("total_count"),205)
                            self.assertLessEqual(len(payload.get("applications",[])),40)
                        self.assertTrue(all(query.get("profile_id")=="fixture" for query,_ in targeted_reads))
                        self.assertEqual(page_errors,[])
                        self.assertEqual(external_requests,[])
                    finally:
                        closing = True
                        page.remove_listener("response", record_history)
                        context.close()
                        browser.close()
            finally:
                server.should_exit=True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                app=None
                del store
                gc.collect()
                self.assertFalse(thread.is_alive(),"Isolated test API must stop")


if __name__=="__main__":
    unittest.main()
