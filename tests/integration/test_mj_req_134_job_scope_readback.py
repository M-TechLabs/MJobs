"""Disjoint job-scope readback regression checks for MJ-REQ-134 (#135)."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.supporting_documents import (
    SupportingDocumentError,
    list_selection,
    read_selected_files,
    select_documents,
)
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


class SupportingDocumentJobScopeReadbackTests(unittest.TestCase):
    """Fail closed when stored supporting-document selections drift from job scope."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-mj134-job-scope-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'job-scope.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
        jobs = {job["requisition"]: job for job in self.store.jobs("fixture")}
        self.job_a, self.job_b = jobs["A"], jobs["B"]
        self.app_a = prepare(self.store, self.job_a["id"], "fixture", self.root)
        self.app_b = prepare(self.store, self.job_b["id"], "fixture", self.root)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))
        self.revision_a = self._upload("support-a.txt", b"Synthetic job A doc.")
        self.revision_b = self._upload("support-b.txt", b"Synthetic job B doc.")

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def _upload(self, filename: str, content: bytes) -> str:
        response = self.client.post(
            "/profiles/fixture/document-library",
            content=content,
            headers={
                "Content-Type": "text/plain",
                "X-Filename": filename,
                "X-Document-Kind": "SUPPORTING_DOCUMENT",
                "X-Document-Label": f"Synthetic {filename}",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["revision_id"]

    def _tamper_event_job_id(self, application_id: str, action: str, job_id: str):
        with self.store.engine.begin() as connection:
            event = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == action,
            )).mappings().one()
            connection.execute(update(m.audit).where(
                m.audit.c.id == event["id"],
            ).values(payload={**event["payload"], "job_id": job_id}))

    def test_get_readback_and_file_read_fail_closed_on_tampered_job_id(self):
        url_a = f"/profiles/fixture/applications/{self.app_a}/supporting-documents"
        url_b = f"/profiles/fixture/applications/{self.app_b}/supporting-documents"
        self.assertEqual(self.client.put(url_a, json={
            "revision_ids": [self.revision_a], "request_id": "job-a-selection",
        }).status_code, 200)
        self.assertEqual(self.client.put(url_b, json={
            "revision_ids": [self.revision_b], "request_id": "job-b-selection",
        }).status_code, 200)

        self._tamper_event_job_id(
            self.app_a,
            "APPLICATION_SUPPORTING_DOCUMENTS_SELECTED",
            self.job_b["id"],
        )

        with self.assertRaisesRegex(
            SupportingDocumentError, "SUPPORTING_DOCUMENT_SCOPE_MISMATCH",
        ):
            list_selection(self.store, "fixture", self.app_a)
        with self.assertRaisesRegex(
            SupportingDocumentError, "SUPPORTING_DOCUMENT_SCOPE_MISMATCH",
        ):
            read_selected_files(self.store, self.root, "fixture", self.app_a)

        failed = self.client.get(url_a)
        self.assertEqual(failed.status_code, 503, failed.text)
        self.assertEqual(failed.json(), {"detail": {"code": "SUPPORTING_DOCUMENTS_UNAVAILABLE"}})
        self.assertNotIn(self.revision_a, failed.text)
        self.assertNotIn(self.job_b["id"], failed.text)

        # Sibling job readback stays healthy and isolated.
        sibling = self.client.get(url_b)
        self.assertEqual(sibling.status_code, 200, sibling.text)
        self.assertEqual(sibling.json()["job_id"], self.job_b["id"])
        self.assertEqual(sibling.json()["selected_revision_ids"], [self.revision_b])

    def test_controlled_fixture_readback_fails_closed_on_tampered_job_id(self):
        # Assign fixture-compatible provider URL so controlled-fixture selection is allowed.
        with self.store.engine.begin() as connection:
            route_id = self.store.application(self.app_a)["route_id"]
            connection.execute(update(m.routes).where(
                m.routes.c.id == route_id,
            ).values(
                provider="greenhouse",
                url="https://boards.greenhouse.io/synthetic-fixture/jobs/12345",
            ))

        saved = select_documents(
            self.store, "fixture", self.app_a, [self.revision_a],
            "fixture-scope-selection", _controlled_fixture=True,
        )
        self.assertEqual(saved["job_id"], self.job_a["id"])
        self.assertEqual(saved["selected_revision_ids"], [self.revision_a])

        self._tamper_event_job_id(
            self.app_a,
            "APPLICATION_FIXTURE_SUPPORTING_DOCUMENTS_SELECTED",
            "another-synthetic-job",
        )
        with self.assertRaisesRegex(
            SupportingDocumentError, "SUPPORTING_DOCUMENT_SCOPE_MISMATCH",
        ):
            list_selection(self.store, "fixture", self.app_a, _controlled_fixture=True)
        with self.assertRaisesRegex(
            SupportingDocumentError, "SUPPORTING_DOCUMENT_SCOPE_MISMATCH",
        ):
            read_selected_files(
                self.store, self.root, "fixture", self.app_a, _controlled_fixture=True,
            )


if __name__ == "__main__":
    unittest.main()
