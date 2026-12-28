"""Approved-fact and cover-letter provenance round trips over persistent SQLite."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.documents.history import application_documents
from services.documents.validation import expected_source_fact_fingerprints
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


class DocumentProvenanceRoundTripTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-document-provenance-round-trip-",
        )
        self.root = Path(self.directory.name)
        self.url = f"sqlite:///{(self.root / 'round-trip.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
        self.job = next(
            row for row in self.store.jobs("fixture")
            if row["requisition"] == "B"
        )
        self.application_id = prepare(
            self.store, self.job["id"], "fixture", self.root,
        )
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def _rows(self, store=None, client=None):
        store = self.store if store is None else store
        if client is not None:
            response = client.get(
                f"/profiles/fixture/applications/{self.application_id}/documents",
            )
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()["documents"]
        return application_documents(store, self.application_id, self.root)

    def _document(self, rows, kind):
        return next(row for row in rows if row["kind"] == kind)

    def _stored_document(self, kind):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.kind == kind,
            )).mappings().one())

    def _set_context(self, document_id, context):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == document_id,
            ).values(generation_context=context))

    def test_prepared_documents_retain_provenance_across_preview_history_and_reopen(self):
        profile = self.store.profile("fixture")
        rows = self._rows()
        resume = self._document(rows, "resume")
        letter = self._document(rows, "cover-letter")
        self.assertIsNone(resume["preview_error"])
        self.assertIsNone(letter["preview_error"])
        for row in (resume, letter):
            with self.subTest(kind=row["kind"]):
                context = row["generation_context"]
                self.assertEqual(context["provenance_schema"], 1)
                self.assertEqual(
                    context["source_fact_fingerprints"],
                    expected_source_fact_fingerprints(profile, row["fact_ids"]),
                )
        self.assertEqual(letter["generation_context"]["company_claims"], [])

        detail = self.client.get(
            f"/jobs/{self.job['id']}", params={"profile_id": "fixture"},
        )
        self.assertEqual(detail.status_code, 200, detail.text)
        fingerprint = detail.json()["cover_letter_preview_fingerprint"]
        preview_response = self.client.post(
            f"/profiles/fixture/jobs/{self.job['id']}/cover-letter-preview",
            json={
                "expected_profile_version": profile["version"],
                "expected_job_fingerprint": fingerprint,
                "style": "professional",
                "length": "normal",
            },
        )
        self.assertEqual(preview_response.status_code, 200, preview_response.text)
        preview = preview_response.json()
        self.assertEqual(
            preview["preview_text"].split("\n\n"),
            letter["preview_text"].splitlines(),
        )
        self.assertEqual(
            preview["source_fact_fingerprints"],
            letter["generation_context"]["source_fact_fingerprints"],
        )
        self.assertEqual(
            preview["company_claims"],
            letter["generation_context"]["company_claims"],
        )

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.url)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))
        reopened_rows = self._rows(client=self.client)
        reopened_resume = self._document(reopened_rows, "resume")
        reopened_letter = self._document(reopened_rows, "cover-letter")
        self.assertEqual(reopened_resume["preview_text"], resume["preview_text"])
        self.assertEqual(reopened_letter["preview_text"], letter["preview_text"])
        self.assertEqual(reopened_letter["company_claims"], [])
        for original, reopened in (
            (resume, reopened_resume), (letter, reopened_letter),
        ):
            with self.subTest(reopened=original["kind"]):
                self.assertIsNone(reopened["preview_error"])
                self.assertEqual(
                    reopened["generation_context"]["source_fact_fingerprints"],
                    original["generation_context"]["source_fact_fingerprints"],
                )
                downloaded = self.client.get(
                    f"/profiles/fixture/documents/{original['id']}/txt",
                )
                self.assertEqual(downloaded.status_code, 200, downloaded.text)

    def test_profile_fact_provenance_drift_refuses_history_and_download_until_restored(self):
        profile = self.store.profile("fixture")
        version = profile["version"]
        rows = self._rows()
        self.assertIsNone(self._document(rows, "resume")["preview_error"])
        self.assertIsNone(self._document(rows, "cover-letter")["preview_error"])
        with self.store.engine.connect() as connection:
            original_sources = {
                row["fact_id"]: row["source"]
                for row in connection.execute(select(
                    m.facts.c.fact_id, m.facts.c.source,
                ).where(
                    m.facts.c.profile_id == "fixture",
                    m.facts.c.version == version,
                )).mappings()
            }
        self.assertTrue(original_sources)
        try:
            with self.store.engine.begin() as connection:
                connection.execute(update(m.facts).where(
                    m.facts.c.profile_id == "fixture",
                    m.facts.c.version == version,
                ).values(source="TAMPERED SYNTHETIC PROVENANCE"))
            drifted = self._rows()
            for row in drifted:
                if row["kind"] not in {"resume", "cover-letter"}:
                    continue
                with self.subTest(kind=row["kind"]):
                    self.assertIsNone(row["preview_text"])
                    self.assertIsNotNone(row["preview_error"])
                    download = self.client.get(
                        f"/profiles/fixture/documents/{row['id']}/txt",
                    )
                    self.assertEqual(download.status_code, 409, download.text)
        finally:
            with self.store.engine.begin() as connection:
                for fact_id, source in original_sources.items():
                    connection.execute(update(m.facts).where(
                        m.facts.c.profile_id == "fixture",
                        m.facts.c.version == version,
                        m.facts.c.fact_id == fact_id,
                    ).values(source=source))
        restored = self._rows()
        for row in restored:
            if row["kind"] in {"resume", "cover-letter"}:
                with self.subTest(restored=row["kind"]):
                    self.assertIsNone(row["preview_error"])
                    self.assertIsNotNone(row["preview_text"])
                    download = self.client.get(
                        f"/profiles/fixture/documents/{row['id']}/txt",
                    )
                    self.assertEqual(download.status_code, 200, download.text)

    def test_missing_or_malformed_saved_provenance_is_refused_without_crash(self):
        rows = self._rows()
        stored = {
            kind: self._stored_document(kind)
            for kind in ("resume", "cover-letter")
        }
        letters = deepcopy(stored["cover-letter"]["generation_context"])
        resumes = deepcopy(stored["resume"]["generation_context"])
        cases = {
            "resume": [
                ("context-string", "malformed"),
                ("context-list", []),
                ("provenance-schema-wrong", {**resumes, "provenance_schema": 2}),
                ("provenance-schema-missing", {
                    key: value for key, value in resumes.items()
                    if key != "provenance_schema"
                }),
                ("fingerprints-missing", {
                    key: value for key, value in resumes.items()
                    if key != "source_fact_fingerprints"
                }),
                ("fingerprints-string", {
                    **resumes, "source_fact_fingerprints": "malformed",
                }),
                ("fingerprints-empty", {
                    **resumes, "source_fact_fingerprints": {},
                }),
                ("story-refs-malformed", {**resumes, "story_refs": "malformed"}),
            ],
            "cover-letter": [
                ("context-string", "malformed"),
                ("context-list", []),
                ("job-snapshot-string", {**letters, "job_snapshot": "malformed"}),
                ("job-snapshot-null", {**letters, "job_snapshot": None}),
                ("job-snapshot-list", {**letters, "job_snapshot": []}),
                ("story-refs-malformed", {**letters, "story_refs": "malformed"}),
                ("provenance-schema-wrong", {**letters, "provenance_schema": 2}),
                ("provenance-schema-missing", {
                    key: value for key, value in letters.items()
                    if key != "provenance_schema"
                }),
                ("fingerprints-missing", {
                    key: value for key, value in letters.items()
                    if key != "source_fact_fingerprints"
                }),
                ("fingerprints-malformed", {
                    **letters, "source_fact_fingerprints": [],
                }),
                ("company-claims-missing", {
                    key: value for key, value in letters.items()
                    if key != "company_claims"
                }),
                ("company-claims-malformed", {
                    **letters, "company_claims": "malformed",
                }),
            ],
        }
        try:
            for kind, kind_cases in cases.items():
                document_id = stored[kind]["id"]
                for label, context in kind_cases:
                    with self.subTest(kind=kind, case=label):
                        self._set_context(document_id, context)
                        history = self._rows(client=self.client)
                        row = next(item for item in history if item["id"] == document_id)
                        self.assertIsNone(row["preview_text"])
                        self.assertIsNotNone(row["preview_error"])
                        download = self.client.get(
                            f"/profiles/fixture/documents/{document_id}/txt",
                        )
                        self.assertEqual(download.status_code, 409, download.text)
                        self.assertNotIn("Traceback", download.text)
        finally:
            for kind, row in stored.items():
                self._set_context(row["id"], row["generation_context"])
        restored = self._rows()
        for kind in ("resume", "cover-letter"):
            with self.subTest(restored=kind):
                row = self._document(restored, kind)
                self.assertIsNone(row["preview_error"])
                self.assertIsNotNone(row["preview_text"])


if __name__ == "__main__":
    unittest.main()
