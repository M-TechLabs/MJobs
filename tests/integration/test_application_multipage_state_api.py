"""Profile-scoped durable API contract for multipage application progress."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.application_multipage_state import create_application_multipage_state_router
from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


class ApplicationMultipageStateApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-application-multipage-state-")
        self.root = Path(self.temp.name)
        self.database = self.root / "multipage.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other Profile",
                                 "email": "other@example.invalid"})
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        self.job_id = self.store.jobs("fixture")[0]["id"]
        self.application_id = prepare(self.store, self.job_id, "fixture", self.root)
        self.url = f"/profiles/fixture/applications/{self.application_id}/multipage-state"
        self.client = self._client()

    def _client(self):
        app = create_app(self.store, "http://127.0.0.1:1", self.root,
                         operation_mode="FIXTURE")
        app.include_router(create_application_multipage_state_router(self.store))
        return TestClient(app)

    def _audit_snapshot(self):
        with self.store.engine.connect() as connection:
            rows = connection.execute(
                select(m.audit).order_by(m.audit.c.id),
            ).mappings().all()
        return [dict(row) for row in rows]

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_progress_navigation_review_and_reload_keep_one_scoped_state(self):
        initial_payload = {
            "request_id": "save-identity-1",
            "action": "SAVE_PROGRESS",
            "expected_version": 0,
            "page_id": "identity",
            "page_order": ["identity", "experience"],
            "progress": {
                "identity": {"full_name": "Synthetic Applicant"},
                "experience": {"summary": "Original synthetic experience"},
            },
        }
        saved = self.client.post(self.url, json=initial_payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        initial = saved.json()
        self.assertEqual(initial["profile_id"], "fixture")
        self.assertEqual(initial["application_id"], self.application_id)
        self.assertEqual(initial["page_order"], ["identity", "experience"])
        self.assertEqual(initial["current_page_id"], "identity")
        self.assertEqual(initial["status"], "IN_PROGRESS")
        self.assertEqual(initial["progress"], initial_payload["progress"])
        self.assertEqual(initial["version"], 1)
        self.assertIs(initial["manual_intervention_required"], True)
        self.assertNotIn("submit", initial)
        self.assertNotIn("submission", initial)

        replay = self.client.post(self.url, json=initial_payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), initial)

        changed_replay = self.client.post(self.url, json={
            **initial_payload,
            "progress": {"identity": {"full_name": "Changed Applicant"}},
        })
        self.assertEqual(changed_replay.status_code, 409, changed_replay.text)
        self.assertEqual(self.client.get(self.url).json(), initial)

        updated_progress = {
            "identity": {"full_name": "Updated Synthetic Applicant"},
            "experience": {"summary": "Original synthetic experience"},
        }
        next_payload = {
            "request_id": "next-experience-1",
            "action": "NEXT",
            "expected_version": 1,
            "page_id": "identity",
            "next_page_id": "experience",
            "progress": updated_progress,
        }
        advanced = self.client.post(self.url, json=next_payload)
        self.assertEqual(advanced.status_code, 200, advanced.text)
        advanced_state = advanced.json()
        self.assertEqual(advanced_state["current_page_id"], "experience")
        self.assertEqual(advanced_state["version"], 2)
        self.assertEqual(advanced_state["progress"], updated_progress)
        self.assertEqual(self.client.post(self.url, json=next_payload).json(), advanced_state)
        self.assertEqual(self.client.get(self.url).json(), advanced_state)

        audit_before_rejection = self._audit_snapshot()
        rejected = self.client.post(self.url, json={
            "request_id": "cross-page-overwrite-1",
            "action": "PREVIOUS",
            "expected_version": 2,
            "page_id": "experience",
            "previous_page_id": "identity",
            "progress": {
                "identity": {"full_name": "Unauthorized replacement"},
                "experience": {"summary": "Original synthetic experience"},
            },
        })
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(rejected.json(), {"detail": {"code": "INVALID_PROGRESS"}})
        self.assertEqual(self.client.get(self.url).json(), advanced_state)
        self.assertEqual(self._audit_snapshot(), audit_before_rejection)

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.client = self._client()
        readback_after_rejection = self.client.get(self.url)
        self.assertEqual(readback_after_rejection.status_code, 200, readback_after_rejection.text)
        self.assertEqual(readback_after_rejection.json(), advanced_state)

        previous_payload = {
            "request_id": "previous-identity-1",
            "action": "PREVIOUS",
            "expected_version": 2,
            "page_id": "experience",
            "previous_page_id": "identity",
            "progress": advanced_state["progress"],
        }
        returned = self.client.post(self.url, json=previous_payload)
        self.assertEqual(returned.status_code, 200, returned.text)
        returned_state = returned.json()
        self.assertEqual(returned_state["current_page_id"], "identity")
        self.assertEqual(returned_state["version"], 3)
        self.assertEqual(returned_state["progress"], advanced_state["progress"])

        advanced_again = self.client.post(self.url, json={
            "request_id": "next-experience-2",
            "action": "NEXT",
            "expected_version": 3,
            "page_id": "identity",
            "next_page_id": "experience",
            "progress": returned_state["progress"],
        })
        self.assertEqual(advanced_again.status_code, 200, advanced_again.text)
        self.assertEqual(advanced_again.json()["current_page_id"], "experience")

        review_payload = {
            "request_id": "review-1",
            "action": "REVIEW",
            "expected_version": 4,
            "page_id": "experience",
            "progress": advanced_again.json()["progress"],
        }
        reviewed = self.client.post(self.url, json=review_payload)
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(reviewed.json()["status"], "REVIEW")
        self.assertEqual(reviewed.json()["version"], 5)

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.client = self._client()
        readback = self.client.get(self.url)
        self.assertEqual(readback.status_code, 200, readback.text)
        persisted = readback.json()
        self.assertEqual(persisted["current_page_id"], "review")
        self.assertEqual(persisted["status"], "REVIEW")
        self.assertEqual(persisted["progress"], review_payload["progress"])
        self.assertEqual(persisted["version"], 5)
        application = self.store.application(self.application_id)
        self.assertEqual(application["state"], "PREPARED")
        self.assertIsNone(application["confirmation"])
        self.assertNotIn("submission", application)

    def test_foreign_owner_stale_version_and_submit_field_cannot_change_progress(self):
        payload = {
            "request_id": "save-owner-1",
            "action": "SAVE_PROGRESS",
            "expected_version": 0,
            "page_id": "identity",
            "page_order": ["identity", "experience"],
            "progress": {"identity": {"full_name": "Synthetic Applicant"}},
        }
        wrong_owner_url = self.url.replace("/profiles/fixture/", "/profiles/other/")
        foreign = self.client.post(wrong_owner_url, json=payload)
        self.assertEqual(foreign.status_code, 404, foreign.text)
        self.assertEqual(self.client.get(wrong_owner_url).status_code, 404)

        created = self.client.post(self.url, json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        profile_before = self.store.profile("fixture")
        application_before = self.store.application(self.application_id)
        audit_before = self._audit_snapshot()
        progress_before = self.client.get(self.url).json()
        stale = self.client.post(self.url, json={
            **payload,
            "request_id": "stale-save-1",
            "expected_version": 0,
            "progress": {"identity": {"full_name": "Stale Applicant"}},
        })
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json(), {"detail": {"code": "MULTIPAGE_VERSION_CONFLICT"}})
        self.assertNotIn("submit", stale.json())
        self.assertNotIn("submission", stale.json())
        self.assertEqual(self.store.profile("fixture"), profile_before)
        self.assertEqual(self.store.application(self.application_id), application_before)
        self.assertEqual(self._audit_snapshot(), audit_before)
        self.assertEqual(self.client.get(self.url).json(), progress_before)
        self.assertEqual(progress_before, created.json())

        attempted_submit = self.client.post(self.url, json={
            **payload,
            "request_id": "attempt-submit-1",
            "expected_version": 1,
            "submit": True,
            "progress": {"identity": {"full_name": "Private Synthetic Applicant"}},
        })
        self.assertEqual(attempted_submit.status_code, 422, attempted_submit.text)
        self.assertNotIn("Private Synthetic Applicant", attempted_submit.text)
        self.assertEqual(self.client.get(self.url).json(), created.json())
        application = self.store.application(self.application_id)
        self.assertEqual(application["state"], "PREPARED")
        self.assertIsNone(application["confirmation"])

    def test_progress_and_idempotency_are_isolated_between_same_profile_applications(self):
        first_payload = {
            "request_id": "same-request-id",
            "action": "SAVE_PROGRESS",
            "expected_version": 0,
            "page_id": "identity",
            "page_order": ["identity", "experience"],
            "progress": {"identity": {"full_name": "First Synthetic Applicant"}},
        }
        first = self.client.post(self.url, json=first_payload)
        self.assertEqual(first.status_code, 200, first.text)

        jobs = self.store.jobs("fixture")
        self.assertGreaterEqual(len(jobs), 2)
        second_application_id = prepare(self.store, jobs[1]["id"], "fixture", self.root)
        self.assertNotEqual(second_application_id, self.application_id)
        second_url = f"/profiles/fixture/applications/{second_application_id}/multipage-state"
        second_payload = {
            **first_payload,
            "progress": {"identity": {"full_name": "Second Synthetic Applicant"}},
        }
        second = self.client.post(second_url, json=second_payload)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["application_id"], second_application_id)
        self.assertEqual(second.json()["version"], 1)
        self.assertEqual(second.json()["progress"], second_payload["progress"])

        first_readback = self.client.get(self.url)
        second_readback = self.client.get(second_url)
        self.assertEqual(first_readback.status_code, 200, first_readback.text)
        self.assertEqual(second_readback.status_code, 200, second_readback.text)
        self.assertEqual(first_readback.json(), first.json())
        self.assertEqual(second_readback.json(), second.json())
        self.assertNotEqual(first_readback.json()["progress"], second_readback.json()["progress"])

    def test_reopened_review_is_stale_after_step_evidence_changes_and_profile_isolation(self):
        initial_progress = {
            "identity": {"full_name": "Synthetic Applicant"},
            "experience": {"summary": "Original synthetic experience"},
        }
        initialized = self.client.post(self.url, json={
            "request_id": "stale-review-initialize",
            "action": "SAVE_PROGRESS",
            "expected_version": 0,
            "page_id": "identity",
            "page_order": ["identity", "experience"],
            "progress": initial_progress,
        })
        self.assertEqual(initialized.status_code, 200, initialized.text)

        advanced = self.client.post(self.url, json={
            "request_id": "stale-review-next",
            "action": "NEXT",
            "expected_version": 1,
            "page_id": "identity",
            "next_page_id": "experience",
            "progress": initial_progress,
        })
        self.assertEqual(advanced.status_code, 200, advanced.text)
        saved = self.client.post(self.url, json={
            "request_id": "stale-review-save-experience",
            "action": "SAVE_PROGRESS",
            "expected_version": 2,
            "page_id": "experience",
            "progress": initial_progress,
        })
        self.assertEqual(saved.status_code, 200, saved.text)

        reviewed = self.client.post(self.url, json={
            "request_id": "stale-review-review",
            "action": "REVIEW",
            "expected_version": 3,
            "page_id": "experience",
            "progress": initial_progress,
        })
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(reviewed.json()["status"], "REVIEW")
        self.assertEqual(reviewed.json()["version"], 4)

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.client = self._client()

        reopened = self.client.get(self.url)
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(reopened.json(), reviewed.json())

        wrong_owner_url = self.url.replace("/profiles/fixture/", "/profiles/other/")
        self.assertEqual(self.client.get(wrong_owner_url).status_code, 404)
        foreign_write = self.client.post(wrong_owner_url, json={
            "request_id": "foreign-profile-review-write",
            "action": "SAVE_PROGRESS",
            "expected_version": 4,
            "page_id": "experience",
            "progress": initial_progress,
        })
        self.assertEqual(foreign_write.status_code, 404, foreign_write.text)
        self.assertEqual(self.client.get(self.url).json(), reviewed.json())

        returned = self.client.post(self.url, json={
            "request_id": "stale-review-return-to-experience",
            "action": "PREVIOUS",
            "expected_version": 4,
            "page_id": "review",
            "previous_page_id": "experience",
            "progress": initial_progress,
        })
        self.assertEqual(returned.status_code, 200, returned.text)
        changed_progress = {
            "identity": {"full_name": "Synthetic Applicant"},
            "experience": {"summary": "Updated synthetic experience"},
        }
        changed = self.client.post(self.url, json={
            "request_id": "stale-review-change-evidence",
            "action": "SAVE_PROGRESS",
            "expected_version": 5,
            "page_id": "experience",
            "progress": changed_progress,
        })
        self.assertEqual(changed.status_code, 200, changed.text)

        stale_review = self.client.post(self.url, json={
            "request_id": "stale-review-after-evidence-change",
            "action": "REVIEW",
            "expected_version": 4,
            "page_id": "experience",
            "progress": initial_progress,
        })
        self.assertEqual(stale_review.status_code, 409, stale_review.text)
        self.assertEqual(
            stale_review.json(),
            {"detail": {"code": "MULTIPAGE_VERSION_CONFLICT"}},
        )
        current = self.client.get(self.url).json()
        self.assertEqual(current["status"], "IN_PROGRESS")
        self.assertEqual(current["current_page_id"], "experience")
        self.assertEqual(current["progress"], changed_progress)
        self.assertEqual(current["version"], 6)

        application = self.store.application(self.application_id)
        self.assertEqual(application["state"], "PREPARED")
        self.assertIsNone(application["confirmation"])
        self.assertEqual(self.store.count("application_attempts"), 0)
        self.assertFalse(any(
            "submit" in row["action"].casefold() or "confirm" in row["action"].casefold()
            for row in self._audit_snapshot()
        ))

    def test_save_and_continue_previous_review_and_submit_attempts_are_atomic(self):
        initial_progress = {
            "identity": {"full_name": "Synthetic Applicant"},
            "experience": {"summary": "Initial synthetic experience"},
        }
        saved = self.client.post(self.url, json={
            "request_id": "actions-save-initialize",
            "action": "SAVE_PROGRESS",
            "expected_version": 0,
            "page_id": "identity",
            "page_order": ["identity", "experience"],
            "progress": initial_progress,
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["current_page_id"], "identity")

        saved_and_continued = self.client.post(self.url, json={
            "request_id": "actions-save-and-continue",
            "action": "SAVE_PROGRESS",
            "expected_version": 1,
            "page_id": "identity",
            "progress": {
                "identity": {"full_name": "Updated Synthetic Applicant"},
                "experience": {"summary": "Initial synthetic experience"},
            },
        })
        self.assertEqual(saved_and_continued.status_code, 200, saved_and_continued.text)
        self.assertEqual(saved_and_continued.json()["version"], 2)

        continued = self.client.post(self.url, json={
            "request_id": "actions-continue",
            "action": "NEXT",
            "expected_version": 2,
            "page_id": "identity",
            "next_page_id": "experience",
            "progress": {},
        })
        self.assertEqual(continued.status_code, 200, continued.text)
        continued_state = continued.json()
        self.assertEqual(continued_state["current_page_id"], "experience")
        self.assertEqual(continued_state["progress"], {
            "identity": {"full_name": "Updated Synthetic Applicant"},
            "experience": {"summary": "Initial synthetic experience"},
        })

        returned = self.client.post(self.url, json={
            "request_id": "actions-previous",
            "action": "PREVIOUS",
            "expected_version": 3,
            "page_id": "experience",
            "previous_page_id": "identity",
            "progress": continued_state["progress"],
        })
        self.assertEqual(returned.status_code, 200, returned.text)
        returned_state = returned.json()
        self.assertEqual(returned_state["current_page_id"], "identity")

        audit_before_review_rejection = self._audit_snapshot()
        early_review = self.client.post(self.url, json={
            "request_id": "actions-review-too-early",
            "action": "REVIEW",
            "expected_version": 4,
            "page_id": "identity",
            "progress": returned_state["progress"],
        })
        self.assertEqual(early_review.status_code, 422, early_review.text)
        self.assertEqual(early_review.json(), {"detail": {"code": "INVALID_TRANSITION"}})
        self.assertEqual(self.client.get(self.url).json(), returned_state)
        self.assertEqual(self._audit_snapshot(), audit_before_review_rejection)

        advanced_again = self.client.post(self.url, json={
            "request_id": "actions-next-again",
            "action": "NEXT",
            "expected_version": 4,
            "page_id": "identity",
            "next_page_id": "experience",
            "progress": returned_state["progress"],
        })
        self.assertEqual(advanced_again.status_code, 200, advanced_again.text)
        reviewed = self.client.post(self.url, json={
            "request_id": "actions-review",
            "action": "REVIEW",
            "expected_version": 5,
            "page_id": "experience",
            "progress": advanced_again.json()["progress"],
        })
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(reviewed.json()["status"], "REVIEW")
        self.assertEqual(reviewed.json()["current_page_id"], "review")

        audit_before_submit_attempts = self._audit_snapshot()
        for index, payload in enumerate((
            {
                "request_id": "actions-submit-action",
                "action": "SUBMIT",
                "expected_version": 6,
                "page_id": "review",
                "progress": reviewed.json()["progress"],
            },
            {
                "request_id": "actions-final-submit-action",
                "action": "FINAL_SUBMIT",
                "expected_version": 6,
                "page_id": "review",
                "progress": reviewed.json()["progress"],
            },
            {
                "request_id": "actions-submit-field",
                "action": "REVIEW",
                "expected_version": 6,
                "page_id": "experience",
                "progress": reviewed.json()["progress"],
                "submit": True,
            },
        )):
            with self.subTest(case=index):
                rejected = self.client.post(self.url, json=payload)
                self.assertEqual(rejected.status_code, 422, rejected.text)
                self.assertEqual(self.client.get(self.url).json(), reviewed.json())
                self.assertEqual(self._audit_snapshot(), audit_before_submit_attempts)
        application = self.store.application(self.application_id)
        self.assertEqual(application["state"], "PREPARED")
        self.assertIsNone(application["confirmation"])
        self.assertEqual(self.store.count("application_attempts"), 0)
        self.assertFalse(any(
            "submit" in row["action"].casefold() or "confirm" in row["action"].casefold()
            for row in self._audit_snapshot()
        ))

    def test_navigation_with_empty_progress_keeps_saved_pages_after_reopen(self):
        saved = {"identity": {"full_name": "Synthetic Applicant"}}
        created = self.client.post(self.url, json={
            "request_id": "preserve-save-1", "action": "SAVE_PROGRESS", "expected_version": 0,
            "page_id": "identity", "page_order": ["identity", "experience"], "progress": saved,
        })
        self.assertEqual(created.status_code, 200, created.text)
        next_payload = {
            "request_id": "preserve-next-1", "action": "NEXT", "expected_version": 1,
            "page_id": "identity", "next_page_id": "experience", "progress": {},
        }
        advanced = self.client.post(self.url, json=next_payload)
        self.assertEqual(advanced.status_code, 200, advanced.text)
        self.assertEqual(advanced.json()["progress"], saved)
        self.assertEqual(self.client.post(self.url, json=next_payload).json(), advanced.json())

        stale = self.client.post(self.url, json={
            "request_id": "preserve-stale-previous", "action": "PREVIOUS", "expected_version": 1,
            "page_id": "experience", "previous_page_id": "identity", "progress": {},
        })
        self.assertEqual(stale.status_code, 409, stale.text)

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.client = self._client()
        returned = self.client.post(self.url, json={
            "request_id": "preserve-previous-1", "action": "PREVIOUS", "expected_version": 2,
            "page_id": "experience", "previous_page_id": "identity", "progress": {},
        })
        self.assertEqual(returned.status_code, 200, returned.text)
        self.assertEqual(returned.json()["current_page_id"], "identity")
        self.assertEqual(returned.json()["progress"], saved)
        self.assertEqual(self.client.get(self.url).json(), returned.json())


if __name__ == "__main__":
    unittest.main()
