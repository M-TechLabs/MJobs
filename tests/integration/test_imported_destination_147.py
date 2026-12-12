"""Two imported source postings resolve to one safely prepared application."""
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.company_feed import import_company_feed_jobs
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


class ImportedDestination147Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-imported-destination-147-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "bridge.db"
        self.origin = "http://127.0.0.1:1"
        self.store = Store(f"sqlite:///{self.db.as_posix()}")
        self.addCleanup(lambda: self.store.engine.dispose())
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "bridge-company", "name": "Synthetic Bridge Employer",
                "domain": "bridge.example.test",
            })
        self.sources = [upsert_company_job_source(
            self.store, company_id="bridge-company", provider="greenhouse",
            tenant_identifier="bridge-tenant", feed_url=f"https://{source}.example.test/jobs.xml",
            collection_strategy="RSS", discovered_automatically=True,
        ) for source in ("listing-one", "listing-two")]
        route_url = "https://boards.greenhouse.io/bridge/jobs/REQ-147"
        for source in self.sources:
            import_company_feed_jobs(
                self.store, company_id="bridge-company", source_id=source["id"],
                provider="greenhouse", tenant="bridge-tenant", endpoint=source["endpoint"],
                strategy="RSS", items=[{
                    "guid": "REQ-147", "title": "Platform Engineer",
                    "description": "Build synthetic Python and SQL services.",
                    "location": "Remote", "link": route_url,
                }], fetch_available=True,
            )
        # A distinct requisition with the same company, ATS tenant, title, and
        # comparable description is a separate destination, not another route
        # for the first canonical job.
        import_company_feed_jobs(
            self.store, company_id="bridge-company", source_id=self.sources[0]["id"],
            provider="greenhouse", tenant="bridge-tenant", endpoint=self.sources[0]["endpoint"],
            strategy="RSS", items=[{
                "guid": "REQ-148", "title": "Platform Engineer",
                "description": "Build synthetic Python and SQL services.",
                "location": "Remote",
                "link": "https://boards.greenhouse.io/bridge/jobs/REQ-148",
            }], fetch_available=True,
        )
        with self.store.engine.connect() as connection:
            self.jobs = [dict(row) for row in connection.execute(select(m.jobs)).mappings()]
            self.postings = [dict(row) for row in connection.execute(select(m.postings)).mappings()]
            self.routes = [dict(row) for row in connection.execute(select(m.routes)).mappings()]
        self.environment = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url, "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.origin, "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.client = TestClient(create_app(self.store, self.origin, self.root, operation_mode="FIXTURE"))
        self.addCleanup(self.client.close)

    def test_imported_postings_prepare_one_durable_route_bound_application(self):
        self.assertEqual(len(self.jobs), 2)
        by_req = {job["requisition"]: job for job in self.jobs}
        job, other_job = by_req["REQ-147"], by_req["REQ-148"]
        self.assertNotEqual(job["id"], other_job["id"])
        self.assertEqual(len(self.postings), 3)
        canonical_postings = [p for p in self.postings if p["job_id"] == job["id"]]
        other_postings = [p for p in self.postings if p["job_id"] == other_job["id"]]
        self.assertEqual(len(canonical_postings), 2)
        self.assertEqual(len({p["source"] for p in canonical_postings}), 2)
        self.assertEqual(len(other_postings), 1)
        self.assertEqual(len(self.routes), 2)
        route_by_req = {route["requisition"]: route for route in self.routes}
        route, other_route = route_by_req["REQ-147"], route_by_req["REQ-148"]
        self.assertEqual(route["job_id"], job["id"])
        self.assertEqual(other_route["job_id"], other_job["id"])

        application_id = identity(job["id"], "fixture")
        admitted = self.client.post("/applications", json={
            "profile_id": "fixture", "job_id": job["id"],
            "request_id": "imported-destination-147", "expected_profile_version": self.store.profile("fixture")["version"],
            "route_mode": "THIS_ROUTE", "route_id": route["id"],
        })
        self.assertEqual(admitted.status_code, 202, admitted.text)
        data = admitted.json()
        self.assertEqual(data["application_id"], application_id)
        self.assertEqual(data["route_ids"], [route["id"]])
        operation_id = data["operation_id"]
        with patch("workers.tasks.apply_mock", side_effect=AssertionError("prepare must not submit")):
            result = execute_operation(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)

        def operations_for(request_id):
            with self.store.engine.connect() as connection:
                return [dict(row) for row in connection.execute(select(m.operations).where(
                    m.operations.c.kind == "PREPARE",
                    m.operations.c.entity_id == "fixture",
                    m.operations.c.params["request_id"].as_string() == request_id,
                ).order_by(m.operations.c.id)).mappings()]

        original_ops = operations_for("imported-destination-147")
        self.assertEqual([row["id"] for row in original_ops], [operation_id])
        self.assertEqual(original_ops[0]["state"], "COMPLETED")

        # Exact request replay uses the same request ID and payload.
        replay = self.client.post("/applications", json={
            "profile_id": "fixture", "job_id": job["id"],
            "request_id": "imported-destination-147",
            "expected_profile_version": self.store.profile("fixture")["version"],
            "route_mode": "THIS_ROUTE", "route_id": route["id"],
        })
        self.assertEqual(replay.status_code, 202, replay.text)
        replay_data = replay.json()
        self.assertEqual(replay_data["application_id"], application_id)
        self.assertEqual(replay_data["route_ids"], [route["id"]])
        replay_ops = operations_for("imported-destination-147")
        self.assertEqual(replay_data["operation_id"], replay_ops[-1]["id"])
        self.assertEqual(len(replay_ops), 1)
        self.assertEqual(replay_data["operation_id"], operation_id)
        self.assertEqual(replay_ops[0]["state"], "COMPLETED")

        # Select the genuinely different destination explicitly and prepare
        # its own application; preparation never invokes a submission adapter.
        other_admitted = self.client.post("/applications", json={
            "profile_id": "fixture", "job_id": other_job["id"],
            "request_id": "imported-destination-147-other",
            "expected_profile_version": self.store.profile("fixture")["version"],
            "route_mode": "THIS_ROUTE", "route_id": other_route["id"],
        })
        self.assertEqual(other_admitted.status_code, 202, other_admitted.text)
        other_data = other_admitted.json()
        self.assertEqual(other_data["application_id"], identity(other_job["id"], "fixture"))
        self.assertEqual(other_data["route_ids"], [other_route["id"]])
        with patch("workers.tasks.apply_mock", side_effect=AssertionError("prepare must not submit")):
            other_result = execute_operation(other_data["operation_id"])
        self.assertEqual(other_result["status"], "COMPLETED", other_result)

        # A distinct request ID is a new preparation request, not a replay.
        fresh_request = self.client.post("/applications", json={
            "profile_id": "fixture", "job_id": job["id"],
            "request_id": "imported-destination-147-retry",
            "expected_profile_version": self.store.profile("fixture")["version"],
            "route_mode": "THIS_ROUTE", "route_id": route["id"],
        })
        self.assertEqual(fresh_request.status_code, 202, fresh_request.text)
        fresh_data = fresh_request.json()
        self.assertEqual(fresh_data["application_id"], application_id)
        self.assertEqual(fresh_data["route_ids"], [route["id"]])
        self.assertEqual(len(operations_for("imported-destination-147-retry")), 1)
        with patch("workers.tasks.apply_mock", side_effect=AssertionError("prepare must not submit")):
            fresh_result = execute_operation(fresh_data["operation_id"])
        self.assertEqual(fresh_result["status"], "COMPLETED", fresh_result)
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.db.as_posix()}")
        with self.store.engine.connect() as connection:
            apps = [dict(row) for row in connection.execute(select(m.applications)).mappings()]
            postings = [dict(row) for row in connection.execute(select(m.postings)).mappings()]
        self.assertEqual(len(apps), 2)
        apps_by_job = {app["job_id"]: app for app in apps}
        self.assertEqual((apps_by_job[job["id"]]["profile_id"], apps_by_job[job["id"]]["route_id"]),
                         ("fixture", route["id"]))
        self.assertEqual((apps_by_job[other_job["id"]]["profile_id"], apps_by_job[other_job["id"]]["route_id"]),
                         ("fixture", other_route["id"]))
        self.assertEqual(len(postings), 3)
        self.assertEqual(
            {p["source"] for p in postings},
            {f"company-feed:{s['id']}" for s in self.sources}
            | {f"company-feed:{self.sources[0]['id']}"},
        )
        self.assertEqual({p["job_id"] for p in postings}, {job["id"], other_job["id"]})
        with self.store.engine.connect() as connection:
            persisted_prepares = [dict(row) for row in connection.execute(select(m.operations).where(
                m.operations.c.kind == "PREPARE",
                m.operations.c.entity_id == "fixture",
                m.operations.c.params["job_id"].as_string().in_((job["id"], other_job["id"])),
            ).order_by(m.operations.c.params["job_id"].as_string(), m.operations.c.id)).mappings()]
        by_prepared_job = {}
        for row in persisted_prepares:
            by_prepared_job.setdefault(row["params"]["job_id"], []).append(row)
        self.assertEqual(set(by_prepared_job), {job["id"], other_job["id"]})
        self.assertEqual(len(by_prepared_job[job["id"]]), 2)
        self.assertEqual(
            {row["id"] for row in by_prepared_job[job["id"]]},
            {operation_id, fresh_data["operation_id"]},
        )
        self.assertEqual(
            {row["params"]["request_id"] for row in by_prepared_job[job["id"]]},
            {"imported-destination-147", "imported-destination-147-retry"},
        )
        self.assertTrue(all(row["state"] == "COMPLETED" for row in by_prepared_job[job["id"]]))
        self.assertEqual(len(by_prepared_job[other_job["id"]]), 1)
        self.assertEqual(
            by_prepared_job[other_job["id"]][0]["id"], other_data["operation_id"],
        )
        self.assertEqual(
            by_prepared_job[other_job["id"]][0]["params"]["request_id"],
            "imported-destination-147-other",
        )
        self.assertEqual(by_prepared_job[other_job["id"]][0]["state"], "COMPLETED")
