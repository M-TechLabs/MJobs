"""Scoped server-side application-history pages preserve the legacy feed."""
from pathlib import Path
from datetime import datetime, timedelta, timezone
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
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


if __name__=="__main__":
    unittest.main()
