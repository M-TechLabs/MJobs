"""Application preview inputs come from durable profile-scoped readbacks."""
import copy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import ApplicationAnswerItem, create_app
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.answers import export_answers
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


class ApplicationPreviewIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'preview.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def test_review_inputs_are_durable_and_read_only_when_missing_preflight_is_unknown(self):
        with fixture_server() as fixture:
            discover(self.store, fixture, "fixture")
            verify_discovered_jobs(self.store)
            job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
            application_id = prepare(self.store, job["id"], "fixture", self.root)
        export_answers(self.store, application_id, self.root, [ApplicationAnswerItem(**{
            "question": "Describe a fictional project.",
            "text": "I built a small synthetic Python project.",
            "reviewed": True,
        })])
        state_before = self.store.application(application_id)
        documents_before = self.store.count("documents")
        attempts_before = self.store.count("application_attempts")
        app = create_app(self.store, "http://127.0.0.1:1", self.root,
                         operation_mode="FIXTURE")

        with TestClient(app) as client:
            application = client.get(f"/profiles/fixture/applications/{application_id}")
            listing = client.get("/applications", params={"profile_id": "fixture"})
            documents = client.get(f"/profiles/fixture/applications/{application_id}/documents")
            answers = client.get(f"/profiles/fixture/applications/{application_id}/answers")
            tracking = client.get(f"/profiles/fixture/applications/{application_id}/tracking")
            stored = documents.json()["documents"]
            answer_export = next(row for row in stored if row["kind"] == "application-answer-export")
            answer_text = client.get(f"/profiles/fixture/documents/{answer_export['id']}/txt")
            # Preview evidence stays inside the owning profile: another profile
            # cannot read the application or its documents, so the review cannot
            # assemble cross-profile confidence evidence.
            other_application = client.get(
                f"/profiles/other-profile/applications/{application_id}")
            other_documents = client.get(
                f"/profiles/other-profile/applications/{application_id}/documents")

        self.assertEqual(application.status_code, 200)
        readback = application.json()
        self.assertEqual(readback["id"], application_id)
        self.assertIsNone(readback["question_preflight"])
        # The review screen fills Job and Company from the profile-scoped application
        # list, because the durable application row keeps only ids and state.
        listed = next(row for row in listing.json()["applications"] if row["id"] == application_id)
        self.assertEqual(listed["title"], "Data Engineer")
        self.assertEqual(listed["title"], job["title"])
        self.assertEqual(listed["company"], "Example Systems Inc.")
        self.assertEqual(listed["document_version"], 1)
        # Route is the exact saved choice for this application, not a re-derived guess.
        self.assertEqual(len(readback["route_choices"]), 1)
        choice = readback["route_choices"][0]
        self.assertEqual(choice["route_id"], readback["route_id"])
        self.assertEqual(choice["requested_mode"], "DEFAULT")
        self.assertEqual(choice["state"], "PLANNED")
        knowledge = readback["adapter_knowledge"]
        self.assertEqual(knowledge["provider"], "mock-ats")
        self.assertEqual(knowledge["tenant_identifier"], "example")
        self.assertEqual(knowledge["adapter_status"], "FIXTURE_ONLY")
        self.assertFalse(knowledge["external_submission_enabled"])
        self.assertEqual(answers.status_code, 200)
        self.assertEqual(answers.json()["answers"], PROFILE["answers"])
        self.assertEqual(tracking.status_code, 200)
        self.assertEqual({row["kind"] for row in stored}, {
            "resume", "cover-letter", "application-answer-export"})
        by_kind = {row["kind"]: row for row in stored}
        # Resume and cover letter are the documents for the application's current
        # document revision, with validated previews rather than raw stored bytes.
        resume = by_kind["resume"]
        letter = by_kind["cover-letter"]
        self.assertEqual(resume["version"], readback["document_version"])
        self.assertEqual(letter["version"], readback["document_version"])
        self.assertEqual(resume["fact_ids"], ["python", "sql"])
        self.assertEqual(set(resume["files"]), {"docx", "pdf", "txt"})
        self.assertIsNone(resume["preview_error"])
        self.assertEqual(resume["missing_fact_ids"], [])
        self.assertTrue(resume["preview_text"])
        self.assertIsNone(letter["preview_error"])
        self.assertIn("Application for Data Engineer at Example Systems Inc.",
                      letter["preview_text"])
        self.assertIn("Build and support Python and SQL systems.", letter["preview_text"])
        self.assertEqual(answer_export["version"], 1)
        self.assertIn("Describe a fictional project.", answer_text.text)
        self.assertIn("I built a small synthetic Python project.", answer_text.text)
        self.assertEqual(other_application.status_code, 404)
        self.assertEqual(other_application.json()["detail"], "Entity not found")
        self.assertEqual(other_documents.status_code, 404)
        # No calibrated application-automation confidence is persisted anywhere, so
        # the review reports reviewed-input evidence only and never invents a score.
        self.assertNotIn("automation_confidence", readback)
        self.assertEqual(self.store.application(application_id), state_before)
        self.assertEqual(self.store.count("documents"), documents_before)
        self.assertEqual(self.store.count("application_attempts"), attempts_before)


if __name__ == "__main__":
    unittest.main()
