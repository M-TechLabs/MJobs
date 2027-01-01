"""Offline cover-letter history validation for edited AI-selected letters."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.ai.providers import ProviderCapabilities
from services.ai.tasks import AITaskRouter
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.documents.history import application_documents
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


class _StandInProvider:
    name = "ollama"
    capabilities = ProviderCapabilities(
        text_generation=True, structured_output=True,
    )

    def __init__(self, calls):
        self.calls = calls

    def generate(self, **request):
        self.calls.append(dict(request))
        if request.get("task") != "cover_letters":
            raise AssertionError("Unexpected synthetic task")
        return json.dumps({"fact_ids": ["sql"]})


class CoverLetterHistoryEditSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-cover-letter-history-edit-",
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.output = self.root / "documents"
        self.store = Store(
            f"sqlite:///{(self.root / 'history-edit.db').as_posix()}",
        )
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(deepcopy(PROFILE))
        with fixture_server() as fixture:
            discover(self.store, fixture, "fixture")
        self.job = next(
            row for row in self.store.jobs("fixture")
            if row["requisition"] == "B"
        )
        verify_job_company(self.store, self.job)
        self.application_id = prepare(
            self.store, self.job["id"], "fixture", self.output,
        )
        self.base_application = self.store.application(self.application_id)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.output,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        ))
        self.addCleanup(self.client.close)

    def _preview_body(self, *, style="professional", length="normal"):
        detail = self.client.get(
            f"/jobs/{self.job['id']}", params={"profile_id": "fixture"},
        )
        self.assertEqual(detail.status_code, 200, detail.text)
        return {
            "expected_profile_version":
                self.store.profile("fixture")["version"],
            "expected_job_fingerprint":
                detail.json()["cover_letter_preview_fingerprint"],
            "style": style,
            "length": length,
        }

    def _review(self, *, edited_text, body, request_id):
        return self.client.post(
            f"/profiles/fixture/applications/{self.application_id}/"
            "cover-letter-reviews",
            json={
                **body,
                "expected_base_document_version":
                    self.base_application["document_version"],
                "preview_sha256": hashlib.sha256(
                    edited_text.encode("utf-8"),
                ).hexdigest(),
                "reviewed_text": edited_text,
                "request_id": request_id,
            },
        )

    def _letter(self, rows, version):
        return next(
            row for row in rows
            if row["kind"] == "cover-letter" and row["version"] == version
        )

    def test_valid_edit_with_saved_ai_selection_validates_history_and_older_revision(self):
        calls = []
        selection = {
            "provider": "ollama",
            "model": "synthetic-edit-model:v109",
        }
        self.store.save_ai_task_settings(
            "fixture", {"cover_letters": selection},
        )
        provider = _StandInProvider(calls)

        class StandInRouter(AITaskRouter):
            def __init__(self, configuration):
                super().__init__(
                    configuration,
                    provider_factory=lambda _name: provider,
                )

        body = self._preview_body()
        with patch(
            "apps.api.cover_letter_preview.AITaskRouter", StandInRouter,
        ):
            preview_response = self.client.post(
                f"/profiles/fixture/jobs/{self.job['id']}/"
                "cover-letter-preview",
                json=body,
            )
            self.assertEqual(
                preview_response.status_code, 200, preview_response.text,
            )
            preview = preview_response.json()
            self.assertEqual(
                preview["ai_task"]["selected_fact_ids"], ["sql"],
            )
            edited_text = preview["preview_text"] + "\n\nSQL"
            approval = self._review(
                edited_text=edited_text, body=body,
                request_id="history-edit-normal",
            )
        self.assertEqual(approval.status_code, 201, approval.text)
        self.assertEqual(
            [call["task"] for call in calls],
            ["cover_letters", "cover_letters"],
        )
        self.assertEqual(
            {call["model"] for call in calls}, {selection["model"]},
        )
        self.assertEqual(
            self.store.ai_task_settings("fixture")["cover_letters"],
            selection,
        )
        documents = application_documents(
            self.store, self.application_id, self.output,
        )
        base = self._letter(documents, 1)
        edited = self._letter(documents, 2)
        self.assertIsNone(base["preview_error"])
        self.assertIn("Python; SQL", base["preview_text"])
        self.assertIsNone(edited["preview_error"])
        self.assertEqual(edited["preview_text"], edited_text)
        self.assertEqual(edited["fact_ids"], ["sql"])
        self.assertEqual(
            edited["generation_context"]["ai_selected_fact_ids"], ["sql"],
        )
        self.assertTrue(edited["generation_context"]["user_edited"])
        self.assertEqual(
            edited["generation_context"]["generated_preview_sha256"],
            hashlib.sha256(
                preview["preview_text"].encode("utf-8"),
            ).hexdigest(),
        )
        self.assertEqual(
            edited["generation_context"]["edited_text_sha256"],
            hashlib.sha256(edited_text.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(
            edited["generation_context"]["reviewed_preview_sha256"],
            hashlib.sha256(edited_text.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(
            self.store.application(self.application_id),
            self.base_application,
        )

    def test_selection_inconsistent_edit_is_rejected_when_renderer_drops_selected_fact(self):
        body = self._preview_body(length="very short")
        preview_response = self.client.post(
            f"/profiles/fixture/jobs/{self.job['id']}/"
            "cover-letter-preview",
            json=body,
        )
        self.assertEqual(
            preview_response.status_code, 200, preview_response.text,
        )
        preview = preview_response.json()
        self.assertEqual(preview["fact_ids"], ["python"])
        self.assertIn(
            "Approved career facts relevant to these details: Python.",
            preview["preview_text"],
        )
        edited_text = preview["preview_text"] + "\n\nPython"
        approval = self._review(
            edited_text=edited_text, body=body,
            request_id="history-edit-truncated-selection",
        )
        self.assertEqual(approval.status_code, 201, approval.text)
        with self.store.engine.connect() as connection:
            saved = dict(connection.execute(select(m.documents).where(
                m.documents.c.id == approval.json()["document_id"],
            )).mappings().one())
        context = deepcopy(saved["generation_context"])
        self.assertTrue(context["user_edited"])
        context["fact_ids"] = ["python", "sql"]
        context["ai_selected_fact_ids"] = ["python", "sql"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == saved["id"],
            ).values(
                fact_ids=["python", "sql"],
                generation_context=context,
            ))
        documents = application_documents(
            self.store, self.application_id, self.output,
        )
        base = self._letter(documents, 1)
        inconsistent = self._letter(documents, 2)
        self.assertIsNone(base["preview_error"])
        self.assertIsNone(inconsistent["preview_text"])
        self.assertIsNotNone(inconsistent["preview_error"])
        self.assertEqual(inconsistent["fact_ids"], ["python", "sql"])

    def test_tampered_retained_provenance_fails_history_readback(self):
        body = self._preview_body(length="very short")
        preview_response = self.client.post(
            f"/profiles/fixture/jobs/{self.job['id']}/cover-letter-preview",
            json=body,
        )
        self.assertEqual(
            preview_response.status_code, 200, preview_response.text,
        )
        edited_text = preview_response.json()["preview_text"] + "\n\nPython"
        approval = self._review(
            edited_text=edited_text, body=body,
            request_id="history-edit-retained-provenance",
        )
        self.assertEqual(approval.status_code, 201, approval.text)
        with self.store.engine.connect() as connection:
            saved = dict(connection.execute(select(m.documents).where(
                m.documents.c.id == approval.json()["document_id"],
            )).mappings().one())
        original_context = deepcopy(saved["generation_context"])
        for field in ("source_fact_fingerprints", "company_claims"):
            with self.subTest(field=field):
                context = deepcopy(original_context)
                if field == "source_fact_fingerprints":
                    context[field] = {
                        key: "0" * 64 for key in context[field]
                    }
                else:
                    context[field] = [{
                        "field": "summary",
                        "text": "forged employer claim",
                        "sources": [{
                            "sentence": "forged employer claim",
                            "preceding": [],
                            "origin": "PAGE",
                            "cut_off": False,
                        }],
                    }]
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == saved["id"],
                    ).values(generation_context=context))
                documents = application_documents(
                    self.store, self.application_id, self.output,
                )
                edited = self._letter(documents, 2)
                self.assertIsNone(edited["preview_text"])
                self.assertIsNotNone(edited["preview_error"])

    def test_removed_retained_fact_fingerprints_fails_history_readback(self):
        body = self._preview_body(length="very short")
        preview_response = self.client.post(
            f"/profiles/fixture/jobs/{self.job['id']}/cover-letter-preview",
            json=body,
        )
        self.assertEqual(
            preview_response.status_code, 200, preview_response.text,
        )
        edited_text = preview_response.json()["preview_text"] + "\n\nPython"
        approval = self._review(
            edited_text=edited_text, body=body,
            request_id="history-edit-removed-fingerprints",
        )
        self.assertEqual(approval.status_code, 201, approval.text)
        with self.store.engine.connect() as connection:
            saved = dict(connection.execute(select(m.documents).where(
                m.documents.c.id == approval.json()["document_id"],
            )).mappings().one())
        context = deepcopy(saved["generation_context"])
        self.assertIn("source_fact_fingerprints", context)
        context.pop("source_fact_fingerprints")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == saved["id"],
            ).values(generation_context=context))
        documents = application_documents(
            self.store, self.application_id, self.output,
        )
        edited = self._letter(documents, 2)
        self.assertIsNone(edited["preview_text"])
        self.assertIsNotNone(edited["preview_error"])

    def test_malformed_saved_reviewed_provenance_shapes_fail_history_readback(self):
        body = self._preview_body(length="very short")
        preview_response = self.client.post(
            f"/profiles/fixture/jobs/{self.job['id']}/cover-letter-preview",
            json=body,
        )
        self.assertEqual(
            preview_response.status_code, 200, preview_response.text,
        )
        edited_text = preview_response.json()["preview_text"] + "\n\nPython"
        approval = self._review(
            edited_text=edited_text, body=body,
            request_id="history-edit-malformed-provenance",
        )
        self.assertEqual(approval.status_code, 201, approval.text)
        with self.store.engine.connect() as connection:
            saved = dict(connection.execute(select(m.documents).where(
                m.documents.c.id == approval.json()["document_id"],
            )).mappings().one())
        original_context = deepcopy(saved["generation_context"])
        cases = [
            ("context-string", "malformed"),
            ("context-list", []),
            ("job-snapshot-string", {**original_context, "job_snapshot": "malformed"}),
            ("job-snapshot-null", {**original_context, "job_snapshot": None}),
            ("job-snapshot-list", {**original_context, "job_snapshot": []}),
            ("job-snapshot-missing", {
                key: value for key, value in original_context.items()
                if key != "job_snapshot"
            }),
            ("story-refs-string", {**original_context, "story_refs": "malformed"}),
            ("fingerprints-string", {
                **original_context, "source_fact_fingerprints": "malformed",
            }),
            ("fingerprints-missing", {
                key: value for key, value in original_context.items()
                if key != "source_fact_fingerprints"
            }),
            ("company-claims-string", {
                **original_context, "company_claims": "malformed",
            }),
            ("company-claims-missing", {
                key: value for key, value in original_context.items()
                if key != "company_claims"
            }),
            ("provenance-schema-missing", {
                key: value for key, value in original_context.items()
                if key != "provenance_schema"
            }),
            ("provenance-schema-wrong", {
                **original_context, "provenance_schema": 2,
            }),
        ]
        for label, context in cases:
            with self.subTest(case=label):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == saved["id"],
                    ).values(generation_context=context))
                documents = application_documents(
                    self.store, self.application_id, self.output,
                )
                edited = self._letter(documents, 2)
                self.assertIsNone(edited["preview_text"])
                self.assertIsNotNone(edited["preview_error"])
                download = self.client.get(
                    f"/profiles/fixture/documents/{saved['id']}/txt",
                )
                self.assertEqual(download.status_code, 409, download.text)


if __name__ == "__main__":
    unittest.main()
