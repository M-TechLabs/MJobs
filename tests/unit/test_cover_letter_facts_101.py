"""SQLite-backed cover-letter fact and job binding proof for MJ-REQ-100."""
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
                    # The local fixture's company page and ATS are explicitly
                    # fictional first-party evidence; pin that identity in the
                    # synthetic job snapshot consumed by deterministic prepare.
                    with store.engine.begin() as connection:
                        attributes = dict(job.get("attributes") or {})
                        attributes["company_identity"] = "VERIFIED_SOURCE"
                        connection.execute(update(m.jobs).where(m.jobs.c.id == job["id"])
                                           .values(attributes=attributes))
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
                                 "VERIFIED_SOURCE")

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


if __name__ == "__main__":
    unittest.main()
