"""Ordinary supporting-document upload, selection readback and mock upload guards (#135).

Exercises the non-controlled document-library and supporting-document APIs,
the normal read_selected_files service caller and the ordinary mock adapter
with local synthetic records only. No provider, external network or browser
receipt is involved.
"""
from pathlib import Path
import tempfile
import unittest

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.mock_adapter import apply_mock
from services.applications.attempt_history import read_attempt_history
from services.applications.supporting_documents import (
    SupportingDocumentError, read_selected_files,
)
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from tests.answer_review_fixtures import record_mock_slot_reviews


_ACTION = "APPLICATION_SUPPORTING_DOCUMENTS_SELECTED"
_DROP = object()


class OrdinarySupportingDocumentUploadReadbackTests(unittest.TestCase):
    """Keep ordinary upload and readback scoped to the selected job and bytes."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-mj134-ordinary-readback-")
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'ordinary-readback.db').as_posix()}"
        self.store = Store(self.database_url)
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
        self.url_a = (
            f"/profiles/fixture/applications/{self.app_a}/supporting-documents"
        )
        self.url_b = (
            f"/profiles/fixture/applications/{self.app_b}/supporting-documents"
        )

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def _upload(self, filename: str, content: bytes,
                kind: str = "SUPPORTING_DOCUMENT",
                media_type: str = "text/plain") -> dict:
        response = self.client.post(
            "/profiles/fixture/document-library",
            content=content,
            headers={
                "Content-Type": media_type,
                "X-Filename": filename,
                "X-Document-Kind": kind,
                "X-Document-Label": f"Synthetic {filename}",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def _select(self, url: str, revision_id: str, request_id: str) -> None:
        response = self.client.put(url, json={
            "revision_ids": [revision_id], "request_id": request_id,
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["selected_revision_ids"], [revision_id])

    def _event(self, application_id: str) -> dict:
        with self.store.engine.connect() as connection:
            rows = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == _ACTION,
            )).mappings()]
        return max(rows, key=lambda event: (event.get("payload") or {}).get("sequence", 0))

    def _set_payload(self, event_id: str, payload: dict) -> None:
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == event_id,
            ).values(payload=payload))

    def _set_route_origin(self, application_id: str, origin: str) -> None:
        application = self.store.application(application_id)
        with self.store.engine.begin() as connection:
            route = connection.execute(select(m.routes.c.requisition).where(
                m.routes.c.id == application["route_id"],
            )).mappings().one()
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(url=f"{origin}/ats/apply/{route['requisition']}"))

    def test_ordinary_library_upload_and_job_scoped_supporting_readback(self):
        resume = self._upload(
            "synthetic-resume.txt", b"Synthetic uploaded base resume.",
            kind="BASE_RESUME",
        )
        letter = self._upload(
            "synthetic-cover-letter.txt", b"Synthetic uploaded cover letter.",
            kind="COVER_LETTER",
        )
        support_a = self._upload(
            "support-a.txt", b"Synthetic supporting bytes for job A.",
        )
        support_b = self._upload(
            "support-b.txt", b"Synthetic supporting bytes for job B.",
            kind="CERTIFICATION",
        )
        for record, expected in (
            (resume, b"Synthetic uploaded base resume."),
            (letter, b"Synthetic uploaded cover letter."),
            (support_a, b"Synthetic supporting bytes for job A."),
            (support_b, b"Synthetic supporting bytes for job B."),
        ):
            download = self.client.get(
                f"/profiles/fixture/document-library/{record['revision_id']}"
            )
            self.assertEqual(download.status_code, 200, download.text)
            self.assertEqual(download.content, expected)

        self._select(self.url_a, support_a["revision_id"], "ordinary-job-a")
        self._select(self.url_b, support_b["revision_id"], "ordinary-job-b")
        view_a = self.client.get(self.url_a)
        view_b = self.client.get(self.url_b)
        self.assertEqual(view_a.status_code, 200, view_a.text)
        self.assertEqual(view_b.status_code, 200, view_b.text)
        self.assertEqual(view_a.json()["job_id"], self.job_a["id"])
        self.assertEqual(view_b.json()["job_id"], self.job_b["id"])
        self.assertEqual(
            view_a.json()["selected_revision_ids"], [support_a["revision_id"]],
        )
        self.assertEqual(
            view_b.json()["selected_revision_ids"], [support_b["revision_id"]],
        )
        self.assertEqual(
            {row["revision_id"] for row in view_a.json()["available"]},
            {support_a["revision_id"], support_b["revision_id"]},
        )

        files_a = read_selected_files(self.store, self.root, "fixture", self.app_a)
        files_b = read_selected_files(self.store, self.root, "fixture", self.app_b)
        self.assertEqual(len(files_a), 1)
        self.assertEqual(len(files_b), 1)
        self.assertEqual(files_a[0]["job_id"], self.job_a["id"])
        self.assertEqual(files_b[0]["job_id"], self.job_b["id"])
        self.assertEqual(files_a[0]["content"], b"Synthetic supporting bytes for job A.")
        self.assertEqual(files_b[0]["content"], b"Synthetic supporting bytes for job B.")
        self.assertEqual(files_a[0]["sha256"], support_a["sha256"])
        self.assertEqual(files_b[0]["sha256"], support_b["sha256"])
        self.assertEqual(
            self.client.get(
                f"/profiles/fixture/document-library/{support_a['revision_id']}"
            ).content,
            b"Synthetic supporting bytes for job A.",
        )

    def test_ordinary_selection_readback_rejects_scope_field_drift(self):
        support_a = self._upload(
            "support-a.txt", b"Synthetic supporting bytes for job A.",
        )
        support_b = self._upload(
            "support-b.txt", b"Synthetic supporting bytes for job B.",
        )
        self._select(self.url_a, support_a["revision_id"], "job-a-readback")
        self._select(self.url_b, support_b["revision_id"], "job-b-readback")
        event = self._event(self.app_a)
        original = dict(event["payload"])
        variants = (
            ("profile_id", "other-profile"),
            ("application_id", "other-application"),
            ("job_id", self.job_b["id"]),
            ("job_id", ""),
            ("job_id", _DROP),
        )
        for field, value in variants:
            with self.subTest(field=field, value="missing" if value is _DROP else value):
                tampered = dict(original)
                if value is _DROP:
                    tampered.pop(field, None)
                else:
                    tampered[field] = value
                self._set_payload(event["id"], tampered)

                failed = self.client.get(self.url_a)
                self.assertEqual(failed.status_code, 503, failed.text)
                self.assertEqual(
                    failed.json(), {"detail": {"code": "SUPPORTING_DOCUMENTS_UNAVAILABLE"}},
                )
                self.assertNotIn(support_a["revision_id"], failed.text)
                self.assertNotIn(support_b["revision_id"], failed.text)
                self.assertNotIn(self.job_b["id"], failed.text)

                replay = self.client.put(self.url_a, json={
                    "revision_ids": [support_a["revision_id"]],
                    "request_id": "job-a-readback",
                })
                self.assertEqual(replay.status_code, 409, replay.text)
                self.assertEqual(
                    replay.json(), {"detail": {"code": "SUPPORTING_DOCUMENT_REQUEST_ID_REUSED"}},
                )
                self.assertNotIn(support_a["revision_id"], replay.text)
                self.assertNotIn(self.job_b["id"], replay.text)
                with self.assertRaisesRegex(
                    SupportingDocumentError, "SUPPORTING_DOCUMENT_SCOPE_MISMATCH",
                ):
                    read_selected_files(self.store, self.root, "fixture", self.app_a)

                sibling = self.client.get(self.url_b)
                self.assertEqual(sibling.status_code, 200, sibling.text)
                self.assertEqual(sibling.json()["job_id"], self.job_b["id"])
                self.assertEqual(
                    sibling.json()["selected_revision_ids"], [support_b["revision_id"]],
                )
                sibling_files = read_selected_files(
                    self.store, self.root, "fixture", self.app_b,
                )
                self.assertEqual(sibling_files[0]["content"], b"Synthetic supporting bytes for job B.")

                self._set_payload(event["id"], original)
                restored = self.client.get(self.url_a)
                self.assertEqual(restored.status_code, 200, restored.text)
                self.assertEqual(restored.json()["job_id"], self.job_a["id"])
                self.assertEqual(
                    restored.json()["selected_revision_ids"], [support_a["revision_id"]],
                )

    def test_ordinary_replay_readback_fails_closed_after_later_scope_drift(self):
        first = self._upload(
            "support-first.txt", b"Synthetic first supporting version.",
        )
        second = self._upload(
            "support-second.txt", b"Synthetic second supporting version.",
        )
        self._select(self.url_a, first["revision_id"], "first-selection")
        self._select(self.url_a, second["revision_id"], "second-selection")
        latest = self._event(self.app_a)
        self.assertEqual(latest["payload"]["request_id"], "second-selection")
        tampered = {**latest["payload"], "job_id": self.job_b["id"]}
        self._set_payload(latest["id"], tampered)

        blocked = self.client.get(self.url_a)
        self.assertEqual(blocked.status_code, 503, blocked.text)
        self.assertEqual(
            blocked.json(), {"detail": {"code": "SUPPORTING_DOCUMENTS_UNAVAILABLE"}},
        )

        replay = self.client.put(self.url_a, json={
            "revision_ids": [first["revision_id"]],
            "request_id": "first-selection",
        })
        self.assertEqual(replay.status_code, 422, replay.text)
        self.assertEqual(
            replay.json(), {"detail": {"code": "SUPPORTING_DOCUMENT_SCOPE_MISMATCH"}},
        )
        self.assertNotIn(first["revision_id"], replay.text)
        self.assertNotIn(second["revision_id"], replay.text)
        self.assertNotIn(self.job_b["id"], replay.text)
        self.assertNotIn("Synthetic", replay.text)

        saved = self.client.put(self.url_a, json={
            "revision_ids": [first["revision_id"]],
            "request_id": "recovered-selection",
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertFalse(saved.json()["replayed"])
        self.assertEqual(saved.json()["job_id"], self.job_a["id"])
        self.assertEqual(
            saved.json()["selected_revision_ids"], [first["revision_id"]],
        )
        recovered = read_selected_files(self.store, self.root, "fixture", self.app_a)
        self.assertEqual(recovered[0]["job_id"], self.job_a["id"])
        self.assertEqual(recovered[0]["content"], b"Synthetic first supporting version.")

    def test_ordinary_mock_upload_rejects_scope_drift_before_network(self):
        uploaded = self._upload(
            "support-a.txt", b"Synthetic supporting bytes for job A.",
        )
        self._select(self.url_a, uploaded["revision_id"], "mock-scope-drift")
        event = self._event(self.app_a)
        original = dict(event["payload"])
        original_application = self.store.application(self.app_a)
        self._set_route_origin(self.app_a, "http://127.0.0.1:1")
        with fixture_server() as origin:
            self._set_route_origin(self.app_a, origin)
            variants = (
                ("profile_id", "other-profile"),
                ("application_id", "other-application"),
                ("job_id", self.job_b["id"]),
                ("job_id", _DROP),
            )
            for field, value in variants:
                with self.subTest(field=field, value=value):
                    tampered = dict(original)
                    if value is _DROP:
                        tampered.pop(field, None)
                    else:
                        tampered[field] = value
                    self._set_payload(event["id"], tampered)
                    with self.store.engine.begin() as connection:
                        connection.execute(update(m.applications).where(
                            m.applications.c.id == self.app_a,
                        ).values(
                            state="PREPARED", trace=original_application["trace"],
                        ))
                    with self.assertRaisesRegex(
                        ValueError, "SUPPORTING_DOCUMENT_SCOPE_MISMATCH",
                    ):
                        apply_mock(
                            self.store, self.app_a, origin, self.root, submit=False,
                        )
                    self.assertEqual(
                        httpx.get(
                            origin + "/_test/request-counts", trust_env=False,
                        ).json(),
                        {"review": 0, "submit": 0},
                    )
                    self.assertEqual(
                        self.store.application(self.app_a)["state"], "REVIEW_REQUIRED",
                    )
            self._set_payload(event["id"], original)

    def test_scope_mismatch_refusal_survives_store_and_api_reopen(self):
        uploaded = self._upload("durable-scope.txt", b"Synthetic durable evidence.")
        revision_id = uploaded["revision_id"]
        self._select(self.url_a, revision_id, "durable-scope")
        event = self._event(self.app_a)
        original = dict(event["payload"])
        self._set_payload(event["id"], {**original, "job_id": self.job_b["id"]})

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))
        view = self.client.get(self.url_a)
        self.assertEqual(view.status_code, 503, view.text)
        self.assertEqual(view.json(), {"detail": {"code": "SUPPORTING_DOCUMENTS_UNAVAILABLE"}})
        replay = self.client.put(self.url_a, json={
            "revision_ids": [revision_id], "request_id": "durable-scope",
        })
        self.assertEqual(replay.status_code, 409, replay.text)
        with fixture_server() as origin:
            self._set_route_origin(self.app_a, origin)
            with self.assertRaisesRegex(ValueError, "SUPPORTING_DOCUMENT_SCOPE_MISMATCH"):
                apply_mock(self.store, self.app_a, origin, self.root, submit=False)
            self.assertEqual(
                httpx.get(origin + "/_test/request-counts", trust_env=False).json(),
                {"review": 0, "submit": 0},
            )
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))
        self.assertEqual(self.store.application(self.app_a)["state"], "REVIEW_REQUIRED")
        self.assertEqual(self.client.get(self.url_a).status_code, 503)
        self._set_payload(event["id"], original)
        recovered = self.client.get(self.url_a)
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["selected_revision_ids"], [revision_id])
        self.assertEqual(
            read_selected_files(self.store, self.root, "fixture", self.app_a)[0]["content"],
            b"Synthetic durable evidence.",
        )

    def test_archived_selection_refuses_after_reopen_then_restored_bytes_upload(self):
        content = b"Synthetic restored supporting evidence."
        uploaded = self._upload("restored-support.txt", content)
        revision_id = uploaded["revision_id"]
        self._select(self.url_a, revision_id, "restore-selection")
        archive_url = f"/profiles/fixture/document-library/{revision_id}"
        archived = self.client.post(
            archive_url + "/archive", headers={"Idempotency-Key": "restore-test-archive"},
        )
        self.assertEqual(archived.status_code, 200, archived.text)
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))
        view = self.client.get(self.url_a)
        self.assertEqual(view.status_code, 200, view.text)
        self.assertEqual(view.json()["selected_revision_ids"], [revision_id])
        self.assertEqual(view.json()["unavailable_revision_ids"], [revision_id])

        with fixture_server() as origin:
            self._set_route_origin(self.app_a, origin)
            with self.assertRaisesRegex(ValueError, "SUPPORTING_DOCUMENT_UNAVAILABLE"):
                apply_mock(self.store, self.app_a, origin, self.root, submit=False)
            self.assertEqual(
                httpx.get(origin + "/_test/request-counts", trust_env=False).json(),
                {"review": 0, "submit": 0},
            )
            self.assertEqual(self.store.application(self.app_a)["state"], "REVIEW_REQUIRED")
            restored = self.client.post(
                archive_url + "/restore", headers={"Idempotency-Key": "restore-test-restore"},
            )
            self.assertEqual(restored.status_code, 200, restored.text)
            view = self.client.get(self.url_a)
            self.assertEqual(view.json()["selected_revision_ids"], [revision_id])
            self.assertEqual(view.json()["unavailable_revision_ids"], [])
            record_mock_slot_reviews(self.store, self.app_a, origin)
            result = apply_mock(
                self.store, self.app_a, origin, self.root, submit=False,
                request_id="restored-support-upload",
            )
            self.assertEqual(result["state"], "DRY_RUN_COMPLETE")
            self.assertEqual(
                httpx.get(origin + "/_test/request-counts", trust_env=False).json(),
                {"review": 1, "submit": 0},
            )
            self.assertEqual(
                httpx.get(origin + "/_test/supporting-uploads", trust_env=False).json(),
                {"uploads": [{"filename": "restored-support.txt", "size_bytes": len(content),
                               "sha256": uploaded["sha256"]}]},
            )

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))
        self.assertEqual(self.client.get(self.url_a).json()["selected_revision_ids"], [revision_id])
        self.assertEqual(read_selected_files(self.store, self.root, "fixture", self.app_a)[0]["content"], content)
        manifest = read_attempt_history(self.store, "fixture", self.app_a)["attempts"][0]["verified_uploads"]
        self.assertEqual(
            [item for item in manifest if item["kind"] == "supporting-document"],
            [{"kind": "supporting-document", "document_id": revision_id,
              "size_bytes": len(content), "sha256": uploaded["sha256"]}],
        )

    def test_ordinary_supporting_bytes_tamper_fails_before_network_and_recovers(self):
        content_a = b"Synthetic supporting bytes for job A."
        content_b = b"Synthetic supporting bytes for job B."
        uploaded_a = self._upload("support-a.txt", content_a)
        uploaded_b = self._upload("support-b.txt", content_b)
        self._select(self.url_a, uploaded_a["revision_id"], "bytes-job-a")
        self._select(self.url_b, uploaded_b["revision_id"], "bytes-job-b")
        stored_a = self.root / "uploads" / f"{uploaded_a['id']}.{uploaded_a['format']}"
        self.assertEqual(stored_a.read_bytes(), content_a)
        stored_a.write_bytes(b"X" * len(content_a))

        self._set_route_origin(self.app_a, "http://127.0.0.1:1")
        with fixture_server() as origin:
            self._set_route_origin(self.app_a, origin)
            with self.assertRaisesRegex(ValueError, "SUPPORTING_DOCUMENT_CHANGED"):
                apply_mock(
                    self.store, self.app_a, origin, self.root, submit=False,
                )
            self.assertEqual(
                httpx.get(origin + "/_test/request-counts", trust_env=False).json(),
                {"review": 0, "submit": 0},
            )
        self.assertEqual(
            self.store.application(self.app_a)["state"], "REVIEW_REQUIRED",
        )
        selection = self.client.get(self.url_a)
        self.assertEqual(selection.status_code, 200, selection.text)
        self.assertEqual(
            selection.json()["selected_revision_ids"], [uploaded_a["revision_id"]],
        )
        tampered_download = self.client.get(
            f"/profiles/fixture/document-library/{uploaded_a['revision_id']}"
        )
        self.assertEqual(tampered_download.status_code, 409, tampered_download.text)

        stored_a.write_bytes(content_a)
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))
        restored = self.client.get(self.url_a)
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()["job_id"], self.job_a["id"])
        self.assertEqual(
            restored.json()["selected_revision_ids"], [uploaded_a["revision_id"]],
        )
        restored_download = self.client.get(
            f"/profiles/fixture/document-library/{uploaded_a['revision_id']}"
        )
        self.assertEqual(restored_download.status_code, 200, restored_download.text)
        self.assertEqual(restored_download.content, content_a)
        files_a = read_selected_files(self.store, self.root, "fixture", self.app_a)
        self.assertEqual(files_a[0]["job_id"], self.job_a["id"])
        self.assertEqual(files_a[0]["content"], content_a)
        self.assertEqual(files_a[0]["sha256"], uploaded_a["sha256"])
        files_b = read_selected_files(self.store, self.root, "fixture", self.app_b)
        self.assertEqual(files_b[0]["job_id"], self.job_b["id"])
        self.assertEqual(files_b[0]["content"], content_b)
        self.assertEqual(files_b[0]["sha256"], uploaded_b["sha256"])


if __name__ == "__main__":
    unittest.main()
