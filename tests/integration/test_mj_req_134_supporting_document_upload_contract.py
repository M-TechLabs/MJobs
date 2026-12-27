"""Synthetic API acceptance for supporting-document types and exact versions."""
import unittest

from sqlalchemy import update

from packages.persistence import models as m
from services.applications import controlled_dry_run as fixture_flow
from services.applications.adapters.workday_uploads import preflight_workday_uploads
from tests.integration import test_application_supporting_documents as supporting_tests


class SupportingDocumentUploadContractTests(unittest.TestCase):
    """Use the normal fixture APIs with synthetic document bytes only."""

    def setUp(self):
        supporting_tests.ApplicationSupportingDocumentTests.setUp(self)
        route_id = self.store.application(self.application_id)["route_id"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == route_id,
            ).values(
                provider="greenhouse",
                url="https://boards.greenhouse.io/example/jobs/12345",
            ))

    tearDown = supporting_tests.ApplicationSupportingDocumentTests.tearDown

    def path(self):
        return f"/profiles/fixture/applications/{self.application_id}/controlled-dry-run"

    def _upload(self, content, *, kind="SUPPORTING_DOCUMENT", series=None):
        headers = {
            "Content-Type": "text/plain",
            "X-Filename": "synthetic-supporting-evidence.txt",
            "X-Document-Kind": kind,
            "X-Document-Label": "Synthetic supporting evidence",
        }
        if series is not None:
            headers["X-Document-Series"] = series
        return self.client.post(
            "/profiles/fixture/document-library",
            content=content,
            headers=headers,
        )

    def test_selected_supporting_version_is_typed_exact_and_required_preflighted(self):
        first_bytes = b"Synthetic supporting document version one."
        second_bytes = b"Synthetic supporting document version two."
        first_response = self._upload(first_bytes)
        self.assertEqual(first_response.status_code, 201, first_response.text)
        first = first_response.json()
        second_response = self._upload(second_bytes, series=first["series_id"])
        self.assertEqual(second_response.status_code, 201, second_response.text)
        second = second_response.json()

        self.assertEqual(first["document_kind"], "SUPPORTING_DOCUMENT")
        self.assertEqual(second["document_kind"], "SUPPORTING_DOCUMENT")
        self.assertEqual(first["series_id"], second["series_id"])
        self.assertEqual((first["version"], second["version"]), (1, 2))
        self.assertNotEqual(first["revision_id"], second["revision_id"])
        self.assertNotEqual(first["sha256"], second["sha256"])

        selection_url = self.path() + "/supporting-documents"
        selected = self.client.put(selection_url, json={
            "revision_ids": [first["revision_id"]],
            "request_id": "synthetic-mj134-select-version-one",
        })
        self.assertEqual(selected.status_code, 200, selected.text)
        self.assertEqual(selected.json()["selected_revision_ids"], [first["revision_id"]])

        first_download = self.client.get(
            f"/profiles/fixture/document-library/{first['revision_id']}"
        )
        second_download = self.client.get(
            f"/profiles/fixture/document-library/{second['revision_id']}"
        )
        self.assertEqual(first_download.status_code, 200, first_download.text)
        self.assertEqual(second_download.status_code, 200, second_download.text)
        self.assertEqual(first_download.content, first_bytes)
        self.assertEqual(second_download.content, second_bytes)
        self.assertEqual(
            self.client.get(selection_url).json()["selected_revision_ids"],
            [first["revision_id"]],
        )

        current = fixture_flow.preview(self.store, "fixture", self.application_id)
        prepared, supporting = fixture_flow._snapshots(self.store, self.root, current)
        self.assertEqual(len(supporting), 1)
        fields = [
            {"kind": "resume", "required": True, "ambiguous": False},
            {"kind": "cover-letter", "required": True, "ambiguous": False},
            {"kind": "supporting-document", "required": True, "ambiguous": False},
        ]
        manifest = preflight_workday_uploads(fields, [*prepared, *supporting])
        self.assertEqual(manifest[-1], {
            "kind": "supporting-document",
            "document_id": first["revision_id"],
            "size_bytes": len(first_bytes),
            "sha256": first["sha256"],
        })
        self.assertNotIn(first_bytes.decode(), str(manifest))
        self.assertNotIn("synthetic-supporting-evidence.txt", str(manifest))
        with self.assertRaisesRegex(ValueError, "WORKDAY_UPLOAD_REQUIRED_MISSING"):
            preflight_workday_uploads(fields, prepared)

        wrong_kind = self._upload(
            b"Synthetic resume type must not satisfy a supporting-document slot.",
            kind="BASE_RESUME",
        )
        self.assertEqual(wrong_kind.status_code, 201, wrong_kind.text)
        normal_selection_url = (
            f"/profiles/fixture/applications/{self.application_id}/supporting-documents"
        )
        rejected = self.client.put(normal_selection_url, json={
            "revision_ids": [wrong_kind.json()["revision_id"]],
            "request_id": "synthetic-mj134-reject-resume-as-supporting",
        })
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(
            rejected.json()["detail"]["code"],
            "SUPPORTING_DOCUMENT_UNAVAILABLE",
        )

    def test_selected_historical_version_survives_store_reopen_and_preflight(self):
        first_bytes = b"Synthetic durable supporting document version one."
        second_bytes = b"Synthetic durable supporting document version two."
        first = self._upload(first_bytes).json()
        second = self._upload(second_bytes, series=first["series_id"]).json()
        selection_url = (
            f"/profiles/fixture/applications/{self.application_id}/supporting-documents"
        )
        selected = self.client.put(selection_url, json={
            "revision_ids": [first["revision_id"]],
            "request_id": "synthetic-mj134-durable-version-one",
        })
        self.assertEqual(selected.status_code, 200, selected.text)
        self.assertEqual(selected.json()["selected_revision_ids"], [first["revision_id"]])

        database_url = f"sqlite:///{(self.root / 'supporting-docs.db').as_posix()}"
        self.client.close()
        self.store.engine.dispose()
        self.store = supporting_tests.Store(database_url)
        self.client = supporting_tests.TestClient(supporting_tests.create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))

        reread = self.client.get(selection_url)
        self.assertEqual(reread.status_code, 200, reread.text)
        self.assertEqual(reread.json()["selected_revision_ids"], [first["revision_id"]])
        for revision, expected_bytes in ((first, first_bytes), (second, second_bytes)):
            response = self.client.get(
                f"/profiles/fixture/document-library/{revision['revision_id']}"
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.content, expected_bytes)

        current = fixture_flow.preview(self.store, "fixture", self.application_id)
        prepared, _ = fixture_flow._snapshots(self.store, self.root, current)
        from services.applications.supporting_documents import read_selected_files
        from services.applications.upload_integrity import snapshot_supporting
        selected_documents = read_selected_files(
            self.store, self.root, "fixture", self.application_id,
        )
        supporting = [snapshot_supporting(document) for document in selected_documents]
        fields = [
            {"kind": "resume", "required": True, "ambiguous": False},
            {"kind": "cover-letter", "required": True, "ambiguous": False},
            {"kind": "supporting-document", "required": True, "ambiguous": False},
        ]
        manifest = preflight_workday_uploads(fields, [*prepared, *supporting])
        supporting_manifest = [item for item in manifest
                               if item["kind"] == "supporting-document"]
        self.assertEqual(len(supporting_manifest), 1)
        self.assertEqual(supporting_manifest[0]["document_id"], first["revision_id"])
        self.assertEqual(supporting_manifest[0]["sha256"], first["sha256"])


if __name__ == "__main__":
    unittest.main()
