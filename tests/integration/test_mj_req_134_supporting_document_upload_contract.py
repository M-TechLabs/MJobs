"""Synthetic API acceptance for supporting-document types and exact versions."""
import unittest
from unittest.mock import patch

from sqlalchemy import select, update

from packages.persistence import models as m
from services.applications import controlled_dry_run as fixture_flow
from services.applications.adapters.workday_uploads import preflight_workday_uploads
from tests.integration import test_application_supporting_documents as supporting_tests


class SupportingDocumentUploadContractTests(unittest.TestCase):
    """Use the normal fixture APIs with synthetic document bytes only."""

    def setUp(self):
        profile = dict(supporting_tests.PROFILE)
        profile["answers"] = [
            *supporting_tests.PROFILE["answers"],
            {"id": "weekends", "question": "Can you work weekends?",
             "text": "Yes, weekends are available.",
             "source": "fictional-test-profile", "verified": True,
             "user_approved": True, "confidence": 100},
        ]
        with patch.object(supporting_tests, "PROFILE", profile):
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

    def execute(self, operation_id):
        from workers.tasks import execute_operation
        database_url = f"sqlite:///{(self.root / 'supporting-docs.db').as_posix()}"
        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }):
            return execute_operation(operation_id)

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

    def test_selected_supporting_revision_does_not_leak_to_another_job(self):
        first_bytes = b"Synthetic supporting evidence for the first job only."
        first = self._upload(first_bytes).json()
        selection_url = self.path() + "/supporting-documents"
        selected = self.client.put(selection_url, json={
            "revision_ids": [first["revision_id"]],
            "request_id": "synthetic-mj134-first-job-selection",
        })
        self.assertEqual(selected.status_code, 200, selected.text)
        self.assertEqual(selected.json()["selected_revision_ids"], [first["revision_id"]])

        source_preview = fixture_flow.preview(self.store, "fixture", self.application_id)
        self.assertEqual(
            [item["revision_id"] for item in source_preview["supporting_documents"]],
            [first["revision_id"]],
        )
        _, source_supporting = fixture_flow._snapshots(
            self.store, self.root, source_preview,
        )
        self.assertEqual(
            [(item.document_id, item.content) for item in source_supporting],
            [(first["revision_id"], first_bytes)],
        )

        other_job = next(job for job in self.store.jobs("fixture")
                         if job["id"] != self.job_id)
        other_application = supporting_tests.prepare(
            self.store, other_job["id"], "fixture", self.root,
        )
        other_route_id = self.store.application(other_application)["route_id"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == other_route_id,
            ).values(
                provider="greenhouse",
                url="https://boards.greenhouse.io/example/jobs/67890",
            ))
        other_url = (
            f"/profiles/fixture/applications/{other_application}"
            "/controlled-dry-run/supporting-documents"
        )
        other_selection = self.client.get(other_url)
        self.assertEqual(other_selection.status_code, 200, other_selection.text)
        self.assertEqual(other_selection.json()["selected_revision_ids"], [])
        self.assertEqual(
            self.client.get(selection_url).json()["selected_revision_ids"],
            [first["revision_id"]],
        )

        other_preview = fixture_flow.preview(self.store, "fixture", other_application)
        self.assertEqual(other_preview["supporting_documents"], [])
        _, other_supporting = fixture_flow._snapshots(self.store, self.root, other_preview)
        self.assertEqual(other_supporting, [])

        with self.store.engine.connect() as connection:
            events = connection.execute(select(
                m.audit.c.entity_id, m.audit.c.payload,
            ).where(
                m.audit.c.action == "APPLICATION_FIXTURE_SUPPORTING_DOCUMENTS_SELECTED",
                m.audit.c.entity_id.in_([self.application_id, other_application]),
            )).mappings().all()
        self.assertEqual(
            [(event["entity_id"], event["payload"]["job_id"],
              [item["revision_id"] for item in event["payload"]["items"]])
             for event in events],
            [(self.application_id, self.job_id, [first["revision_id"]])],
        )

    def test_archived_selected_revision_blocks_controlled_run_before_queue(self):
        route_id = self.store.application(self.application_id)["route_id"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == route_id,
            ).values(
                provider="workday",
                url="https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Engineer_R12345",
            ))
        revision = self._upload(
            b"Synthetic archived supporting document must never be sent."
        ).json()
        selection_url = self.path() + "/supporting-documents"
        selected = self.client.put(selection_url, json={
            "revision_ids": [revision["revision_id"]],
            "request_id": "synthetic-mj134-archive-gate-selection",
        })
        self.assertEqual(selected.status_code, 200, selected.text)
        archived = self.client.post(
            f"/profiles/fixture/document-library/{revision['revision_id']}/archive",
            headers={"Idempotency-Key": "synthetic-mj134-archive-gate"},
        )
        self.assertEqual(archived.status_code, 200, archived.text)
        selection_after_archive = self.client.get(selection_url)
        self.assertEqual(selection_after_archive.status_code, 200, selection_after_archive.text)
        self.assertEqual(
            selection_after_archive.json()["unavailable_revision_ids"],
            [revision["revision_id"]],
        )
        preview_response = self.client.get(self.path())
        self.assertEqual(preview_response.status_code, 200, preview_response.text)
        preview = preview_response.json()
        self.assertFalse(preview["ready"], preview)
        self.assertIn("SUPPORTING_DOCUMENT_UNAVAILABLE", preview["blockers"])
        queued = self.client.post(self.path() + "/runs", json={
            "request_id": "synthetic-mj134-archive-gate-run",
            "fingerprint": preview["fingerprint"],
        })
        self.assertEqual(queued.status_code, 409, queued.text)
        self.assertEqual(
            queued.json()["detail"]["code"], "CONTROLLED_DRY_RUN_REVIEW_REQUIRED",
        )
        not_queued = self.client.get(
            self.path() + "/runs/synthetic-mj134-archive-gate-run"
        )
        self.assertEqual(not_queued.status_code, 404, not_queued.text)

    def test_controlled_run_request_preflights_reopened_historical_bytes_without_browser(self):
        first_bytes = b"Synthetic request-preflight supporting version one."
        second_bytes = b"Synthetic request-preflight supporting version two."
        route_id = self.store.application(self.application_id)["route_id"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == route_id,
            ).values(
                provider="workday",
                url="https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Engineer_R12345",
            ))
        first = self._upload(first_bytes).json()
        second = self._upload(second_bytes, series=first["series_id"]).json()
        selected = self.client.put(self.path() + "/supporting-documents", json={
            "revision_ids": [first["revision_id"]],
            "request_id": "synthetic-mj134-request-preflight-version-one",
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

        preview_response = self.client.get(self.path())
        self.assertEqual(preview_response.status_code, 200, preview_response.text)
        preview = preview_response.json()
        self.assertEqual(preview["provider"], "workday")
        self.assertTrue(preview["ready"], preview.get("blockers"))
        reviewed = self.client.post(self.path() + "/reviews", json={
            "request_id": "synthetic-mj134-request-preflight-review",
            "fingerprint": preview["fingerprint"],
            "acknowledged": True,
        })
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        queued = self.client.post(self.path() + "/runs", json={
            "request_id": "synthetic-mj134-request-preflight-run",
            "fingerprint": preview["fingerprint"],
        })
        self.assertEqual(queued.status_code, 202, queued.text)

        captured = {}
        real_preflight = preflight_workday_uploads

        def capture_preflight(fields, snapshots):
            selected_supporting = [item for item in snapshots
                                   if item.kind == "supporting-document"]
            captured["snapshots"] = selected_supporting
            captured["manifest"] = real_preflight(fields, snapshots)
            return captured["manifest"]

        def stop_before_browser(current, prepared, supporting, *, check, capture_root=None):
            captured["browser_boundary_reached"] = True
            raise fixture_flow.ControlledDryRunError("SYNTHETIC_STOP_BEFORE_BROWSER")

        from workers.tasks import execute_operation
        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }), patch(
            "services.applications.adapters.workday_uploads.preflight_workday_uploads",
            side_effect=capture_preflight,
        ), patch(
            "services.applications.controlled_dry_run.run_browser",
            side_effect=stop_before_browser,
        ):
            result = execute_operation(queued.json()["operation_id"])

        self.assertTrue(captured.get("browser_boundary_reached"))
        self.assertEqual(len(captured["snapshots"]), 1)
        self.assertEqual(captured["snapshots"][0].document_id, first["revision_id"])
        self.assertEqual(captured["snapshots"][0].content, first_bytes)
        self.assertEqual(captured["manifest"][-1], {
            "kind": "supporting-document",
            "document_id": first["revision_id"],
            "size_bytes": len(first_bytes),
            "sha256": first["sha256"],
        })
        self.assertNotEqual(result.get("status"), "COMPLETED")
        self.assertNotEqual(second["revision_id"], first["revision_id"])

    def test_selected_supporting_replacement_after_review_blocks_before_browser(self):
        original_bytes = b"Synthetic reviewed supporting document bytes."
        replacement_bytes = b"Synthetic intervening replacement document bytes."
        original = self._upload(original_bytes).json()
        replacement = self._upload(replacement_bytes, series=original["series_id"]).json()
        selection_path = self.path() + "/supporting-documents"
        selected = self.client.put(selection_path, json={
            "revision_ids": [original["revision_id"]],
            "request_id": "synthetic-mj134-race-initial-selection",
        })
        self.assertEqual(selected.status_code, 200, selected.text)
        preview = self.client.get(self.path()).json()
        reviewed = self.client.post(self.path() + "/reviews", json={
            "request_id": "synthetic-mj134-race-review",
            "fingerprint": preview["fingerprint"], "acknowledged": True,
        })
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        queued = self.client.post(self.path() + "/runs", json={
            "request_id": "synthetic-mj134-race-run",
            "fingerprint": preview["fingerprint"],
        })
        self.assertEqual(queued.status_code, 202, queued.text)

        real_read = fixture_flow.read_selected_files
        changed = False

        def replace_after_review(*args, **kwargs):
            nonlocal changed
            if not changed:
                changed = True
                response = self.client.put(selection_path, json={
                    "revision_ids": [replacement["revision_id"]],
                    "request_id": "synthetic-mj134-race-intervening-selection",
                })
                self.assertEqual(response.status_code, 200, response.text)
            return real_read(*args, **kwargs)

        browser = patch("services.applications.controlled_dry_run.run_browser")
        with browser as run_browser, patch.object(
            fixture_flow, "read_selected_files", side_effect=replace_after_review,
        ):
            result = self.execute(queued.json()["operation_id"])

        self.assertTrue(changed)
        run_browser.assert_not_called()
        self.assertEqual(result["status"], "BLOCKED", result)
        saved = self.client.get(self.path() + "/runs/synthetic-mj134-race-run")
        self.assertEqual(saved.json()["error_code"], "CONTROLLED_DRY_RUN_DOCUMENT_CHANGED")
        self.assertIsNone(saved.json()["receipt"])


if __name__ == "__main__":
    unittest.main()
