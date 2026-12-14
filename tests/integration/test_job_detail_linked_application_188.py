"""Job detail resolves its application without the profile-wide list cap."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


class JobDetailLinkedApplicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-job-detail-application-188-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'trial.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other Profile",
                                 "email": "other@example.invalid"})
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        self.job_id = self.store.jobs("fixture")[0]["id"]
        self.application_id = prepare(self.store, self.job_id, "fixture", self.root)
        self.client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root,
                                            operation_mode="FIXTURE"))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_job_detail_returns_only_its_profile_application_after_list_cap(self):
        with self.store.engine.connect() as connection:
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == self.job_id)).mappings().one())
            application = dict(connection.execute(select(m.applications).where(
                m.applications.c.id == self.application_id)).mappings().one())
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"])).mappings().one())

        with self.store.engine.begin() as connection:
            for index in range(1, 205):
                job_id = f"overflow-job-{index:03d}"
                route_id = f"overflow-route-{index:03d}"
                connection.execute(m.jobs.insert().values(
                    **{**job, "id": job_id, "title": f"Overflow job {index}"},
                ))
                connection.execute(m.routes.insert().values(
                    **{**route, "id": route_id, "job_id": job_id,
                       "requisition": f"overflow-{index:03d}"},
                ))
                connection.execute(m.applications.insert().values(
                    **{**application, "id": f"overflow-application-{index:03d}",
                       "job_id": job_id, "route_id": route_id,
                       "created_at": f"2999-01-{(index % 28) + 1:02d}T00:00:00+00:00"},
                ))

        listing = self.client.get("/applications", params={"profile_id": "fixture"})
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(len(listing.json()["applications"]), 200)
        self.assertNotIn(self.application_id,
                         {row["id"] for row in listing.json()["applications"]})

        detail = self.client.get(f"/jobs/{self.job_id}", params={"profile_id": "fixture"})
        self.assertEqual(detail.status_code, 200, detail.text)
        linked = detail.json()["application"]
        self.assertEqual(linked["id"], self.application_id)
        self.assertEqual(linked["job_id"], self.job_id)
        self.assertEqual(linked["profile_id"], "fixture")
        self.assertEqual(linked["title"], detail.json()["title"])
        self.assertEqual(linked["company"], detail.json()["company"])
        self.assertNotIn("confirmation", linked)
        self.assertNotIn("history", linked)
        self.assertNotIn("documents", linked)

        other_profile = self.client.get(
            f"/jobs/{self.job_id}", params={"profile_id": "other"},
        )
        self.assertEqual(other_profile.status_code, 200, other_profile.text)
        self.assertIsNone(other_profile.json()["application"])

        missing_profile = self.client.get(
            f"/jobs/{self.job_id}", params={"profile_id": "missing"},
        )
        self.assertEqual(missing_profile.status_code, 404)


if __name__ == "__main__":
    unittest.main()
