"""The cover-letter omission reason is served from saved application state."""
import copy
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import unverify_job_company, verify_job_company


class CoverLetterOmissionReasonApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-omission-reason-")
        self.root = Path(self.temporary.name)
        self.url = f"sqlite:///{(self.root / 'omission.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        self.job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        self.documents = self.root / "documents"

    def tearDown(self):
        self.store.engine.dispose()
        self.temporary.cleanup()

    def _documents(self, store):
        client = TestClient(create_app(store, "http://127.0.0.1:1", self.documents, operation_mode="FIXTURE"))
        response = client.get(f"/profiles/fixture/applications/{self.app_id}/documents")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_verified_company_has_no_omission_and_unverified_reason_survives_reload(self):
        verify_job_company(self.store, self.job)
        self.app_id = prepare(self.store, self.job["id"], "fixture", self.documents)
        verified = self._documents(self.store)
        self.assertEqual(verified["omitted_documents"], [])
        self.assertIn("cover-letter", {row["kind"] for row in verified["documents"]})

        unverify_job_company(self.store, self.job)
        self.app_id = prepare(self.store, self.job["id"], "fixture", self.documents)
        omitted = self._documents(self.store)
        self.assertEqual([item["kind"] for item in omitted["omitted_documents"]], ["cover-letter"])
        self.assertEqual(omitted["omitted_documents"][0]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")
        self.assertIn("verified company domain", omitted["omitted_documents"][0]["reason"])
        latest = max(row["version"] for row in omitted["documents"])
        self.assertNotIn("cover-letter", {row["kind"] for row in omitted["documents"] if row["version"] == latest})

        # Reopen the saved database with a new store and app: the reason is still served.
        self.store.engine.dispose()
        self.store = Store(self.url)
        reloaded = self._documents(self.store)
        self.assertEqual(reloaded["omitted_documents"], omitted["omitted_documents"])


if __name__ == "__main__":
    unittest.main()
