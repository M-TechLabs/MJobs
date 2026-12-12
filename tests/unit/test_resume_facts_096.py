"""SQLite-backed regression for approved fact provenance in tailored resumes."""
from pathlib import Path
import hashlib
import tempfile
import unittest

from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.errors import PreparationError
from services.documents.generate import prepare
from services.documents.history import application_documents
from tests.integration.test_spine import PROFILE


class ResumeFactTailoringReadbackTests(unittest.TestCase):
    def test_tailored_fact_readback_is_bound_to_original_approved_profile(self):
        with tempfile.TemporaryDirectory(prefix="resume-facts-096-") as directory:
            root = Path(directory)
            url = f"sqlite:///{(root / 'facts.sqlite').as_posix()}"
            store = Store(url)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            fact = dict(PROFILE["facts"][0], id="dated-work", kind="responsibility",
                        text="Supported Python services for 12 teams from 2020 to 2023.",
                        source="synthetic approved history", verified=True,
                        user_approved=True, confidence=95)
            profile = dict(PROFILE, facts=[fact])
            version = store.save_profile(profile)
            try:
                with fixture_server() as origin:
                    discover(store, origin, "fixture")
                    job = store.jobs("fixture")[0]
                    application_id = prepare(
                        store, job["id"], "fixture", root, profile_version=version,
                        tailor_resume=True, tailor_fact_ids=["dated-work"],
                        tailor_fact_rewrites=[{
                            "fact_id": "dated-work",
                            "text": "Maintained Python services for 12 teams from 2020 to 2023.",
                            "reviewed": True,
                        }],
                    )

                store.engine.dispose()
                store = Store(url)
                rows = application_documents(store, application_id, root)
                resume = next(row for row in rows if row["kind"] == "resume")
                self.assertEqual(resume["profile_version"], version)
                self.assertEqual(resume["fact_ids"], ["dated-work"])
                self.assertEqual(resume["facts_used"][0]["text"], fact["text"])
                self.assertEqual(resume["facts_used"][0]["source"], "synthetic approved history")
                rewrite = resume["generation_context"]["fact_rephrases"][0]
                self.assertEqual(rewrite["text"], "Maintained Python services for 12 teams from 2020 to 2023.")
                self.assertEqual(rewrite["source_text_sha256"], hashlib.sha256(
                    fact["text"].encode("utf-8")).hexdigest())

                changed = dict(profile, facts=[dict(fact, text="Supported Python services for 99 teams from 2020 to 2023.")])
                store.save_profile(changed)
                with self.assertRaises(PreparationError) as stale:
                    prepare(store, job["id"], "fixture", root, profile_version=version,
                            tailor_resume=True, tailor_fact_ids=["dated-work"])
                self.assertEqual(stale.exception.code, "DOCUMENT_PROFILE_CHANGED")

                with self.assertRaises(PreparationError) as fabricated:
                    prepare(store, job["id"], "fixture", root, tailor_resume=True,
                            tailor_fact_ids=["dated-work"], tailor_fact_rewrites=[{
                                "fact_id": "dated-work",
                                "text": "Maintained Python services for 77 teams from 2020 to 2023.",
                                "reviewed": True,
                            }])
                self.assertEqual(fabricated.exception.code, "RESUME_REPHRASE_FACTS_CHANGED")
            finally:
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
