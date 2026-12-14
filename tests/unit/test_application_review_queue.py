"""Typed review-queue blockers are persisted, profile-scoped, and read-only."""
from __future__ import annotations

import tempfile
import unittest
import uuid
from pathlib import Path

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.applications.preflight import latest_preflight
from services.applications.review_queue import derive_review_blockers
from tests.integration.test_spine import PROFILE


class ReviewQueueBlockerTests(unittest.TestCase):
    def setUp(self):
        # The sandboxed runner cannot open SQLite files inside a freshly
        # created directory; place the disposable database in the checkout.
        self.database = Path.cwd() / f".mjobs-review-blockers-{uuid.uuid4().hex}.db"
        self.root = Path.cwd()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile(dict(
            PROFILE, id="other-profile", name="Other synthetic applicant",
            email="other@example.invalid",
        ))
        self.profile_version = self.store.profile("fixture")["version"]
        self.other_version = self.store.profile("other-profile")["version"]

    def tearDown(self):
        self.store.engine.dispose()
        self.database.unlink(missing_ok=True)

    def _application(self, application_id, *, title, state="PREPARED", trace=None,
                     target="REAL", profile_id="fixture", profile_version=None):
        key = application_id
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": f"company-{key}", "name": "Synthetic Company",
                "domain": "example.invalid",
            })
            upsert(connection, m.jobs, {
                "id": f"job-{key}", "company_id": f"company-{key}",
                "requisition": key, "title": title, "description": "Synthetic role",
                "skills": [], "location": "Remote", "remote_type": "REMOTE",
            })
            upsert(connection, m.routes, {
                "id": f"route-{key}", "job_id": f"job-{key}",
                "company_id": f"company-{key}", "provider": "workday",
                "tenant": "synthetic", "requisition": key,
                "url": f"https://jobs.example.invalid/{key}",
            })
            connection.execute(m.applications.insert().values(
                id=application_id, job_id=f"job-{key}", route_id=f"route-{key}",
                profile_id=profile_id,
                profile_version=profile_version or self.profile_version,
                state=state, target=target, fact_ids=[], trace=trace or [],
                created_at="2026-12-14T00:00:00Z",
            ))
        return self.store.application(application_id)

    def _preflight(self, application, *, result, reason, dynamic_fields=None,
                   missing=None):
        payload = {
            "result": result, "reason": reason,
            "observed_at": "2026-12-14T00:00:00Z",
            "profile_version": application["profile_version"],
            "document_version": application["document_version"],
            "route_id": application["route_id"],
            "provider": "workday", "tenant": "synthetic",
            "requisition": application["id"],
            "metadata_fingerprint": "a" * 64,
            "mappings": [], "missing": missing or [],
        }
        if dynamic_fields is not None:
            payload["dynamic_fields"] = dynamic_fields
        with self.store.engine.begin() as connection:
            self.store._audit(
                connection, application["id"],
                "APPLICATION_QUESTION_PREFLIGHT", payload,
            )
        return {**payload, "is_current": True}

    def _document(self, application, *, version, claim_validation="missing"):
        context = {}
        if claim_validation != "missing":
            context["claim_validation"] = claim_validation
        with self.store.engine.begin() as connection:
            upsert(connection, m.documents, {
                "id": f"document-{application['id']}-{version}",
                "application_id": application["id"], "kind": "resume",
                "version": version,
                "profile_version": application["profile_version"],
                "files": {}, "fact_ids": [], "sha256": {},
                "template": "verified-facts-v1",
                "created_at": "2026-12-14T00:00:00Z",
                "generation_model": None,
                "generation_context": context,
            })

    def test_every_typed_category_is_projected_from_a_persisted_record(self):
        rows = [
            self._application("login", title="Login role", state="AUTH_REQUIRED"),
            self._application("captcha", title="CAPTCHA role",
                              state="USER_INTERVENTION_REQUIRED",
                              trace=["CHALLENGE_DETECTED", "CAPTCHA_REQUIRED"],
                              target="MOCK"),
            self._application("unknown", title="Unknown question role"),
            self._application("sensitive", title="Sensitive role"),
            self._application("low", title="Low-confidence role"),
            self._application("unsupported", title="Unsupported role"),
            self._application("ambiguous", title="Ambiguous submission role",
                              state="SUBMISSION_UNCONFIRMED"),
            self._application("document", title="Document validation role"),
        ]
        self._preflight(rows[2], result="UNKNOWN",
                        reason="QUESTION_METADATA_UNAVAILABLE")
        self._preflight(rows[3], result="UNKNOWN",
                        reason="UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                        missing=[{"question_id": "authorization",
                                  "question": "Are you legally authorized to work?",
                                  "answer_ids": ["work_authorization"]}])
        self._preflight(rows[4], result="PASS",
                        reason=None,
                        dynamic_fields=[{
                            "field_id": "gender", "label": "Gender",
                            "supported": False, "manual_review_required": True,
                            "ambiguous": True, "sensitivity": "SENSITIVE",
                        }])
        self._preflight(rows[5], result="UNKNOWN", reason="UNSUPPORTED_ATS")
        self._document(rows[7], version=1, claim_validation="missing")

        blockers = []
        for row in rows:
            current = self.store.application(row["id"])
            current["question_preflight"] = latest_preflight(
                self.store, row["id"])
            blockers.extend(derive_review_blockers(self.store, current, "FIXTURE"))

        categories = [blocker["category"] for blocker in blockers]
        self.assertEqual(categories, [
            "LOGIN", "CAPTCHA", "UNKNOWN_QUESTION", "SENSITIVE_QUESTION",
            "LOW_CONFIDENCE_FIELD", "UNSUPPORTED_ATS", "AMBIGUOUS_SUBMISSION",
            "DOCUMENT_VALIDATION",
        ])
        for blocker in blockers:
            self.assertTrue(blocker["label"])
            self.assertTrue(blocker["explanation"])
            self.assertTrue(blocker["action"])
            self.assertIn(blocker["source"], {
                "application_state", "question_preflight", "application_document",
            })
            self.assertNotIn("Submit", blocker["action"])
        by_category = {blocker["category"]: blocker for blocker in blockers}
        self.assertIn(
            "Simulated CAPTCHA stopped the run",
            by_category["CAPTCHA"]["explanation"],
        )
        self.assertIn(
            "Sign in yourself through the provider's normal login flow",
            by_category["LOGIN"]["explanation"],
        )
        self.assertTrue(by_category["SENSITIVE_QUESTION"]["explanation"].startswith(
            "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION:"))
        self.assertEqual(
            by_category["SENSITIVE_QUESTION"]["preflight"],
            {"result": "UNKNOWN",
             "reason": "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION"},
        )
        self.assertEqual(
            by_category["SENSITIVE_QUESTION"]["questions"][0]["missing"],
            "answers: work_authorization",
        )

    def test_terminal_stale_and_free_text_records_do_not_create_blockers(self):
        terminal = self._application(
            "terminal", title="Terminal role", state="CONFIRMED",
            trace=["CAPTCHA_REQUIRED"],
        )
        terminal = self.store.application(terminal["id"])
        terminal["question_preflight"] = {
            "result": "FAIL", "reason": "OLD", "is_current": True, "missing": [],
        }
        self.assertEqual(derive_review_blockers(self.store, terminal, "FIXTURE"), [])

        stale = self._application("stale", title="Stale role")
        stale = self.store.application(stale["id"])
        stale["question_preflight"] = {
            "result": "UNKNOWN",
            "reason": "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
            "is_current": False, "missing": [],
        }
        self.assertEqual(derive_review_blockers(self.store, stale, "FIXTURE"), [])

        free_text = self._application("text", title="Free text role")
        free_text = self.store.application(free_text["id"])
        free_text["question_preflight"] = {
            "result": "UNKNOWN",
            "reason": "An unsupported ATS and sensitive question were mentioned.",
            "is_current": True, "missing": [],
        }
        blockers = derive_review_blockers(self.store, free_text, "FIXTURE")
        self.assertEqual([item["category"] for item in blockers], ["UNKNOWN_QUESTION"])

    def test_validated_current_documents_do_not_create_a_document_blocker(self):
        row = self._application("validated", title="Validated role")
        self._document(row, version=1, claim_validation={
            "strategy": "DETERMINISTIC_EXACT_FACT_PRESERVATION",
            "claims": [{"fact_id": "python", "decision": "PRESERVED_EXACT"}],
        })
        current = self.store.application(row["id"])
        self.assertEqual(derive_review_blockers(self.store, current, "FIXTURE"), [])

    def test_detail_api_returns_typed_blockers_only_for_the_owning_profile(self):
        application = self._application(
            "owned", title="Owned role", state="AUTH_REQUIRED",
        )
        self._preflight(application, result="UNKNOWN", reason="UNSUPPORTED_ATS")
        other = self._application(
            "foreign", title="Foreign role", state="AUTH_REQUIRED",
            profile_id="other-profile", profile_version=self.other_version,
        )
        app = create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        with TestClient(app) as client:
            response = client.get(
                f"/profiles/fixture/applications/{application['id']}")
            self.assertEqual(response.status_code, 200)
            body = response.json()
            self.assertEqual(body["profile_id"], "fixture")
            self.assertEqual(
                [item["category"] for item in body["review_blockers"]],
                ["LOGIN", "UNSUPPORTED_ATS"],
            )
            denied = client.get(f"/profiles/fixture/applications/{other['id']}")
            self.assertNotEqual(denied.status_code, 200)
            self.assertNotIn("review_blockers", denied.json())

    def test_clean_application_returns_an_authoritative_empty_list(self):
        application = self._application("clean", title="Clean role")
        app = create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        with TestClient(app) as client:
            response = client.get(
                f"/profiles/fixture/applications/{application['id']}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["review_blockers"], [])
