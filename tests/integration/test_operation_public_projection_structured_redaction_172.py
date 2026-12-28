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
        self.assertEqual(audit["recovery_summary"], "")
        self.assertEqual(self._rows(identifier)["recovery_metadata"], before["recovery_metadata"])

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


if __name__ == "__main__":
    unittest.main()
