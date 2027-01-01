"""Synthetic private values under structured operation parameters stay redacted."""
from copy import deepcopy
import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.domain.operation_errors import operation_error_category
from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.aggregator_bootstrap import canonical_digest
from services.operations.progress import (
    operation_public_record,
    record_operation_progress,
)


class OperationPublicStructuredRedactionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-operation-structured-redaction-172-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'operations.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile({
            "id": "fixture", "name": "Synthetic Redaction Owner",
            "email": "synthetic-redaction-172@example.test",
            "answers": [], "facts": [],
        })
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)
        self.sentinel = "SYNTHETIC_PRIVATE_STRUCTURED_OPERATION_172"

    def _params(self, request_id):
        sentinel = self.sentinel
        return {
            "request_id": request_id,
            "source_id": "source-172",
            "profile_version": "v1",
            "profile_ids": ["fixture"],
            "preparation_priority": {
                "policy": "fresh-preparation-v1",
                "tier": 1,
                "queue_priority": "HIGH",
                "match_score": 88.5,
                "freshness_band": "FRESH",
                "enqueued_at": "2026-12-27T00:00:00Z",
                "timestamp_source": "attributes.reported_posted_at",
                "timestamp_kind": "POSTED",
                "timestamp_state": "KNOWN",
                "profile_version": f"{sentinel}_PROFILE_VERSION",
                "job_fingerprint": f"{sentinel}_JOB_FINGERPRINT",
                "reported_posted_at_raw": f"{sentinel}_RAW_DATE",
                "private_note": f"{sentinel}_PRIORITY",
            },
            "collection_contract": {
                "expected_count": 2,
                "tail_key": f"{sentinel}_TAIL_KEY",
                "expected_tail": f"{sentinel}_TAIL",
                "required_item_fields": [f"{sentinel}_FIELD"],
                "private_note": f"{sentinel}_CONTRACT",
                "tail_key_private": {"private": f"{sentinel}_NESTED_TAIL"},
            },
            "browser_admission_binding": {
                "version": 1,
                "digest": "a" * 64,
                "db_scope_digest": "b" * 64,
                "private_note": f"{sentinel}_BINDING",
            },
            "context": {"private": f"{sentinel}_CONTEXT"},
            "cover_letter_style": [{"private": f"{sentinel}_STYLE"}],
            "api_token": f"{sentinel}_TOKEN",
        }

    def _expected_params(self, request_id):
        return {
            "request_id": request_id,
            "source_id": "source-172",
            "profile_version": "v1",
            "profile_ids": ["fixture"],
            "preparation_priority": {
                "policy": "fresh-preparation-v1",
                "tier": 1,
                "queue_priority": "HIGH",
                "match_score": 88.5,
                "freshness_band": "FRESH",
                "enqueued_at": "2026-12-27T00:00:00Z",
                "timestamp_source": "attributes.reported_posted_at",
                "timestamp_kind": "POSTED",
                "timestamp_state": "KNOWN",
            },
            "collection_contract": {
                "expected_count": 2,
            },
            "browser_admission_binding": {
                "version": 1,
                "digest": "a" * 64,
                "db_scope_digest": "b" * 64,
            },
            "cover_letter_style": [],
        }

    def _insert(self, identifier, *, kind="DISCOVER", state="DEAD_LETTERED", attempt_count=1):
        sentinel = self.sentinel
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=identifier, kind=kind, entity_id="fixture",
                params=self._params(f"request-{identifier}"),
                state=state,
                error=f"PRIVATE OPERATION ERROR {sentinel}",
                updated_at="2026-12-27T00:00:00Z",
                attempt_count=attempt_count,
                current_step=f"PRIVATE STEP {sentinel}",
                progress=100 if state == "DEAD_LETTERED" else 0,
                started_at="2026-12-27T00:00:00Z",
                completed_at="2026-12-27T00:00:00Z"
                if state == "DEAD_LETTERED" else None,
                dead_lettered_at="2026-12-27T00:00:00Z"
                if state == "DEAD_LETTERED" else None,
                retry_count=0,
                recovery_metadata={
                    "action": "RETRY",
                    "reason_code": "NETWORK_ERROR",
                    "next_step": f"PRIVATE NEXT STEP {sentinel}",
                    "retry_after_seconds": "30",
                    "retryable": 1,
                    "error_category": f"{sentinel}_CATEGORY",
                    "private_note": f"{sentinel}_METADATA",
                },
                cancel_requested=False,
            ))

    def _rows(self, identifier):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == identifier,
            )).mappings().one())

    def test_structured_params_error_and_metadata_are_redacted_on_public_readback(self):
        identifier = "structured-operation-172"
        request_id = f"request-{identifier}"
        self._insert(identifier)
        before = self._rows(identifier)
        expected_params = self._expected_params(request_id)

        responses = {
            "detail": self.client.get(f"/operations/{identifier}"),
            "list": self.client.get("/operations", params={"profile_id": "fixture"}),
            "request": self.client.get(
                "/operations", params={"profile_id": "fixture", "request_id": request_id}),
            "dead_letter": self.client.get(
                "/operations/dead-letter-queue", params={"profile_id": "fixture"}),
        }
        for label, response in responses.items():
            with self.subTest(readback=label):
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn(self.sentinel, response.text)
                if label == "detail":
                    body = response.json()
                elif label == "list":
                    body = next(row for row in response.json()["operations"]
                                if row["id"] == identifier)
                elif label == "request":
                    self.assertEqual(len(response.json()["operations"]), 1)
                    body = response.json()["operations"][0]
                else:
                    body = next(row for row in response.json()["operations"]
                                if row["id"] == identifier)
                self.assertEqual(body["params"], expected_params)
                self.assertEqual(body["public_params_sha256"],
                                 canonical_digest(expected_params))
                self.assertIsNone(body["error"])
                self.assertIsNone(body["current_step"])
                self.assertEqual(body["recovery_metadata"], {
                    "action": "RETRY", "reason_code": "NETWORK_ERROR",
                })
                self.assertIsNone(body["error_category"])

        self.assertEqual(self._rows(identifier), before)
        self.assertIn(self.sentinel, json.dumps(before["params"], sort_keys=True))
        self.assertIn(self.sentinel, json.dumps(before["error"]))
        self.assertIn(self.sentinel, json.dumps(before["recovery_metadata"], sort_keys=True))

    def test_cancel_readback_uses_the_same_structured_redaction(self):
        identifier = "structured-cancel-172"
        request_id = f"request-{identifier}"
        self._insert(identifier, state="QUEUED", attempt_count=0)
        response = self.client.post(f"/operations/{identifier}/cancel")
        self.assertEqual(response.status_code, 202, response.text)
        self.assertNotIn(self.sentinel, response.text)
        body = response.json()
        self.assertEqual(body["state"], "CANCELLED")
        self.assertEqual(body["params"], self._expected_params(request_id))
        self.assertEqual(body["public_params_sha256"],
                         canonical_digest(self._expected_params(request_id)))
        self.assertIsNone(body["error"])
        self.assertEqual(body["current_step"], "FINALIZING")
        self.assertEqual(body["recovery_metadata"], {"action": "NONE"})

    def test_progress_audit_does_not_copy_unvalidated_legacy_recovery_metadata(self):
        identifier = "legacy-audit-172"
        self._insert(identifier, state="QUEUED", attempt_count=0)
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.update().where(
                m.operations.c.id == identifier).values(
                    recovery_metadata={"action": "RETRY", "reason_code": self.sentinel}))
        before = self._rows(identifier)
        response = self.client.get(f"/operations/{identifier}")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.sentinel, response.text)
        record_operation_progress(self.store, identifier, current_step="PREPARING", progress=1)
        with self.store.engine.connect() as connection:
            audit = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == identifier,
                m.audit.c.action == "OPERATION_PROGRESS_UPDATED")).scalar_one()
        self.assertNotIn(self.sentinel, json.dumps(audit))
        self.assertEqual(audit["recovery_summary"], "RETRY")
        self.assertEqual(self._rows(identifier)["recovery_metadata"], before["recovery_metadata"])

    def test_progress_audit_preserves_safe_existing_recovery_summary_when_omitted(self):
        identifier = "safe-audit-omitted-recovery-172"
        self._insert(identifier, state="QUEUED", attempt_count=0)
        safe_metadata = {"action": "RETRY", "reason_code": "NETWORK_ERROR"}
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.update().where(
                m.operations.c.id == identifier).values(recovery_metadata=safe_metadata))

        record_operation_progress(self.store, identifier, current_step="PREPARING", progress=1)

        with self.store.engine.connect() as connection:
            audit = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == identifier,
                m.audit.c.action == "OPERATION_PROGRESS_UPDATED")).scalar_one()
        self.assertEqual(audit["recovery_summary"], "RETRY: NETWORK_ERROR")
        self.assertEqual(self._rows(identifier)["recovery_metadata"], safe_metadata)

    def test_synthetic_sensitive_employment_data_is_omitted_from_public_responses(self):
        contact = "SYNTHETIC CONTACT 172 jane.roe@example.test +1 555 0100"
        resume_content = "SYNTHETIC RESUME CONTENT 172: twelve years of synthetic delivery"
        employment_history = "SYNTHETIC EMPLOYMENT HISTORY 172: Example Corp, Principal Engineer"
        application_answers = "SYNTHETIC APPLICATION ANSWER 172: I confirm synthetic authorization"
        session_data = "SYNTHETIC SESSION DATA 172: cookie=opaque-session-value; token=private"
        sensitive = (contact, resume_content, employment_history, application_answers, session_data)

        safe_priority = {
            "policy": "fresh-preparation-v1",
            "tier": 1,
            "queue_priority": "HIGH",
            "match_score": 88.5,
            "freshness_band": "FRESH",
            "enqueued_at": "2026-12-27T00:00:00Z",
            "timestamp_source": "attributes.reported_posted_at",
            "timestamp_kind": "POSTED",
            "timestamp_state": "KNOWN",
        }
        safe_binding = {
            "version": 1,
            "digest": "a" * 64,
            "db_scope_digest": "b" * 64,
        }
        safe_metadata = {
            "action": "RETRY",
            "reason_code": "NETWORK_ERROR",
            "error_category": "NETWORK_ERROR",
            "retry_after_seconds": 30,
            "retryable": True,
        }

        def sensitive_params(request_id):
            return {
                "request_id": request_id,
                "source_id": "source-172",
                "profile_version": "v1",
                "profile_ids": ["fixture"],
                "preparation_priority": {
                    **safe_priority,
                    "profile_version": contact,
                    "job_fingerprint": resume_content,
                    "reported_posted_at_raw": employment_history,
                },
                "collection_contract": {
                    "expected_count": 2,
                    "tail_key": contact,
                    "expected_tail": application_answers,
                    "required_item_fields": [resume_content, employment_history],
                },
                "browser_admission_binding": {
                    **safe_binding,
                    "private_note": session_data,
                },
                "campaign_snapshot": {
                    "id": "campaign-172",
                    "name": "Synthetic campaign",
                    "criteria": {
                        "include_titles": ["Synthetic Engineer"],
                        "private_criteria_note": contact,
                    },
                    "source_ids": ["source-172"],
                    "updated_at": "2026-12-27T00:00:00Z",
                    "private_snapshot_note": resume_content,
                },
                "contact": contact,
                "resume_content": resume_content,
                "employment_history": employment_history,
                "application_answers": [application_answers],
                "session": {"cookies": session_data},
                "resume_result": {"resume": resume_content, "history": employment_history},
                "input_snapshot": {
                    "contact": contact,
                    "answers": application_answers,
                    "session": session_data,
                },
                "application_context": {"contact": contact, "answers": application_answers},
                "api_token": session_data,
            }

        def sensitive_metadata():
            return {
                **safe_metadata,
                "next_step": contact,
                "manual_auth_owner": {
                    "contact": contact,
                    "session": session_data,
                    "resume": resume_content,
                    "history": employment_history,
                    "answers": application_answers,
                },
                "private_note": application_answers,
                "employment_history": employment_history,
            }

        def insert_row(identifier, *, state, request_id, progress):
            with self.store.engine.begin() as connection:
                connection.execute(m.operations.insert().values(
                    id=identifier, kind="DISCOVER", entity_id="fixture",
                    params=sensitive_params(request_id), state=state,
                    error=" ".join(sensitive), current_step=" ".join(sensitive),
                    updated_at="2026-12-27T00:00:00Z", attempt_count=1,
                    progress=progress, started_at="2026-12-27T00:00:00Z",
                    completed_at="2026-12-27T00:00:00Z" if state == "DEAD_LETTERED" else None,
                    dead_lettered_at="2026-12-27T00:00:00Z"
                    if state == "DEAD_LETTERED" else None,
                    retry_count=0, recovery_metadata=sensitive_metadata(),
                    cancel_requested=False,
                ))

        dead_letter_id = "employment-dead-letter-172"
        cancel_id = "employment-cancel-172"
        audit_id = "employment-audit-172"
        insert_row(dead_letter_id, state="DEAD_LETTERED",
                   request_id="employment-request-172", progress=100)
        insert_row(cancel_id, state="QUEUED",
                   request_id="employment-cancel-request-172", progress=0)
        insert_row(audit_id, state="QUEUED",
                   request_id="employment-audit-request-172", progress=0)
        before = {identifier: self._rows(identifier)
                  for identifier in (dead_letter_id, cancel_id, audit_id)}

        expected_params = {
            "request_id": "employment-request-172",
            "source_id": "source-172",
            "profile_version": "v1",
            "profile_ids": ["fixture"],
            "preparation_priority": safe_priority,
            "collection_contract": {"expected_count": 2},
            "browser_admission_binding": safe_binding,
            "campaign_snapshot": {
                "id": "campaign-172",
                "name": "Synthetic campaign",
                "criteria": {"include_titles": ["Synthetic Engineer"]},
                "source_ids": ["source-172"],
                "updated_at": "2026-12-27T00:00:00Z",
            },
        }
        responses = {
            "detail": self.client.get(f"/operations/{dead_letter_id}"),
            "list": self.client.get("/operations", params={"profile_id": "fixture"}),
            "request": self.client.get(
                "/operations", params={"profile_id": "fixture",
                                       "request_id": "employment-request-172"}),
            "dead_letter": self.client.get(
                "/operations/dead-letter-queue", params={"profile_id": "fixture"}),
            "cancel": self.client.post(f"/operations/{cancel_id}/cancel"),
            "progress": self.client.get("/profiles/fixture/operations/progress"),
            "progress_detail": self.client.get(
                f"/profiles/fixture/operations/{dead_letter_id}/progress"),
        }
        for label, response in responses.items():
            with self.subTest(readback=label):
                self.assertEqual(response.status_code, 202 if label == "cancel" else 200,
                                 response.text)
                for value in sensitive:
                    self.assertNotIn(value, response.text)
        for label in ("detail", "list", "request", "dead_letter"):
            response = responses[label]
            if label == "detail":
                body = response.json()
            elif label == "request":
                self.assertEqual(len(response.json()["operations"]), 1)
                body = response.json()["operations"][0]
            else:
                body = next(row for row in response.json()["operations"]
                            if row["id"] == dead_letter_id)
            with self.subTest(projection=label):
                self.assertEqual(body["params"], expected_params)
                self.assertEqual(body["public_params_sha256"],
                                 canonical_digest(expected_params))
                self.assertEqual(body["recovery_metadata"], safe_metadata)
                self.assertIsNone(body["error"])
                self.assertIsNone(body["current_step"])
        self.assertEqual(responses["cancel"].json()["state"], "CANCELLED")
        self.assertEqual(responses["cancel"].json()["recovery_metadata"], {"action": "NONE"})

        # A newly supplied code-shaped private reason is accepted for durable
        # storage but must not become the public progress audit summary.
        private_reason = "SYNTHETIC_PRIVATE_EMPLOYMENT_REASON_172"
        record_operation_progress(
            self.store, audit_id, current_step="PREPARING", progress=1,
            recovery_metadata={"action": "RETRY", "reason_code": private_reason},
        )
        with self.store.engine.connect() as connection:
            audit = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == audit_id,
                m.audit.c.action == "OPERATION_PROGRESS_UPDATED")).scalar_one()
        self.assertEqual(audit["recovery_summary"], "RETRY")
        self.assertNotIn(private_reason, json.dumps(audit))
        public_audit = self.client.get(f"/operations/{audit_id}")
        self.assertEqual(public_audit.status_code, 200, public_audit.text)
        self.assertNotIn(private_reason, public_audit.text)
        self.assertEqual(public_audit.json()["recovery_metadata"], {"action": "RETRY"})
        self.assertEqual(self._rows(audit_id)["recovery_metadata"]["reason_code"],
                         private_reason)
        self.assertEqual(self._rows(audit_id)["params"], before[audit_id]["params"])
        self.assertEqual(self._rows(cancel_id)["params"], before[cancel_id]["params"])
        self.assertEqual(self._rows(dead_letter_id), before[dead_letter_id])

    def test_recovery_metadata_projection_only_emits_validated_public_fields(self):
        valid = {
            "action": "RETRY",
            "reason_code": "SOURCE_HTTP_503",
            "error_category": "NETWORK_ERROR",
            "retry_after_seconds": 30,
            "retryable": True,
        }
        self.assertEqual(operation_public_record({"recovery_metadata": valid})[
            "recovery_metadata"], valid)
        invalid = (
            {"action": "retry"},
            {"action": {"private": self.sentinel}},
            {"reason_code": self.sentinel},
            {"reason_code": "SYNTHETIC LOWER reason"},
            {"error_category": self.sentinel},
            {"retry_after_seconds": True},
            {"retry_after_seconds": -1},
            {"retry_after_seconds": 86401},
            {"retryable": 1},
            {"retryable": "true"},
            {"next_step": self.sentinel},
            {"manual_auth_owner": self.sentinel},
            {"private_note": self.sentinel},
        )
        for metadata in invalid:
            with self.subTest(metadata=metadata):
                result = operation_public_record({"recovery_metadata": metadata})
                self.assertNotIn(self.sentinel, str(result))
                self.assertNotIn("next_step", result["recovery_metadata"])
                self.assertNotIn("manual_auth_owner", result["recovery_metadata"])
                self.assertNotIn("private_note", result["recovery_metadata"])

    def test_token_shaped_private_error_is_redacted_but_known_codes_are_preserved(self):
        identifier = "token-shaped-error-172"
        request_id = f"request-{identifier}"
        self._insert(identifier)
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.update().where(
                m.operations.c.id == identifier).values(error=self.sentinel))
        before = self._rows(identifier)
        responses = {
            "detail": self.client.get(f"/operations/{identifier}"),
            "list": self.client.get("/operations", params={"profile_id": "fixture"}),
            "request": self.client.get(
                "/operations", params={"profile_id": "fixture", "request_id": request_id}),
            "dead_letter": self.client.get(
                "/operations/dead-letter-queue", params={"profile_id": "fixture"}),
        }
        for label, response in responses.items():
            with self.subTest(readback=label):
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn(self.sentinel, response.text)
                if label == "detail":
                    body = response.json()
                elif label == "request":
                    self.assertEqual(len(response.json()["operations"]), 1)
                    body = response.json()["operations"][0]
                else:
                    body = next(row for row in response.json()["operations"]
                                if row["id"] == identifier)
                self.assertIsNone(body["error"])
                self.assertIsNone(body["error_category"])
        self.assertEqual(self._rows(identifier), before)
        for code in (
            "NETWORK_ERROR", "RETRY_LIMIT", "RuntimeError", "ValueError",
            "SOURCE_HTTP_503", "SourceCollectionBoundaryError",
            "SAVED_SEARCH_PAUSED", "BROWSER_RELEASE_UNCONFIRMED",
        ):
            with self.subTest(code=code):
                with self.store.engine.begin() as connection:
                    connection.execute(m.operations.update().where(
                        m.operations.c.id == identifier).values(error=code))
                response = self.client.get(f"/operations/{identifier}")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["error"], code)
                self.assertEqual(response.json()["error_category"],
                                 operation_error_category(code))

    def test_worker_produced_safe_operation_errors_are_preserved_across_readbacks(self):
        from services.applications.upload_integrity import UploadIntegrityError
        from workers.tasks import _classify_unexpected_failure

        self.assertEqual(
            _classify_unexpected_failure(UploadIntegrityError("UPLOAD_CONTENT_CHANGED")),
            "UploadIntegrityError",
        )
        self.assertEqual(operation_error_category("UploadIntegrityError"), "UPLOAD_FAILED")
        identifier = "worker-safe-errors-172"
        request_id = f"request-{identifier}"
        self._insert(identifier)
        safe_codes = (
            "BOOTSTRAP_RATE_BUDGET_INCOMPATIBLE",
            "HTTP_STATUS_BLOCKED",
            "COMPANY_CAREERS_LINK_UNPROVEN",
            "UploadIntegrityError",
        )
        for code in safe_codes:
            with self.subTest(code=code):
                with self.store.engine.begin() as connection:
                    connection.execute(m.operations.update().where(
                        m.operations.c.id == identifier).values(error=code))
                before = self._rows(identifier)
                responses = {
                    "detail": self.client.get(f"/operations/{identifier}"),
                    "list": self.client.get("/operations", params={"profile_id": "fixture"}),
                    "request": self.client.get(
                        "/operations", params={"profile_id": "fixture", "request_id": request_id}),
                    "dead_letter": self.client.get(
                        "/operations/dead-letter-queue", params={"profile_id": "fixture"}),
                }
                for label, response in responses.items():
                    with self.subTest(readback=label):
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertNotIn(self.sentinel, response.text)
                        if label == "detail":
                            body = response.json()
                        elif label == "request":
                            self.assertEqual(len(response.json()["operations"]), 1)
                            body = response.json()["operations"][0]
                        else:
                            body = next(row for row in response.json()["operations"]
                                        if row["id"] == identifier)
                        self.assertEqual(body["error"], code)
                        self.assertEqual(body["error_category"], operation_error_category(code))
                self.assertEqual(self._rows(identifier), before)

    def test_unknown_and_extended_operation_error_codes_are_refused(self):
        for value in (
            "SYNTHETIC_PRIVATE_ERROR_172",
            "NOT_A_PUBLIC_OPERATION_ERROR",
            "BOOTSTRAP_RATE_BUDGET_INCOMPATIBLE_EXTRA",
            "HTTP_STATUS_BLOCKED_PRIVATE",
            "COMPANY_CAREERS_LINK_UNPROVEN_NOTE",
            "UploadIntegrityError_EXTRA",
            "UploadIntegrityError_PRIVATE",
            "uploadintegrityerror",
            "Http_Status_Blocked",
            "PRIVATE_OP_ERROR_WITH_TOKEN_abc123",
            None, 17, ["HTTP_STATUS_BLOCKED"],
        ):
            with self.subTest(value=value):
                projection = operation_public_record({"error": value})
                self.assertIsNone(projection["error"])
                self.assertIsNone(projection["error_category"])
        identifier = "worker-unknown-error-172"
        self._insert(identifier)
        for value in (
            "SYNTHETIC_PRIVATE_ERROR_172",
            "BOOTSTRAP_RATE_BUDGET_INCOMPATIBLE_EXTRA",
            "HTTP_STATUS_BLOCKED_PRIVATE",
            "UploadIntegrityError_EXTRA",
            "uploadintegrityerror",
        ):
            with self.subTest(readback_value=value):
                with self.store.engine.begin() as connection:
                    connection.execute(m.operations.update().where(
                        m.operations.c.id == identifier).values(error=value))
                detail = self.client.get(f"/operations/{identifier}")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertNotIn(self.sentinel, detail.text)
                self.assertIsNone(detail.json()["error"])
                self.assertIsNone(detail.json()["error_category"])

    def test_campaign_snapshot_keeps_only_allowlisted_definition_fields(self):
        configuration = {
            "schema_version": 1,
            "configuration_version": "sha256:" + "a" * 64,
            "document_policy": {
                "mode": "APPROVED_PROFILE_ONLY", "require_user_review": True,
                "private_policy_note": f"{self.sentinel}_POLICY",
            },
            "automation_policy": {
                "allow_scheduled_discovery": True, "require_user_review": True,
                "external_submission_enabled": False,
                "private_automation_note": f"{self.sentinel}_AUTOMATION",
            },
            "limits": {"hourly": 1, "daily": 2, "company": None,
                       "private_limit_note": f"{self.sentinel}_LIMIT"},
            "private_configuration_note": f"{self.sentinel}_CONFIGURATION",
        }
        criteria = {
            "include_titles": ["Synthetic Engineer"],
            "exclude_titles": ["Synthetic Intern"],
            "required_keywords": ["python"],
            "technology_aliases": {"python": ["py", "python3"]},
            "remote": "ANY",
            "countries": ["US"],
            "remote_residence_state": "OH",
            "salary_min": 100000.0,
            "salary_max": 200000.0,
            "max_travel_percent": 25.0,
            "scheduler": {
                "enabled": True, "interval_seconds": 300,
                "window": {"time_zone": "UTC", "start_local": "09:00", "end_local": "17:00",
                           "private_window_note": f"{self.sentinel}_WINDOW"},
                "private_scheduler_note": f"{self.sentinel}_SCHEDULER",
            },
            "job_filters": {
                "q": "Synthetic query", "remote_type": "REMOTE",
                "provider": "mock-ats", "sort": "score", "title": "Engineer",
                "private_filter_note": f"{self.sentinel}_FILTER",
            },
            "campaign_configuration": configuration,
            "private_criteria_note": f"{self.sentinel}_CRITERIA",
        }
        snapshot = {
            "id": "campaign-172",
            "name": "Synthetic campaign",
            "criteria": criteria,
            "source_ids": ["source-172"],
            "updated_at": "2026-12-27T00:00:00Z",
            "private_snapshot_note": f"{self.sentinel}_SNAPSHOT",
        }
        public_configuration = {
            "schema_version": 1,
            "configuration_version": "sha256:" + "a" * 64,
            "document_policy": {"mode": "APPROVED_PROFILE_ONLY", "require_user_review": True},
            "automation_policy": {
                "allow_scheduled_discovery": True, "require_user_review": True,
                "external_submission_enabled": False,
            },
            "limits": {"hourly": 1, "daily": 2, "company": None},
        }
        expected_snapshot = {
            "id": "campaign-172",
            "name": "Synthetic campaign",
            "criteria": {
                "include_titles": ["Synthetic Engineer"],
                "exclude_titles": ["Synthetic Intern"],
                "required_keywords": ["python"],
                "technology_aliases": {"python": ["py", "python3"]},
                "remote": "ANY",
                "countries": ["US"],
                "remote_residence_state": "OH",
                "salary_min": 100000.0,
                "salary_max": 200000.0,
                "max_travel_percent": 25.0,
                "scheduler": {
                    "enabled": True, "interval_seconds": 300,
                    "window": {"time_zone": "UTC", "start_local": "09:00",
                               "end_local": "17:00"},
                },
                "job_filters": {
                    "q": "Synthetic query", "remote_type": "REMOTE",
                    "provider": "mock-ats", "sort": "score", "title": "Engineer",
                },
                "campaign_configuration": public_configuration,
            },
            "source_ids": ["source-172"],
            "updated_at": "2026-12-27T00:00:00Z",
        }
        before = deepcopy(snapshot)
        result = operation_public_record({"params": {"campaign_snapshot": snapshot}})
        self.assertEqual(result["params"]["campaign_snapshot"], expected_snapshot)
        self.assertEqual(result["public_params_sha256"], canonical_digest(result["params"]))
        self.assertNotIn(self.sentinel, json.dumps(result, sort_keys=True))
        self.assertEqual(snapshot, before)

    def test_invalid_tier_is_independent_on_ordinary_and_progress_readback(self):
        identifier = "priority-tier-172"
        self._insert(identifier, kind="PREPARE", state="QUEUED", attempt_count=0)
        valid = self._params("request-priority-tier-172")["preparation_priority"]
        for label, invalid in (("bool", True), ("negative", -1), ("high", 6),
                               ("text", self.sentinel), ("nested", {"private": self.sentinel})):
            with self.subTest(case=label):
                params = {"request_id": "request-priority-tier-172",
                          "preparation_priority": {**valid, "tier": invalid}}
                with self.store.engine.begin() as connection:
                    connection.execute(m.operations.update().where(
                        m.operations.c.id == identifier).values(params=params))
                before = self._rows(identifier)
                for path in (f"/operations/{identifier}", "/operations?profile_id=fixture"):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertNotIn(self.sentinel, response.text)
                    body = response.json()
                    if "operations" in body:
                        body = next(row for row in body["operations"] if row["id"] == identifier)
                    priority = body["params"]["preparation_priority"]
                    self.assertNotIn("tier", priority)
                    self.assertEqual(priority["queue_priority"], valid["queue_priority"])
                    self.assertEqual(priority["enqueued_at"], valid["enqueued_at"])
                    self.assertEqual(body["public_params_sha256"], canonical_digest(body["params"]))
                for path in ("/profiles/fixture/operations/progress",
                             f"/profiles/fixture/operations/{identifier}/progress"):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertNotIn(self.sentinel, response.text)
                    body = response.json()
                    if "operations" in body:
                        body = next(row for row in body["operations"]
                                    if row["operation_id"] == identifier)
                    self.assertNotIn("preparation_priority", body)
                self.assertEqual(self._rows(identifier), before)

    def test_remaining_priority_fields_are_validated_on_ordinary_readback(self):
        identifier = "priority-remaining-172"
        self._insert(identifier, kind="PREPARE", state="QUEUED", attempt_count=0)
        valid = self._params("request-priority-remaining-172")["preparation_priority"]
        cases = [(field, self.sentinel) for field in (
            "policy", "match_score", "freshness_band", "timestamp_source",
            "timestamp_kind", "timestamp_state")]
        cases += [("match_score", value) for value in (True, -1, 101, 10**400)]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                params = {"preparation_priority": {**valid, field: value}}
                with self.store.engine.begin() as connection:
                    connection.execute(m.operations.update().where(
                        m.operations.c.id == identifier).values(params=params))
                for path in (f"/operations/{identifier}", "/operations?profile_id=fixture"):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertNotIn(self.sentinel, response.text)
                    body = response.json()
                    if "operations" in body:
                        body = next(row for row in body["operations"] if row["id"] == identifier)
                    self.assertNotIn(field, body["params"]["preparation_priority"])
                    self.assertEqual(body["public_params_sha256"], canonical_digest(body["params"]))
                self.assertEqual(self._rows(identifier)["params"], params)

    def test_priority_scalars_are_validated_on_ordinary_and_progress_readback(self):
        identifier = "priority-scalars-172"
        self._insert(identifier, kind="PREPARE", state="QUEUED", attempt_count=0)
        valid = self._params("request-priority-scalars-172")["preparation_priority"]
        # Older snapshots legitimately omit date provenance.
        legacy = {key: value for key, value in valid.items()
                  if key in {"policy", "tier", "queue_priority", "match_score",
                             "freshness_band", "enqueued_at"}}
        cases = [
            ("legacy_utc", {}, True, True),
            ("offset", {"enqueued_at": "2026-12-27T01:00:00+01:00"}, True, True),
            ("bad_queue", {"queue_priority": self.sentinel}, False, True),
            ("nested_queue", {"queue_priority": {"private": self.sentinel}}, False, True),
            ("list_queue", {"queue_priority": ["HIGH"]}, False, True),
            ("bad_time", {"enqueued_at": self.sentinel}, True, False),
            ("naive_time", {"enqueued_at": "2026-12-27T00:00:00"}, True, False),
            ("date_only", {"enqueued_at": "2026-12-27"}, True, False),
            ("bad_offset", {"enqueued_at": "2026-12-27T00:00:00+24:00"}, True, False),
            ("overflow", {"enqueued_at": "0001-01-01T00:00:00+01:00"}, True, False),
            ("nested_time", {"enqueued_at": {"private": self.sentinel}}, True, False),
        ]
        for label, changes, queue_valid, time_valid in cases:
            with self.subTest(case=label):
                params = {"request_id": "request-priority-scalars-172",
                          "preparation_priority": {**legacy, **changes}}
                with self.store.engine.begin() as connection:
                    connection.execute(m.operations.update().where(
                        m.operations.c.id == identifier).values(params=params))
                for path in (f"/operations/{identifier}",
                             "/operations?profile_id=fixture"):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertNotIn(self.sentinel, response.text)
                    body = response.json()
                    if "operations" in body:
                        body = next(row for row in body["operations"] if row["id"] == identifier)
                    priority = body["params"]["preparation_priority"]
                    self.assertEqual(body["public_params_sha256"], canonical_digest(body["params"]))
                    self.assertEqual("queue_priority" in priority, queue_valid)
                    self.assertEqual("enqueued_at" in priority, time_valid)
                    self.assertEqual(priority["tier"], legacy["tier"])
                    self.assertEqual(priority["policy"], legacy["policy"])
                    self.assertEqual(priority["match_score"], legacy["match_score"])
                    self.assertEqual(priority["freshness_band"], legacy["freshness_band"])
                    for field in ("timestamp_source", "timestamp_kind", "timestamp_state"):
                        self.assertNotIn(field, priority)
                    if queue_valid:
                        self.assertEqual(priority["queue_priority"], params["preparation_priority"]["queue_priority"])
                    if time_valid:
                        self.assertEqual(priority["enqueued_at"], params["preparation_priority"]["enqueued_at"])
                response = self.client.get(f"/profiles/fixture/operations/{identifier}/progress")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn(self.sentinel, response.text)
                self.assertEqual("preparation_priority" in response.json(), queue_valid and time_valid)
                if queue_valid and time_valid:
                    projected = response.json()["preparation_priority"]
                    self.assertEqual(projected["tier"], legacy["tier"])
                    self.assertEqual(projected["queue_priority"], params["preparation_priority"]["queue_priority"])
                    self.assertEqual(projected["enqueued_at"], params["preparation_priority"]["enqueued_at"])
                    for field in ("timestamp_source", "timestamp_kind", "timestamp_state"):
                        self.assertEqual(projected[field], "UNKNOWN")
                    self.assertEqual(projected["basis"], "APPROVED_SKILL_EVIDENCE_AND_UNKNOWN_RECENCY")
                self.assertEqual(self._rows(identifier)["params"], params)

    def test_nested_private_param_error_and_recovery_values_are_omitted_across_readbacks(self):
        sentinel = self.sentinel
        contact = "SYNTHETIC CONTACT NESTED 172 jane.roe@example.test +1 555 0100"
        resume_content = "SYNTHETIC RESUME NESTED 172: twelve years of delivery"
        employment_history = "SYNTHETIC EMPLOYMENT NESTED 172: Example Corp"
        application_answers = "SYNTHETIC ANSWER NESTED 172: synthetic authorization"
        session_data = "SYNTHETIC SESSION NESTED 172: cookie=opaque; token=private"
        sensitive = (contact, resume_content, employment_history,
                     application_answers, session_data)
        safe_priority = {
            "policy": "fresh-preparation-v1",
            "tier": 1,
            "queue_priority": "HIGH",
            "match_score": 88.5,
            "freshness_band": "FRESH",
            "enqueued_at": "2026-12-27T00:00:00Z",
            "timestamp_source": "attributes.reported_posted_at",
            "timestamp_kind": "POSTED",
            "timestamp_state": "KNOWN",
        }
        safe_binding = {
            "version": 1,
            "digest": "a" * 64,
            "db_scope_digest": "b" * 64,
        }
        expected_snapshot = {
            "id": "campaign-172",
            "name": "Synthetic nested campaign",
            "criteria": {
                "include_titles": ["Synthetic Engineer"],
                "scheduler": {
                    "window": {"time_zone": "UTC", "end_local": "17:00"},
                },
                "job_filters": {"remote_type": "REMOTE"},
                "technology_aliases": {"python": ["py"]},
                "campaign_configuration": {
                    "document_policy": {},
                    "automation_policy": {"require_user_review": True},
                    "limits": {},
                },
            },
            "source_ids": ["source-172"],
        }
        params = {
            "request_id": "request-nested-private-172",
            "source_id": contact,
            "profile_id": {"private": contact},
            "profile_ids": ["fixture", {"private": resume_content}, contact,
                            [employment_history], sentinel],
            "job_id": [resume_content],
            "route_id": [contact],
            "route_mode": employment_history,
            "provider": sentinel,
            "tenant": contact,
            "source_language": contact,
            "document_language": {"private": contact},
            "cover_letter_style": [sentinel, {"private": session_data}],
            "cover_letter_length": application_answers,
            "context": application_answers,
            "trigger_reason": application_answers,
            "fetch_mode": application_answers,
            "dispatch_priority": application_answers,
            "execution_mode": application_answers,
            "scheduler": session_data,
            "method": application_answers,
            "manual": {"private": True},
            "tailor_resume": [True],
            "submit": {"private": False},
            "application_channel_fanout": [True],
            "include_resume_contact": {"private": True},
            "rescore_only": "true",
            "max_pages": [2],
            "parent_max_pages": {"private": 2},
            "aggregator_bootstrap_version": "2",
            "monitoring_revision": True,
            "expected_role_lens_version": {"private": 1},
            "target_version": [1],
            "profile_version": sentinel,
            "expected_profile_version": {"private": contact},
            "target_profile_version": contact,
            "campaign_configuration_version": contact,
            "active_intent_key": sentinel,
            "admission_digest": contact,
            "db_scope_digest": [contact],
            "expected_job_fingerprint": contact,
            "cover_letter_story_job_fingerprint": [resume_content],
            "resume_story_job_fingerprint": {"private": resume_content},
            "input_fingerprint": contact,
            "fingerprint": sentinel,
            "snapshot_digest": session_data,
            "resume_sha256": contact,
            "target_sha256": sentinel,
            "upload_sha256": [contact],
            "admitted_at": contact,
            "queued_at": "2026-12-27T00:00:00",
            "scheduled_for": {"private": session_data},
            "tailor_fact_ids": ["python", {"private": employment_history},
                                contact, sentinel],
            "resume_story_ids": [{"private": session_data}, sentinel],
            "cover_letter_story_ids": [session_data, {"private": contact}],
            "application_channel_route_ids": ["route-1", {"private": session_data}, sentinel],
            "search_profile_id": contact,
            "application_id": [contact],
            "campaign_id": {"private": contact},
            "ai_evaluation_run_id": sentinel,
            "monitoring_source_id": contact,
            "parent_operation_id": [contact],
            "resume_id": sentinel,
            "retry_of": contact,
            "tailored_document_id": {"private": contact},
            "trigger_job_id": [contact],
            "upload_id": sentinel,
            "base_revision_id": contact,
            "preparation_priority": {
                **safe_priority,
                "profile_version": contact,
                "job_fingerprint": resume_content,
                "reported_posted_at_raw": employment_history,
                "private_note": session_data,
            },
            "collection_contract": {
                "expected_count": 2,
                "tail_key": contact,
                "expected_tail": application_answers,
                "required_item_fields": [resume_content, employment_history],
                "private_note": {"private": session_data},
            },
            "browser_admission_binding": {
                **safe_binding,
                "private_note": session_data,
                "private_binding": {"private": contact},
            },
            "campaign_snapshot": {
                "id": "campaign-172",
                "name": "Synthetic nested campaign",
                "criteria": {
                    "include_titles": ["Synthetic Engineer", {"private": contact}, [resume_content]],
                    "remote": [application_answers],
                    "salary_min": {"private": 100},
                    "salary_max": [200],
                    "salary_period": [employment_history],
                    "salary_known_only": [True],
                    "date_window": contact,
                    "date_start": contact,
                    "remote_residence_state": contact,
                    "scheduler": {
                        "enabled": "yes",
                        "interval_seconds": True,
                        "window": {
                            "time_zone": "UTC",
                            "start_local": contact,
                            "end_local": "17:00",
                            "private_window_note": contact,
                        },
                        "private_scheduler_note": resume_content,
                    },
                    "job_filters": {
                        "q": [application_answers],
                        "remote_type": "REMOTE",
                        "provider": {"private": contact},
                        "sort": employment_history,
                        "private_filter_note": resume_content,
                    },
                    "technology_aliases": {
                        "python": ["py", {"private": session_data}, [contact]],
                    },
                    "campaign_configuration": {
                        "schema_version": True,
                        "configuration_version": contact,
                        "document_policy": {
                            "mode": contact,
                            "require_user_review": [True],
                            "private_policy_note": session_data,
                        },
                        "automation_policy": {
                            "allow_scheduled_discovery": "yes",
                            "require_user_review": True,
                            "external_submission_enabled": [False],
                        },
                        "limits": {
                            "hourly": [1],
                            "daily": True,
                            "company": {"private": 1},
                        },
                        "private_configuration_note": contact,
                    },
                    "private_criteria_note": contact,
                },
                "source_ids": ["source-172", {"private": contact},
                               [resume_content], contact, sentinel],
                "updated_at": contact,
                "private_snapshot_note": session_data,
            },
        }
        expected_params = {
            "request_id": "request-nested-private-172",
            "profile_ids": ["fixture"],
            "cover_letter_style": [],
            "resume_story_ids": [],
            "cover_letter_story_ids": [],
            "tailor_fact_ids": ["python"],
            "application_channel_route_ids": ["route-1"],
            "preparation_priority": safe_priority,
            "collection_contract": {"expected_count": 2},
            "browser_admission_binding": safe_binding,
            "campaign_snapshot": expected_snapshot,
        }
        identifier = "nested-private-operation-172"
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=identifier, kind="DISCOVER", entity_id="fixture",
                params=params, state="DEAD_LETTERED",
                error=json.dumps({"private": contact, "nested": [resume_content]}),
                current_step=sentinel,
                updated_at="2026-12-27T00:00:00Z", attempt_count=1,
                progress=100, started_at="2026-12-27T00:00:00Z",
                completed_at="2026-12-27T00:00:00Z",
                dead_lettered_at="2026-12-27T00:00:00Z",
                retry_count=0,
                recovery_metadata={
                    "action": {"private": contact},
                    "reason_code": [resume_content],
                    "error_category": {"nested": {"private": employment_history}},
                    "retry_after_seconds": {"private": 30},
                    "retryable": [True],
                    "next_step": {"private": application_answers},
                    "manual_auth_owner": {"contact": contact, "session": session_data},
                    "private_note": session_data,
                },
                cancel_requested=False,
            ))
        before = self._rows(identifier)
        responses = {
            "detail": self.client.get(f"/operations/{identifier}"),
            "list": self.client.get("/operations", params={"profile_id": "fixture"}),
            "request": self.client.get(
                "/operations", params={"profile_id": "fixture",
                                       "request_id": "request-nested-private-172"}),
            "dead_letter": self.client.get(
                "/operations/dead-letter-queue", params={"profile_id": "fixture"}),
            "progress": self.client.get("/profiles/fixture/operations/progress"),
            "progress_detail": self.client.get(
                f"/profiles/fixture/operations/{identifier}/progress"),
        }
        for label, response in responses.items():
            with self.subTest(readback=label):
                self.assertEqual(response.status_code, 200, response.text)
                for value in (*sensitive, sentinel):
                    self.assertNotIn(value, response.text)
        for label in ("detail", "list", "request", "dead_letter"):
            response = responses[label]
            if label == "detail":
                body = response.json()
            elif label == "request":
                self.assertEqual(len(response.json()["operations"]), 1)
                body = response.json()["operations"][0]
            else:
                body = next(row for row in response.json()["operations"]
                            if row["id"] == identifier)
            with self.subTest(projection=label):
                self.assertEqual(body["params"], expected_params)
                self.assertEqual(body["public_params_sha256"],
                                 canonical_digest(expected_params))
                self.assertIsNone(body["error"])
                self.assertIsNone(body["error_category"])
                self.assertIsNone(body["current_step"])
                self.assertEqual(body["recovery_metadata"], {})
        for label in ("progress", "progress_detail"):
            response = responses[label]
            body = response.json()
            if label == "progress":
                body = next(row for row in body["operations"]
                            if row["operation_id"] == identifier)
            with self.subTest(progress=label):
                self.assertIsNone(body["current_step"])
                self.assertIsNone(body["error_category"])
                self.assertEqual(body["recovery_summary"], "")
                self.assertNotIn("params", body)
                self.assertNotIn("error", body)
                self.assertNotIn("recovery_metadata", body)
        self.assertEqual(self._rows(identifier), before)
        self.assertIn(sentinel, json.dumps(before["params"], sort_keys=True))
        self.assertIn(contact, before["error"])
        self.assertIn(contact, json.dumps(before["recovery_metadata"], sort_keys=True))
        self.assertEqual(before["current_step"], sentinel)

        for nested in (
            {"private": sentinel},
            [sentinel],
            [[sentinel]],
            {"nested": [{"private": sentinel}]},
        ):
            with self.subTest(direct_nested=type(nested).__name__):
                projection = operation_public_record({
                    "error": nested,
                    "current_step": sentinel,
                    "recovery_metadata": {
                        key: nested for key in (
                            "action", "reason_code", "error_category",
                            "retry_after_seconds", "retryable", "next_step",
                            "manual_auth_owner")
                    },
                })
                self.assertIsNone(projection["error"])
                self.assertIsNone(projection["error_category"])
                self.assertIsNone(projection["current_step"])
                self.assertEqual(projection["recovery_metadata"], {})
                self.assertNotIn(sentinel, json.dumps(projection, sort_keys=True))
        known = operation_public_record({
            "error": "SOURCE_HTTP_503",
            "current_step": "FINALIZING",
            "recovery_metadata": {
                "action": "RETRY",
                "reason_code": "SOURCE_HTTP_503",
                "error_category": "NETWORK_ERROR",
                "retry_after_seconds": 30,
                "retryable": True,
            },
        })
        self.assertEqual(known["error"], "SOURCE_HTTP_503")
        self.assertEqual(known["current_step"], "FINALIZING")
        self.assertEqual(known["recovery_metadata"], {
            "action": "RETRY",
            "reason_code": "SOURCE_HTTP_503",
            "error_category": "NETWORK_ERROR",
            "retry_after_seconds": 30,
            "retryable": True,
        })
        self.assertEqual(known["error_category"], "NETWORK_ERROR")
        snapshot_projection = operation_public_record({"params": {"campaign_snapshot": {
            "id": contact,
            "name": {"private": contact},
            "source_ids": [contact, sentinel],
            "updated_at": contact,
        }}})
        self.assertEqual(snapshot_projection["params"], {
            "campaign_snapshot": {"source_ids": []},
        })
        self.assertNotIn(sentinel, json.dumps(snapshot_projection, sort_keys=True))

    def test_known_safe_public_operation_values_and_codes_are_preserved(self):
        params = {
            "request_id": "request-safe-172",
            "source_id": "source-172",
            "profile_id": "fixture",
            "profile_ids": ["fixture", "Fixture", "123"],
            "job_id": "b" * 64,
            "application_id": "app-172",
            "route_id": "route-172",
            "route_mode": "THIS_ROUTE",
            "search_profile_id": "selected-search",
            "campaign_id": "campaign-172",
            "campaign_configuration_version": "sha256:" + "c" * 64,
            "ai_evaluation_run_id": "run-172",
            "base_revision_id": "base-revision",
            "monitoring_source_id": "source-172",
            "parent_operation_id": "parent-op",
            "resume_id": "resume-1",
            "retry_of": "parent-op",
            "tailored_document_id": "tailored-document",
            "trigger_job_id": "job-57",
            "upload_id": "upload-a",
            "profile_version": "v1",
            "expected_profile_version": "d" * 64,
            "target_profile_version": "d" * 64,
            "role_lens_id": "systems",
            "provider": "ashby",
            "tenant": "GLOBAL:AcMe",
            "source_language": "es-MX",
            "document_language": "es",
            "cover_letter_style": "warm",
            "cover_letter_length": "DETAILED",
            "context": "CONTROLLED_FIXTURE",
            "trigger_reason": "HIGH_MATCH_JOB",
            "dispatch_priority": "HIGH",
            "fetch_mode": "PUBLIC_HTTPS",
            "execution_mode": "VERIFY",
            "scheduler": "saved-search-v1",
            "method": "FUZZY",
            "application_channel_fanout": True,
            "include_resume_contact": True,
            "manual": True,
            "rescore_only": True,
            "submit": True,
            "tailor_resume": True,
            "aggregator_bootstrap_version": 2,
            "base_version": 1,
            "comparator_version": 1,
            "expected_role_lens_version": 1,
            "extractor_version": 1,
            "max_pages": 10,
            "monitoring_revision": 4,
            "parent_attempt_count": 1,
            "parent_max_pages": 2,
            "run_contract_version": 1,
            "target_version": 1,
            "active_intent_key": "3" * 64,
            "admission_digest": "4" * 64,
            "aggregator_bootstrap_pending_sha256": "6" * 64,
            "db_scope_digest": "5" * 64,
            "expected_job_fingerprint": "e" * 64,
            "cover_letter_story_job_fingerprint": "f" * 64,
            "resume_story_job_fingerprint": "0" * 64,
            "input_fingerprint": "1" * 64,
            "fingerprint": "2" * 64,
            "snapshot_digest": "a" * 64,
            "resume_sha256": "7" * 64,
            "target_sha256": "8" * 64,
            "upload_sha256": "9" * 64,
            "admitted_at": "2026-12-27T00:00:00Z",
            "queued_at": "2026-12-27T00:00:00+00:00",
            "scheduled_for": "2026-12-27T00:00:00Z",
            "application_channel_route_ids": ["route-1", "route-2"],
            "cover_letter_story_ids": ["11111111-1111-4111-8111-111111111111"],
            "resume_story_ids": ["22222222-2222-4222-8222-222222222222"],
            "tailor_fact_ids": ["duty", "python", "sql-experience"],
            "preparation_priority": {
                "policy": "fresh-preparation-v1", "tier": 1,
                "queue_priority": "HIGH", "match_score": 88.5,
                "freshness_band": "FRESH", "enqueued_at": "2026-12-27T00:00:00Z",
                "timestamp_source": "attributes.reported_posted_at",
                "timestamp_kind": "POSTED", "timestamp_state": "KNOWN",
            },
            "collection_contract": {"expected_count": 2},
            "browser_admission_binding": {
                "version": 1, "digest": "a" * 64, "db_scope_digest": "b" * 64,
            },
            "campaign_snapshot": {
                "id": "campaign-172",
                "name": "Synthetic campaign",
                "criteria": {
                    "include_titles": ["Synthetic Engineer"],
                    "technology_aliases": {
                        "python": ["py", "python3"],
                        "Microsoft 365": ["M365", "Office 365"],
                        "AWS": ["Amazon Web Services"],
                    },
                    "remote": "ANY",
                    "countries": ["US"],
                    "remote_residence_state": "OH",
                    "salary_min": 100000.0,
                    "salary_max": 200000.0,
                    "salary_period": "YEAR",
                    "salary_known_only": True,
                    "salary_unknown_allowed": True,
                    "date_window": "LAST_7_DAYS",
                    "date_start": "2026-01-01",
                    "date_end": "2026-12-01",
                    "exclude_clearance_required": False,
                    "max_travel_percent": 25.0,
                    "radius_miles": 50.0,
                    "radius_latitude": 40.0,
                    "radius_longitude": -80.0,
                    "scheduler": {
                        "enabled": True, "interval_seconds": 300,
                        "window": {
                            "time_zone": "UTC", "start_local": "09:00",
                            "end_local": "17:00",
                        },
                    },
                    "job_filters": {
                        "q": "Synthetic query",
                        "remote_type": "REMOTE",
                        "provider": "mock-ats",
                        "sort": "score",
                        "title": "Engineer",
                        "company": "Example",
                        "location": "Remote",
                        "salary_min": "100000",
                        "salary_max": "200000",
                        "salary_period": "YEAR",
                        "salary_policy": "DEFAULT",
                        "min_match_score": "70",
                        "experience_level": "SENIOR",
                        "posted_within_days": "7",
                        "employment_type": "FULL_TIME",
                        "skill": "python",
                        "education_requirement": "DEGREE_PREFERRED",
                        "clearance_level": "NONE_STATED",
                        "ats_provider": "greenhouse",
                        "job_source_id": "source-172",
                        "application_link_status": "AVAILABLE",
                        "application_pipeline_status": "SAVED",
                        "application_capability": "FIXTURE_ONLY",
                        "include_dismissed": False,
                        "include_blacklisted": False,
                        "arrangement_basis": "STORED",
                    },
                    "campaign_configuration": {
                        "schema_version": 1,
                        "configuration_version": "sha256:" + "a" * 64,
                        "document_policy": {
                            "mode": "APPROVED_PROFILE_ONLY", "require_user_review": True,
                        },
                        "automation_policy": {
                            "allow_scheduled_discovery": True,
                            "require_user_review": True,
                            "external_submission_enabled": False,
                        },
                        "limits": {"hourly": 1, "daily": 2, "company": None},
                    },
                },
                "source_ids": ["source-172"],
                "updated_at": "2026-12-27T00:00:00Z",
            },
        }
        projection = operation_public_record({"params": params})
        self.assertEqual(projection["params"], params)
        self.assertEqual(projection["public_params_sha256"],
                         canonical_digest(params))
        for alternate in (
            {"profile_version": "v1", "cover_letter_length": "detailed"},
            {"tenant": "7/acme-company", "profile_version": 1},
            {"provider": "mock-ats", "source_language": "en"},
        ):
            with self.subTest(alternate=alternate):
                alternate_projection = operation_public_record({"params": alternate})
                self.assertEqual(alternate_projection["params"], alternate)

    def test_persisted_status_siblings_and_private_nested_params_stay_stable_after_restart(self):
        sentinel = self.sentinel
        contact = "SYNTHETIC CONTACT RESTART 172 jane.roe@example.test +1 555 0100"
        resume_content = "SYNTHETIC RESUME RESTART 172: twelve years of delivery"
        session_data = "SYNTHETIC SESSION RESTART 172: cookie=opaque; token=private"
        identifier = "restart-stability-operation-172"
        request_id = "request-restart-stability-172"
        priority = {
            "policy": "fresh-preparation-v1",
            "tier": 1,
            "queue_priority": "HIGH",
            "match_score": 88.5,
            "freshness_band": "FRESH",
            "enqueued_at": "2026-12-27T00:00:00Z",
            "timestamp_source": "attributes.reported_posted_at",
            "timestamp_kind": "POSTED",
            "timestamp_state": "KNOWN",
        }
        binding = {
            "version": 1,
            "digest": "a" * 64,
            "db_scope_digest": "b" * 64,
        }
        params = {
            "request_id": request_id,
            "source_id": "source-172",
            "profile_version": "v1",
            "profile_ids": ["fixture"],
            "scheduler": "source-policy-v1",
            "scheduled_for": "2026-12-27T00:00:00Z",
            "max_pages": 2,
            "preparation_priority": priority,
            "collection_contract": {"expected_count": 2},
            "browser_admission_binding": binding,
            "campaign_snapshot": {
                "id": "campaign-172",
                "name": "Synthetic restart campaign",
                "criteria": {
                    "include_titles": ["Synthetic Engineer"],
                    "technology_aliases": {
                        "python": ["py", f"{sentinel}_ALIAS", {"private": sentinel}],
                        "private_synthetic": [sentinel],
                        "private_aliases": [{"private": session_data}],
                    },
                    "private_criteria_note": contact,
                },
                "source_ids": ["source-172"],
                "updated_at": "2026-12-27T00:00:00Z",
                "private_snapshot_note": resume_content,
            },
            "private_contact": contact,
            "resume_result": {"private": resume_content},
            "api_token": session_data,
        }
        recovery_metadata = {
            "action": "RETRY",
            "reason_code": "NETWORK_ERROR",
            "error_category": "NETWORK_ERROR",
            "retry_after_seconds": 30,
            "retryable": True,
            "next_step": "PREPARING",
            "manual_auth_owner": {
                "profile_id": "fixture",
                "private": session_data,
            },
            "private_note": contact,
        }
        expected_params = {
            "request_id": request_id,
            "source_id": "source-172",
            "profile_version": "v1",
            "profile_ids": ["fixture"],
            "scheduler": "source-policy-v1",
            "scheduled_for": "2026-12-27T00:00:00Z",
            "max_pages": 2,
            "preparation_priority": priority,
            "collection_contract": {"expected_count": 2},
            "browser_admission_binding": binding,
            "campaign_snapshot": {
                "id": "campaign-172",
                "name": "Synthetic restart campaign",
                "criteria": {
                    "include_titles": ["Synthetic Engineer"],
                    "technology_aliases": {"python": ["py"]},
                },
                "source_ids": ["source-172"],
                "updated_at": "2026-12-27T00:00:00Z",
            },
        }
        expected_metadata = {
            "action": "RETRY",
            "reason_code": "NETWORK_ERROR",
            "error_category": "NETWORK_ERROR",
            "retry_after_seconds": 30,
            "retryable": True,
            "next_step": "PREPARING",
        }
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=identifier, kind="DISCOVER", entity_id="fixture",
                params=params, state="DEAD_LETTERED", error="NETWORK_ERROR",
                current_step="PREPARING", progress=100,
                updated_at="2026-12-27T00:00:00Z", attempt_count=1,
                started_at="2026-12-27T00:00:00Z",
                completed_at="2026-12-27T00:00:00Z",
                dead_lettered_at="2026-12-27T00:00:00Z",
                retry_count=1, recovery_metadata=recovery_metadata,
                cancel_requested=False,
            ))
        before = self._rows(identifier)

        def read_responses():
            responses = {
                "detail": self.client.get(f"/operations/{identifier}"),
                "list": self.client.get("/operations", params={"profile_id": "fixture"}),
                "request": self.client.get(
                    "/operations", params={"profile_id": "fixture", "request_id": request_id}),
                "dead_letter": self.client.get(
                    "/operations/dead-letter-queue", params={"profile_id": "fixture"}),
                "progress": self.client.get("/profiles/fixture/operations/progress"),
                "progress_detail": self.client.get(
                    f"/profiles/fixture/operations/{identifier}/progress"),
            }
            for label, response in responses.items():
                with self.subTest(readback=label):
                    self.assertEqual(response.status_code, 200, response.text)
                    for private in (sentinel, contact, resume_content, session_data):
                        self.assertNotIn(private, response.text)
            detail = responses["detail"].json()
            self.assertEqual(detail["state"], "DEAD_LETTERED")
            self.assertEqual(detail["progress"], 100)
            self.assertEqual(detail["current_step"], "PREPARING")
            self.assertEqual(detail["error"], "NETWORK_ERROR")
            self.assertEqual(detail["error_category"], "NETWORK_ERROR")
            self.assertEqual(detail["recovery_metadata"], expected_metadata)
            self.assertEqual(detail["params"], expected_params)
            self.assertEqual(detail["public_params_sha256"],
                             canonical_digest(expected_params))
            listed = next(row for row in responses["list"].json()["operations"]
                          if row["id"] == identifier)
            requested = responses["request"].json()["operations"][0]
            dead_letter = next(row for row in responses["dead_letter"].json()["operations"]
                               if row["id"] == identifier)
            for row in (listed, requested, dead_letter):
                self.assertEqual(row["params"], expected_params)
                self.assertEqual(row["recovery_metadata"], expected_metadata)
                self.assertEqual(row["current_step"], "PREPARING")
                self.assertEqual(row["error"], "NETWORK_ERROR")
                self.assertEqual(row["error_category"], "NETWORK_ERROR")
            progress = next(row for row in responses["progress"].json()["operations"]
                            if row["operation_id"] == identifier)
            progress_detail = responses["progress_detail"].json()
            for row in (progress, progress_detail):
                self.assertEqual(row["state"], "DEAD_LETTERED")
                self.assertEqual(row["progress"], 100)
                self.assertEqual(row["current_step"], "PREPARING")
                self.assertEqual(row["recovery_summary"], "RETRY: NETWORK_ERROR")
                self.assertEqual(row["error_category"], "NETWORK_ERROR")
                self.assertNotIn("params", row)
                self.assertNotIn("error", row)
                self.assertNotIn("recovery_metadata", row)
            return {label: response.json() for label, response in responses.items()}

        before_restart = read_responses()
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self.addCleanup(self.store.engine.dispose)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)
        after_restart = read_responses()
        repeated = read_responses()
        self.assertEqual(after_restart, before_restart)
        self.assertEqual(repeated, after_restart)
        self.assertEqual(self._rows(identifier), before)
        self.assertIn(sentinel, json.dumps(before["params"], sort_keys=True))
        self.assertIn(contact, json.dumps(before["recovery_metadata"], sort_keys=True))

    def test_retried_stopped_operation_keeps_safe_projection_and_progress_codes_after_restart(self):
        sentinel = self.sentinel
        contact = "Synthetic contact retry 172 jane.roe@example.test +1 555 0100"
        resume_content = "Synthetic resume retry 172 twelve years of delivery"
        employment_history = (
            "Synthetic employment history retry 172 Example Corp Principal Engineer"
        )
        application_answers = "Synthetic application answer retry 172 authorization yes"
        session_data = "Synthetic session retry 172 cookie opaque token value"
        identifier = "retried-stopped-operation-172"
        request_id = "request-retried-stopped-operation-172"
        safe_retry_metadata = {"action": "RETRY", "error_category": "NETWORK_ERROR"}
        priority = {
            "policy": "fresh-preparation-v1",
            "tier": 2,
            "queue_priority": "HIGH",
            "match_score": 84.0,
            "freshness_band": "FRESH",
            "enqueued_at": "2026-12-27T00:00:00Z",
            "timestamp_source": "attributes.reported_posted_at",
            "timestamp_kind": "POSTED",
            "timestamp_state": "KNOWN",
        }
        binding = {
            "version": 1,
            "digest": "a" * 64,
            "db_scope_digest": "b" * 64,
        }
        params = {
            "request_id": request_id,
            "source_id": "source-172",
            "profile_version": "v1",
            "profile_ids": ["fixture"],
            "scheduler": "saved-search-v1",
            "search_profile_id": "search-retry-172",
            "max_pages": 2,
            "preparation_priority": {**priority, "private_note": contact},
            "collection_contract": {
                "expected_count": 2,
                "tail_key": resume_content,
                "expected_tail": employment_history,
            },
            "browser_admission_binding": {**binding, "private_note": session_data},
            "campaign_snapshot": {
                "id": "campaign-172",
                "name": "Synthetic retry campaign",
                "criteria": {
                    "include_titles": ["Synthetic Engineer", resume_content],
                    "required_keywords": ["python", employment_history],
                    "company_include": ["Synthetic Company", contact],
                    "technology_aliases": {
                        "python": ["py", session_data],
                        "private_session_key": [application_answers],
                    },
                    "job_filters": {
                        "q": application_answers,
                        "remote_type": "REMOTE",
                        "company": contact,
                        "sort": "newest",
                    },
                    "private_criteria_note": session_data,
                },
                "source_ids": ["source-172"],
                "updated_at": "2026-12-27T00:00:00Z",
                "private_snapshot_note": contact,
            },
            "private_contact": contact,
            "resume_result": {"content": resume_content},
            "api_token": session_data,
            "private_sentinel": sentinel,
        }
        expected_params = {
            "request_id": request_id,
            "source_id": "source-172",
            "profile_version": "v1",
            "profile_ids": ["fixture"],
            "scheduler": "saved-search-v1",
            "search_profile_id": "search-retry-172",
            "max_pages": 2,
            "preparation_priority": priority,
            "collection_contract": {"expected_count": 2},
            "browser_admission_binding": binding,
            "campaign_snapshot": {
                "id": "campaign-172",
                "name": "Synthetic retry campaign",
                "criteria": {
                    "include_titles": ["Synthetic Engineer"],
                    "required_keywords": ["python"],
                    "company_include": ["Synthetic Company"],
                    "technology_aliases": {"python": ["py"]},
                    "job_filters": {"remote_type": "REMOTE", "sort": "newest"},
                },
                "source_ids": ["source-172"],
                "updated_at": "2026-12-27T00:00:00Z",
            },
        }
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=identifier, kind="DISCOVER", entity_id="fixture",
                params=params, state="DEAD_LETTERED", error="NETWORK_ERROR",
                current_step="FINALIZING", progress=40,
                updated_at="2026-12-27T00:00:00Z", attempt_count=3,
                started_at="2026-12-27T00:00:00Z",
                completed_at="2026-12-27T00:00:00Z",
                dead_lettered_at="2026-12-27T00:00:00Z",
                retry_count=2,
                recovery_metadata={
                    "action": "RETRY",
                    "reason_code": "NETWORK_ERROR",
                    "error_category": "NETWORK_ERROR",
                    "next_step": "PREPARING",
                    "manual_auth_owner": {"contact": contact},
                },
                cancel_requested=False,
            ))
        retried = self.client.post(f"/operations/{identifier}/retry")
        self.assertEqual(retried.status_code, 202, retried.text)
        self.assertEqual(retried.json(), {"operation_id": identifier, "state": "QUEUED"})
        after_retry = self._rows(identifier)
        self.assertEqual(after_retry["state"], "QUEUED")
        self.assertEqual(after_retry["current_step"], "RETRYING")
        self.assertEqual(after_retry["retry_count"], 3)
        self.assertEqual(after_retry["recovery_metadata"], safe_retry_metadata)
        self.assertIsNone(after_retry["completed_at"])
        self.assertEqual(after_retry["params"], params)

        progress_fields = {
            "operation_id", "operation_type", "entity_id", "state",
            "current_step", "progress", "started_at", "updated_at",
            "completed_at", "retry_count", "recovery_summary",
            "next_attempt_at", "error_category",
        }

        def read_responses():
            responses = {
                "detail": self.client.get(f"/operations/{identifier}"),
                "list": self.client.get("/operations", params={"profile_id": "fixture"}),
                "request": self.client.get(
                    "/operations", params={"profile_id": "fixture", "request_id": request_id}),
                "dead_letter": self.client.get(
                    "/operations/dead-letter-queue", params={"profile_id": "fixture"}),
                "progress": self.client.get("/profiles/fixture/operations/progress"),
                "progress_detail": self.client.get(
                    f"/profiles/fixture/operations/{identifier}/progress"),
            }
            for label, response in responses.items():
                with self.subTest(readback=label):
                    self.assertEqual(response.status_code, 200, response.text)
                    for private in (
                        sentinel, contact, resume_content, employment_history,
                        application_answers, session_data,
                    ):
                        self.assertNotIn(private, response.text)
            detail = responses["detail"].json()
            self.assertEqual(detail["state"], "QUEUED")
            self.assertEqual(detail["current_step"], "RETRYING")
            self.assertEqual(detail["progress"], 40)
            self.assertEqual(detail["error"], "NETWORK_ERROR")
            self.assertEqual(detail["error_category"], "NETWORK_ERROR")
            self.assertEqual(detail["recovery_metadata"], safe_retry_metadata)
            self.assertEqual(detail["params"], expected_params)
            self.assertEqual(detail["public_params_sha256"],
                             canonical_digest(expected_params))
            listed = next(row for row in responses["list"].json()["operations"]
                          if row["id"] == identifier)
            requested = responses["request"].json()["operations"][0]
            for row in (listed, requested):
                self.assertEqual(row["params"], expected_params)
                self.assertEqual(row["current_step"], "RETRYING")
                self.assertEqual(row["recovery_metadata"], safe_retry_metadata)
            self.assertEqual(responses["dead_letter"].json()["count"], 0)
            self.assertNotIn(identifier, json.dumps(responses["dead_letter"].json()))
            progress = next(row for row in responses["progress"].json()["operations"]
                            if row["operation_id"] == identifier)
            progress_detail = responses["progress_detail"].json()
            for row in (progress, progress_detail):
                self.assertEqual(set(row), progress_fields)
                self.assertEqual(row["state"], "QUEUED")
                self.assertEqual(row["current_step"], "RETRYING")
                self.assertEqual(row["progress"], 40)
                self.assertEqual(row["retry_count"], 3)
                self.assertEqual(row["recovery_summary"], "RETRY")
                self.assertEqual(row["error_category"], "NETWORK_ERROR")
                self.assertNotIn("params", row)
                self.assertNotIn("error", row)
                self.assertNotIn("recovery_metadata", row)
            return {label: response.json() for label, response in responses.items()}

        before_restart = read_responses()
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self.addCleanup(self.store.engine.dispose)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)
        after_restart = read_responses()
        repeated = read_responses()
        self.assertEqual(after_restart, before_restart)
        self.assertEqual(repeated, after_restart)
        self.assertEqual(self._rows(identifier), after_retry)
        for private in (
            sentinel, contact, resume_content, employment_history,
            application_answers, session_data,
        ):
            self.assertIn(private, json.dumps(after_retry["params"], sort_keys=True))


if __name__ == "__main__":
    unittest.main()
