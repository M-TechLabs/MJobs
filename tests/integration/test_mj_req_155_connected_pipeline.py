"""Connect persisted sampled inventory, reviewed preparation, and analytics.

Remotive declares ``complete_inventory=False``. This verifies handling of the
bounded returned fixture batch, not the full source inventory or priority pipeline.
"""
from copy import deepcopy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.remotive import Remotive
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company
from workers.tasks import execute_operation


SYNTHETIC_POSTING = {
    "id": 155001,
    "url": "https://remotive.com/remote-jobs/software-dev/synthetic-python-engineer-155001",
    "title": "Synthetic Python Engineer",
    "company_name": "Synthetic Fixture Systems",
    "company_logo": "",
    "category": "Software Development",
    "tags": ["python", "sql", "api"],
    "job_type": "full_time",
    "publication_date": "2026-10-01T12:00:00",
    "candidate_required_location": "USA Only",
    "salary": "$100,000 - $120,000",
    "description": "<p>Build synthetic services using Python and SQL.</p>",
}
SYNTHETIC_PAYLOAD = {
    "jobs": [
        SYNTHETIC_POSTING,
        dict(SYNTHETIC_POSTING),
        {
            **SYNTHETIC_POSTING,
            "id": 155002,
            "url": "https://remotive.com/remote-jobs/software-dev/synthetic-typescript-engineer-155002",
            "title": "Synthetic TypeScript Engineer",
            "company_name": "Synthetic UI Fixtures",
            "tags": ["typescript", "react"],
            "description": "<p>Build synthetic interfaces using TypeScript and React.</p>",
        },
    ],
}


class ConnectedPipelineTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-mj155-pipeline-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.database = self.root / "pipeline.sqlite"
        self.database_url = f"sqlite:///{self.database.as_posix()}"
        self.output = self.root / "documents"
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))

    def test_sampled_source_batch_queues_reviewed_documents_and_flows_to_analytics(self):
        source_id = configure_source(self.store, "default", provider="remotive")
        requests = []
        batches = []

        def fixture_transport(request):
            requests.append(str(request.url))
            return httpx.Response(200, json=SYNTHETIC_PAYLOAD)

        search = Remotive.search

        def observe_search(adapter, *args, **kwargs):
            batch = search(adapter, *args, **kwargs)
            batches.append(batch)
            return batch

        with patch.object(Remotive, "search", observe_search):
            collection = collect_source(
                self.store, source_id, "fixture",
                transport=httpx.MockTransport(fixture_transport),
            )

        self.assertEqual(len(batches), 1)
        self.assertFalse(batches[0].complete_inventory)
        self.assertEqual(len(batches[0].items), 3)
        self.assertEqual(collection["jobs_seen"], 3)
        self.assertEqual(collection["rejected"], 0)
        self.assertEqual(collection["posting_activity"], {
            "new": 2, "unchanged": 1, "updated": 0,
        })
        jobs = self.store.jobs("fixture")
        self.assertEqual(len(jobs), 2)
        self.assertEqual(len(requests), 1)
        selected = next(row for row in jobs if row["title"] == "Synthetic Python Engineer")
        self.assertEqual(selected["match_score"], 100)
        self.assertEqual(selected["posting_count"], 1)
        with self.store.engine.connect() as connection:
            candidate = connection.execute(
                select(m.posting_value_candidates.c.normalized)
                .select_from(m.posting_value_candidates.join(
                    m.postings,
                    m.postings.c.id == m.posting_value_candidates.c.posting_id,
                ))
                .where(m.postings.c.job_id == selected["id"])
            ).mappings().one()
        self.assertEqual(candidate["normalized"]["attributes"]["source_id"], source_id)
        verify_job_company(self.store, selected)

        application = create_app(
            self.store, "http://127.0.0.1:1", self.output,
            operation_mode="FIXTURE",
        )
        with TestClient(application) as client:
            queued = client.post("/applications", json={
                "profile_id": "fixture",
                "job_id": selected["id"],
                "request_id": "mj-req-155-connected-prepare",
            })
            self.assertEqual(queued.status_code, 202, queued.text)
            self.assertEqual(queued.json()["state"], "QUEUED")
            operation_id = queued.json()["operation_id"]
            self.assertEqual(
                client.get(f"/operations/{operation_id}").json()["state"],
                "QUEUED",
            )

            with patch.dict(os.environ, {
                "MJOBS_DATABASE_URL": self.database_url,
                "MJOBS_OUTPUT_DIR": str(self.output),
                "MJOBS_OPERATION_MODE": "FIXTURE",
            }):
                result = execute_operation(operation_id)
            self.assertEqual(result["status"], "COMPLETED", result)

            prepared = client.get(
                f"/profiles/fixture/applications/{queued.json()['application_id']}"
            )
            self.assertEqual(prepared.status_code, 200, prepared.text)
            self.assertEqual(prepared.json()["state"], "PREPARED")
            self.assertEqual(prepared.json()["fact_ids"], ["python", "sql"])
            documents = client.get(
                f"/profiles/fixture/applications/{queued.json()['application_id']}/documents"
            )
            self.assertEqual(documents.status_code, 200, documents.text)
            self.assertEqual(
                {row["kind"] for row in documents.json()["documents"]},
                {"resume", "cover-letter"},
            )
            self.assertFalse(client.get("/settings").json()["external_submission_enabled"])

            analytics = client.get(
                "/analytics/source-attribution", params={"profile_id": "fixture"}
            )
            self.assertEqual(analytics.status_code, 200, analytics.text)
            row = next(
                item for item in analytics.json()["jobs"]
                if item["job_id"] == selected["id"]
            )
            self.assertEqual(row["first_discovered"]["source"], "default")
            self.assertEqual(row["application_source"], {
                "source": "default",
                "application_state": "PREPARED",
            })
            self.assertEqual(analytics.json()["coverage"]["application_source"], 1)


if __name__ == "__main__":
    unittest.main()
