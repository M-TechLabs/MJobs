"""Scoped server-side application-history pages preserve the legacy feed."""
from pathlib import Path
from datetime import datetime, timedelta, timezone
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import event

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from tests.integration.test_spine import PROFILE


class ApplicationHistoryPagination232Tests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory(prefix="mjobs-app-history-232-")
        self.root=Path(self.temporary.name)
        self.store=Store(f"sqlite:///{(self.root/'history.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE,"id":"other-profile","name":"Other profile"})
        profile_version=self.store.profile("fixture")["version"]
        other_version=self.store.profile("other-profile")["version"]
        company_id="history-company"
        base=datetime(2026,1,1,tzinfo=timezone.utc)
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=company_id,name="Synthetic History Employer",domain="history.example.invalid",
            ))
            applications=[]
            for index in range(205):
                job_id=f"history-job-{index:03d}"
                route_id=f"history-route-{index:03d}"
                application_id=f"history-app-{index:03d}"
                requisition=f"history-req-{index:03d}"
                connection.execute(m.jobs.insert().values(
                    id=job_id,company_id=company_id,requisition=requisition,
                    title=f"Synthetic role {index:03d}",description="Synthetic fixture posting",
                    skills=[],location="Remote",remote_type="REMOTE",attributes={},
                ))
                connection.execute(m.routes.insert().values(
                    id=route_id,job_id=job_id,company_id=company_id,provider="fixture",
                    tenant="history-fixture",requisition=requisition,
                    url="http://127.0.0.1:1/apply",
                ))
                # Repeated timestamps exercise the id tie-breaker across page edges.
                applications.append({
                    "id":application_id,"job_id":job_id,"route_id":route_id,
                    "profile_id":"fixture","profile_version":profile_version,
                    "state":"PREPARED","target":"MOCK","fact_ids":[],"trace":[],
                    "document_version":1,"created_at":(base+timedelta(days=index//5)).isoformat(),
                })
            connection.execute(m.applications.insert(),applications)
            foreign_job="history-foreign-job"
            foreign_route="history-foreign-route"
            connection.execute(m.jobs.insert().values(
                id=foreign_job,company_id=company_id,requisition="foreign-req",
                title="Foreign synthetic role",description="Synthetic fixture posting",
                skills=[],location="Remote",remote_type="REMOTE",attributes={},
            ))
            connection.execute(m.routes.insert().values(
                id=foreign_route,job_id=foreign_job,company_id=company_id,provider="fixture",
                tenant="history-fixture",requisition="foreign-req",url="http://127.0.0.1:1/apply",
            ))
            connection.execute(m.applications.insert().values(
                id="foreign-application",job_id=foreign_job,route_id=foreign_route,
                profile_id="other-profile",profile_version=other_version,state="PREPARED",
                target="MOCK",fact_ids=[],trace=[],document_version=1,
                created_at="2026-12-30T00:00:00+00:00",
            ))
        app=create_app(self.store,"http://127.0.0.1:1",self.root/"output",
                       redis_url="redis://127.0.0.1:1/0",operation_mode="FIXTURE")
        self.client=TestClient(app)

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temporary.cleanup()

    def test_history_pages_are_bounded_stable_and_profile_scoped(self):
        base=datetime(2026,1,1,tzinfo=timezone.utc)
        legacy=self.client.get("/applications",params={"profile_id":"fixture"})
        self.assertEqual(legacy.status_code,200,legacy.text)
        self.assertEqual(set(legacy.json()),{"applications","pending_count"})
        self.assertEqual(len(legacy.json()["applications"]),200)
        self.assertEqual(legacy.json()["pending_count"],205)

        expected=sorted(
            ((f"history-app-{index:03d}",(base+timedelta(days=index//5)).isoformat())
             for index in range(205)),
            key=lambda item:(item[1],item[0]),reverse=True,
        )
        cursor=None
        seen=[]
        first_cursor=None
        while True:
            params={"view":"history","profile_id":"fixture","limit":17}
            if cursor:
                params["cursor"]=cursor
            response=self.client.get("/applications",params=params)
            self.assertEqual(response.status_code,200,response.text)
            payload=response.json()
            self.assertEqual(payload["profile_id"],"fixture")
            self.assertEqual(payload["total_count"],205)
            self.assertEqual(payload["limit"],17)
            self.assertEqual(payload["pending_count"],205)
            self.assertLessEqual(len(payload["applications"]),17)
            self.assertTrue(all(row["profile_id"]=="fixture" for row in payload["applications"]))
            seen.extend(row["id"] for row in payload["applications"])
            if first_cursor is None:
                first_cursor=payload["next_cursor"]
            if not payload["has_more"]:
                self.assertIsNone(payload["next_cursor"])
                break
            self.assertIsNotNone(payload["next_cursor"])
            cursor=payload["next_cursor"]
        self.assertEqual(seen,[application_id for application_id,_ in expected])
        self.assertEqual(len(seen),len(set(seen)))

        foreign_cursor=self.client.get("/applications",params={
            "view":"history","profile_id":"other-profile","limit":17,"cursor":first_cursor,
        })
        self.assertEqual(foreign_cursor.status_code,422)
        changed_limit=self.client.get("/applications",params={
            "view":"history","profile_id":"fixture","limit":18,"cursor":first_cursor,
        })
        self.assertEqual(changed_limit.status_code,422)
        self.assertEqual(self.client.get("/applications",params={"view":"history"}).status_code,422)

    def test_targeted_history_summary_is_profile_checked_for_old_selection_restore(self):
        result=self.client.get("/applications",params={
            "view":"history","profile_id":"fixture","history_application_id":"history-app-000",
        })
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json()["profile_id"],"fixture")
        row=result.json()["application"]
        self.assertEqual(row["id"],"history-app-000")
        self.assertEqual(row["title"],"Synthetic role 000")
        self.assertEqual(row["company"],"Synthetic History Employer")
        self.assertIn("pipeline_status",row)
        self.assertEqual(self.client.get("/applications",params={
            "view":"history","profile_id":"other-profile","history_application_id":"history-app-000",
        }).status_code,404)

    def test_tied_history_continuation_bounds_attribution_reads_and_keeps_dashboard_exact(self):
        timestamp=datetime(2026,1,1,tzinfo=timezone.utc).isoformat()
        audit=[]
        for index in range(205):
            application_id=f"history-app-{index:03d}"
            entity_id=identity("application-tracking","fixture",application_id)
            audit.append({
                "id":f"history-status-{index:03d}","entity_id":entity_id,
                "action":"APPLICATION_PIPELINE_STATUS",
                "payload":{"status":"INTERVIEW","attribution":"USER_REPORTED","sequence":1},
                "timestamp":timestamp,
            })
        entity_zero=identity("application-tracking","fixture","history-app-000")
        for index in range(620):
            audit.append({
                "id":f"history-note-{index:04d}","entity_id":entity_zero,
                "action":"APPLICATION_NOTE",
                "payload":{"note_id":f"history-note-{index:04d}",
                           "text":"Synthetic note","sequence":index+2},
                "timestamp":timestamp,
            })
        audit.append({
            "id":"history-external-zero","entity_id":entity_zero,
            "action":"EXTERNAL_APPLICATION_REPORTED",
            "payload":{"source":"MANUAL","applied_at":timestamp,
                       "request_id":"history-external-zero","sequence":1000},
            "timestamp":timestamp,
        })
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert(),audit)
        statements=[]

        def capture(_connection,_cursor,statement,parameters,_context,_many):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append((statement,parameters))

        event.listen(self.store.engine,"before_cursor_execute",capture)
        stopped=[False]

        def stop_capture():
            if not stopped[0]:
                event.remove(self.store.engine,"before_cursor_execute",capture)
                stopped[0]=True

        self.addCleanup(stop_capture)
        cursor=None
        seen=[]
        pages=[]
        while True:
            params={"view":"history","profile_id":"fixture","limit":17}
            if cursor:
                params["cursor"]=cursor
            response=self.client.get("/applications",params=params)
            self.assertEqual(response.status_code,200,response.text)
            payload=response.json()
            pages.append(payload)
            for row in payload["applications"]:
                self.assertEqual(row["pipeline_status"],"INTERVIEW")
                self.assertEqual(row["pipeline_attribution"],"USER_REPORTED")
                seen.append(row["id"])
            if not payload["has_more"]:
                self.assertIsNone(payload["next_cursor"])
                break
            cursor=payload["next_cursor"]
        app_zero=next(row for page in pages for row in page["applications"]
                      if row["id"]=="history-app-000")
        self.assertEqual(app_zero["external_reports"], [{
            "source":"MANUAL","applied_at":timestamp,
            "request_id":"history-external-zero","sequence":1000,
            "timestamp":timestamp,
        }])
        expected=sorted(range(205),key=lambda index:(index//5,index),reverse=True)
        self.assertEqual(seen,[f"history-app-{index:03d}" for index in expected])
        dashboard=self.client.get("/profiles/fixture/dashboard/metrics")
        self.assertEqual(dashboard.status_code,200,dashboard.text)
        self.assertEqual(dashboard.json()["metrics"],{
            "jobs_discovered_today":0,"unique_jobs":206,"duplicates_merged":0,
            "new_companies":0,"direct_company_sources_added":0,"strong_matches":0,
            "applications_prepared":205,"applications_submitted":1,
            "confirmations_reported_by_you":0,"manual_reviews":0,
            "interviews":205,"offers":0,
        })
        stop_capture()
        bounded=[]
        with self.store.engine.connect() as connection:
            for statement,parameters in statements:
                params=tuple(parameters) if not isinstance(parameters,dict) else parameters
                returned=connection.exec_driver_sql(
                    f"SELECT COUNT(*) FROM ({statement}) AS measured",params
                ).scalar_one()
                bounded.append((statement,returned))
        audit_queries=[(statement,returned) for statement,returned in bounded
                       if "audit_events" in statement.lower()]
        self.assertTrue(audit_queries)
        self.assertLessEqual(max(returned for _,returned in audit_queries),500)


if __name__=="__main__":
    unittest.main()
