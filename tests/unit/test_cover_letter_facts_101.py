"""SQLite-backed cover-letter fact and job binding proof for MJ-REQ-100."""
from tests.integration.verified_company_fixture import verify_job_company
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import update
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.errors import PreparationError
from services.documents.generate import prepare
from services.documents.history import application_documents
from tests.integration.test_spine import PROFILE
from fixtures.mock_server import fixture_server


class CoverLetterFacts101Tests(unittest.TestCase):
    def test_saved_letter_reads_back_job_facts_and_rejects_unsupported_company_claim(self):
        with tempfile.TemporaryDirectory(prefix="cover-letter-facts-101-") as directory:
            root = Path(directory)
            url = f"sqlite:///{(root / 'facts.sqlite').as_posix()}"
            store = Store(url)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            fact = dict(PROFILE["facts"][0], id="approved-python", kind="skill",
                        text="Built Python reporting services for internal teams.",
                        source="synthetic approved work history", verified=True,
                        user_approved=True, confidence=98)
            profile = dict(PROFILE, facts=[fact])
            version = store.save_profile(profile)
            try:
                with fixture_server() as origin:
                    discover(store, origin, "fixture")
                    job = next(row for row in store.jobs("fixture")
                               if row["requisition"] == "B")
                    # Synthetic verified company feed: letters require proof of
                    # company identity, not a pinned attribute.
                    verify_job_company(store, job)
                    application_id = prepare(store, job["id"], "fixture", root,
                                             profile_version=version)

                store.engine.dispose()
                store = Store(url)
                rows = application_documents(store, application_id, root)
                letter = next(row for row in rows if row["kind"] == "cover-letter")
                self.assertIsNone(letter["preview_error"])
                text = letter["preview_text"]
                self.assertIn("Data Engineer", text)
                self.assertIn("Example Systems Inc.", text)
                self.assertIn("Build and support Python and SQL systems.", text)
                self.assertIn(fact["text"], text)
                self.assertEqual(letter["facts_used"][0]["source"],
                                 "synthetic approved work history")
                self.assertEqual(letter["generation_context"]["company_identity"],
                                 "VERIFIED")

                letter_path = root / application_id / letter["files"]["txt"]
                saved_text = letter_path.read_text(encoding="utf-8")
                letter_path.write_text(saved_text +
                                       "Example Systems Inc. is the industry leader.\n",
                                       encoding="utf-8")
                rejected = application_documents(store, application_id, root)
                rejected_letter = next(row for row in rejected
                                       if row["kind"] == "cover-letter")
                self.assertIsNone(rejected_letter["preview_text"])
                self.assertIsNotNone(rejected_letter["preview_error"])
            finally:
                store.engine.dispose()

    def test_confirmed_manual_entry_preserves_user_entered_origin(self):
        from services.documents.cover_letter import (
            build_cover_letter,
            with_verified_company_identity,
        )

        job = {
            "id": "manual-job",
            "title": "Platform Engineer",
            "company": "Example Corp",
            "skills": ["Python"],
            "description": "Responsibilities:\n- Build Python services.\n",
            "attributes": {"company_identity": "USER_ENTERED_UNVERIFIED"},
        }
        verified_job = with_verified_company_identity(job)
        self.assertEqual(verified_job["attributes"]["company_identity"], "VERIFIED")
        self.assertEqual(verified_job["attributes"]["company_identity_origin"], "USER_ENTERED")
        profile = {
            "id": "fixture",
            "name": "Test Applicant",
            "facts": [{
                "id": "fact-python",
                "kind": "skill",
                "text": "Built Python services in production.",
                "source": "Manual entry",
                "verified": True,
                "user_approved": True,
                "confidence": 95,
            }],
        }
        _, context = build_cover_letter(profile, verified_job, profile["facts"])
        self.assertEqual(context["company_identity"], "VERIFIED")
        self.assertEqual(context["company_identity_origin"], "USER_ENTERED")
        self.assertNotIn("company_identity_origin", context["job_snapshot"]["attributes"])


if __name__ == "__main__":
    unittest.main()
