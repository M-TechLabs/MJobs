"""User-reported application progress and notes use append-only scoped history."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import tempfile
import unittest
from unittest.mock import patch

from contextlib import contextmanager

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.tracking.applications import record_external_application_report
from services.documents.generate import prepare
from services.applications.mock_adapter import apply_mock
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


@contextmanager
def owned_profile(profile):
    """Every launch of a saved profile is an owned session. The manual sign-in
    stand-ins below use the same attribution path as the product."""
    from services.applications.browser_profiles import begin_owned_browser_session
    session = begin_owned_browser_session(profile)
    try:
        yield
    except BaseException:
        session.abandon()
        raise
    assert session.end(), "owned session end must succeed"


class ApplicationPipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-application-pipeline-")
        self.root = Path(self.temp.name)
        self.database = self.root / "trial.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other Profile",
                                 "email": "other@example.invalid"})
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
        self.job_id = self.store.jobs("fixture")[0]["id"]
        self.application_id = prepare(self.store, self.job_id, "fixture", self.root)
        self.client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root,
                                            operation_mode="FIXTURE"))
        self.url = f"/profiles/fixture/applications/{self.application_id}/tracking"

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_user_reported_status_and_notes_survive_reopen_without_submission_receipt(self):
        before = self.store.application(self.application_id)
        initial = self.client.get(self.url)
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json(), {"status": None, "attribution": None,
                                          "notes": [], "history": []})

        applied = self.client.put(self.url + "/status", json={
            "status": "APPLIED", "request_id": "user-reported-applied"})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["status"], "APPLIED")
        self.assertEqual(applied.json()["attribution"], "USER_REPORTED")
        replay = self.client.put(self.url + "/status", json={
            "status": "APPLIED", "request_id": "user-reported-applied"})
        self.assertEqual(replay.json(), applied.json())
        self.assertEqual(len(replay.json()["history"]), 1)

        note_payload = {"text": "Synthetic note: emailed recruiter; awaiting reply.",
                        "request_id": "application-note-1"}
        note = self.client.post(self.url + "/notes", json=note_payload)
        self.assertEqual(note.status_code, 201, note.text)
        self.assertEqual(note.json()["notes"][0]["text"], note_payload["text"])
        self.assertEqual(self.client.post(self.url + "/notes", json=note_payload).json(),
                         note.json())
        self.assertEqual([row["sequence"] for row in note.json()["history"]], [1, 2])

        self.assertEqual(self.client.get(
            f"/profiles/other/applications/{self.application_id}/tracking").status_code, 404)
        self.assertEqual(self.client.put(
            f"/profiles/other/applications/{self.application_id}/tracking/status",
            json={"status": "OFFER", "request_id": "foreign-status"}).status_code, 404)
        self.assertEqual(self.client.post(
            f"/profiles/other/applications/{self.application_id}/tracking/notes",
            json={"text": "must not leak", "request_id": "foreign-note"}).status_code, 404)
        self.assertEqual(self.client.get(
            f"/profiles/missing/applications/{self.application_id}/tracking").status_code, 404)
        unchanged = self.store.application(self.application_id)
        self.assertEqual(unchanged["state"], before["state"])
        self.assertEqual(unchanged["confirmation"], before["confirmation"])
        self.assertIsNone(unchanged["confirmation"])
        with self.store.engine.connect() as connection:
            events = list(connection.execute(select(m.audit).where(
                m.audit.c.action.in_(("APPLICATION_PIPELINE_STATUS", "APPLICATION_NOTE"))
            )).mappings())
        self.assertEqual([row["action"] for row in sorted(events, key=lambda row: row["payload"]["sequence"])],
                         ["APPLICATION_PIPELINE_STATUS", "APPLICATION_NOTE"])

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root,
                                            operation_mode="FIXTURE"))
        reopened = self.client.get(self.url)
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(reopened.json()["status"], "APPLIED")
        self.assertEqual(reopened.json()["attribution"], "USER_REPORTED")
        self.assertEqual(reopened.json()["notes"][0]["text"], note_payload["text"])
        self.assertEqual([row["sequence"] for row in reopened.json()["history"]], [1, 2])
        self.assertIsNone(self.store.application(self.application_id)["confirmation"])

    def test_invalid_pipeline_status_and_empty_note_write_no_history(self):
        invalid = self.client.put(self.url + "/status", json={
            "status": "SUBMISSION_CONFIRMED", "request_id": "invalid-status"})
        self.assertEqual(invalid.status_code, 422)
        empty = self.client.post(self.url + "/notes", json={
            "text": "  ", "request_id": "empty-note"})
        self.assertEqual(empty.status_code, 422)
        with self.store.engine.connect() as connection:
            rows = connection.execute(select(m.audit.c.id).where(
                m.audit.c.action.in_(("APPLICATION_PIPELINE_STATUS", "APPLICATION_NOTE"))
            )).all()
        self.assertEqual(rows, [])

    def test_null_pipeline_status_clears_stage_and_preserves_durable_history(self):
        status_url = self.url + "/status"
        original_state = self.store.application(self.application_id)["state"]
        applied = self.client.put(status_url, json={
            "status": "APPLIED", "request_id": "clear-status-applied"})
        self.assertEqual(applied.status_code, 200, applied.text)
        note = self.client.post(self.url + "/notes", json={
            "text": "Synthetic note retained after clearing.", "request_id": "clear-status-note"})
        self.assertEqual(note.status_code, 201, note.text)
        external_report = record_external_application_report(
            self.store, "fixture", self.application_id, "clear-status-report-event",
            "clear-status-report-capture", "a" * 64, "MANUAL",
            "2026-11-24T10:00:00Z", None,
            self.store.application(self.application_id)["job_id"], "MATCHED")
        self.assertEqual(len(external_report["tracking"]["external_reports"]), 1)

        invalid = self.client.put(status_url, json={
            "status": "NOT_A_STAGE", "request_id": "clear-status-invalid"})
        self.assertEqual(invalid.status_code, 422)

        cleared = self.client.put(status_url, json={
            "status": None, "request_id": "clear-status-null"})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertIsNone(cleared.json()["status"])
        replay = self.client.put(status_url, json={
            "status": None, "request_id": "clear-status-null"})
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), cleared.json())
        self.assertEqual([event["sequence"] for event in replay.json()["history"]], [1, 2, 3, 4])
        self.assertEqual([event.get("status") for event in replay.json()["history"]
                          if event["type"] == "status"], ["APPLIED", None])
        self.assertEqual(replay.json()["notes"][0]["text"], note.json()["notes"][0]["text"])
        self.assertEqual(replay.json()["external_reports"], external_report["tracking"]["external_reports"])

        foreign = self.client.put(
            f"/profiles/other/applications/{self.application_id}/tracking/status",
            json={"status": None, "request_id": "foreign-clear-status"})
        self.assertEqual(foreign.status_code, 404)
        application_before_reopen = self.store.application(self.application_id)
        self.assertEqual(application_before_reopen["state"], original_state)
        self.assertIsNone(application_before_reopen["confirmation"])

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root,
                                            operation_mode="FIXTURE"))
        reopened_tracking = self.client.get(self.url)
        self.assertEqual(reopened_tracking.status_code, 200, reopened_tracking.text)
        self.assertIsNone(reopened_tracking.json()["status"])
        self.assertEqual([event.get("status") for event in reopened_tracking.json()["history"]
                          if event["type"] == "status"], ["APPLIED", None])
        self.assertEqual(len(reopened_tracking.json()["notes"]), 1)
        self.assertEqual(len(reopened_tracking.json()["external_reports"]), 1)

        listed = self.client.get("/applications", params={"profile_id": "fixture"})
        self.assertEqual(listed.status_code, 200, listed.text)
        row = next(item for item in listed.json()["applications"]
                   if item["id"] == self.application_id)
        self.assertIsNone(row["pipeline_status"])
        self.assertEqual(len(row["external_reports"]), 1)
        detail = self.client.get(f"/profiles/fixture/applications/{self.application_id}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["state"], application_before_reopen["state"])
        self.assertIsNone(detail.json()["confirmation"])

    def test_pipeline_workbench_honors_clear_after_reopen_without_losing_history(self):
        workbench_url = "/profiles/fixture/pipeline-workbench"

        def item():
            response = self.client.get(workbench_url)
            self.assertEqual(response.status_code, 200, response.text)
            return next(row for row in response.json()["items"]
                        if row["application_id"] == self.application_id)

        original = self.store.application(self.application_id)
        initial = item()
        self.assertNotEqual(initial["stage"], "TRACKING")
        applied = self.client.put(self.url + "/status", json={
            "status": "INTERVIEW", "request_id": "workbench-interview"})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(item()["stage"], "TRACKING")
        self.assertEqual(item()["tracking_status"], "INTERVIEW")
        note = self.client.post(self.url + "/notes", json={
            "text": "Synthetic note retained", "request_id": "workbench-clear-note"})
        self.assertEqual(note.status_code, 201, note.text)
        clear = {"status": None, "request_id": "workbench-clear"}
        self.assertEqual(self.client.put(
            f"/profiles/other/applications/{self.application_id}/tracking/status",
            json=clear).status_code, 404)
        cleared = self.client.put(self.url + "/status", json=clear)
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertEqual(self.client.put(self.url + "/status", json=clear).json(), cleared.json())
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root,
                                            operation_mode="FIXTURE"))
        reopened = item()
        for key in ("stage", "next_action", "can_prepare"):
            self.assertEqual(reopened[key], initial[key], key)
        self.assertIsNone(reopened["tracking_status"])
        self.assertEqual(reopened["tracking_attribution"], "USER_REPORTED")
        self.assertNotEqual(reopened["fingerprint"], initial["fingerprint"])
        self.assertEqual(self.client.get(self.url).json(), cleared.json())
        self.assertEqual(self.store.application(self.application_id), original)
        other = self.client.get("/profiles/other/pipeline-workbench")
        self.assertEqual(other.status_code, 200, other.text)
        self.assertFalse(any(row["application_id"] == self.application_id
                             for row in other.json()["items"]))
        retracked = self.client.put(self.url + "/status", json={
            "status": "OFFER", "request_id": "workbench-retrack"})
        self.assertEqual(retracked.status_code, 200, retracked.text)
        self.assertEqual(item()["tracking_status"], "OFFER")
        self.assertEqual(item()["stage"], "TRACKING")

    def test_unknown_dynamic_required_field_review_survives_reopen_and_detail_read(self):
        from services.applications.mock_adapter import apply_mock
        from services.applications.preflight import latest_preflight

        with fixture_server() as origin:
            with self.store.engine.begin() as connection:
                route = connection.execute(select(m.routes).where(
                    m.routes.c.id == self.store.application(self.application_id)["route_id"]
                )).mappings().one()
                connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(
                    url=f"{origin}/ats/apply/{route['requisition']}?dynamic=unknown"))
            record_mock_slot_reviews(self.store, self.application_id, origin)

            def check():
                return None
            # This oracle verifies durable review, not subsecond browser startup.
            check.remaining_seconds = lambda: 10
            result = apply_mock(self.store, self.application_id, origin, self.root,
                                submit=True, check=check)
            self.assertEqual(result["state"], "REVIEW_REQUIRED")
            import httpx
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

        reopened = Store(f"sqlite:///{self.database.as_posix()}")
        try:
            persisted = reopened.application(self.application_id)
            report = latest_preflight(reopened, self.application_id)
            self.assertEqual(persisted["state"], "REVIEW_REQUIRED")
            self.assertIn("UNKNOWN_DYNAMIC_REQUIRED_FIELD", persisted["trace"])
            self.assertEqual(report["result"], "UNKNOWN")
            self.assertEqual(report["reason"], "UNKNOWN_DYNAMIC_REQUIRED_FIELD")
            with TestClient(create_app(reopened, "http://127.0.0.1:1", self.root,
                                       operation_mode="FIXTURE")) as client:
                detail = client.get(f"/profiles/fixture/applications/{self.application_id}")
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(detail.json()["state"], "REVIEW_REQUIRED")
            self.assertEqual(detail.json()["question_preflight"]["reason"],
                             "UNKNOWN_DYNAMIC_REQUIRED_FIELD")
        finally:
            reopened.engine.dispose()

    def test_auth_required_survives_restart_and_resumes_after_manual_mock_login(self):
        from playwright.sync_api import sync_playwright
        from services.applications.mock_adapter import apply_mock

        with fixture_server() as origin:
            with self.store.engine.begin() as connection:
                route = connection.execute(select(m.routes).where(
                    m.routes.c.id == self.store.application(self.application_id)["route_id"]
                )).mappings().one()
                connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(
                    url=f"{origin}/ats/apply/{route['requisition']}?auth_expired=true"))
            record_mock_slot_reviews(self.store, self.application_id, origin)

            paused = apply_mock(self.store, self.application_id, origin, self.root,
                                submit=True)
            self.assertEqual(paused["state"], "AUTH_REQUIRED")
            self.assertIn("AUTH_REQUIRED", paused["trace"])
            self.assertEqual(__import__("httpx").get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

            self.client.close()
            self.store.engine.dispose()
            reopened = Store(f"sqlite:///{self.database.as_posix()}")
            try:
                reopened.migrate()
                reopened.bind_workspace_mode("FIXTURE")
                with TestClient(create_app(reopened, "http://127.0.0.1:1", self.root,
                                           operation_mode="FIXTURE")) as client:
                    detail = client.get(
                        f"/profiles/fixture/applications/{self.application_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(detail.json()["state"], "AUTH_REQUIRED")
                self.assertIn("AUTH_REQUIRED", detail.json()["trace"])
                self.assertIn("NAVIGATE:COMPLETED", detail.json()["attempts"][0]["steps"])

                # The user signs into the fictional fixture manually using the
                # same private persistent browser profile that the mock adapter uses.
                with owned_profile(self.root / self.application_id / "browser-profile"), sync_playwright() as playwright:
                    context = playwright.chromium.launch_persistent_context(
                        str(self.root / self.application_id / "browser-profile"),
                        headless=True)
                    try:
                        page = context.new_page()
                        page.goto(origin + f"/ats/login/{route['requisition']}")
                        page.get_by_label("Fixture username", exact=True).fill("fixture-user")
                        page.get_by_label("Fixture password", exact=True).fill("fixture-password")
                        page.get_by_role("button", name="Sign in", exact=True).click()
                        page.wait_for_url("**/ats/apply/**")
                        self.assertTrue(any(cookie["name"] == "mock_session"
                                            for cookie in context.cookies(origin)))
                    finally:
                        context.close()

                with owned_profile(self.root / self.application_id / "browser-profile"), sync_playwright() as playwright:
                    context = playwright.chromium.launch_persistent_context(
                        str(self.root / self.application_id / "browser-profile"),
                        headless=True)
                    try:
                        self.assertTrue(any(cookie["name"] == "mock_session"
                                            for cookie in context.cookies(origin)))
                    finally:
                        context.close()

                # The same existing local mock-run action is the deliberate rerun.
                with TestClient(create_app(reopened, origin, self.root,
                                           operation_mode="FIXTURE")) as client:
                    queued = client.post(
                        f"/profiles/fixture/applications/{self.application_id}/mock-run",
                        json={"submit": True})
                self.assertEqual(queued.status_code, 202, queued.text)
                from workers.tasks import execute_operation
                with patch.dict("os.environ", {
                    "MJOBS_DATABASE_URL": f"sqlite:///{self.database.as_posix()}",
                    "MJOBS_OUTPUT_DIR": str(self.root),
                    "MJOBS_MOCK_ORIGIN": origin,
                    "MJOBS_OPERATION_MODE": "FIXTURE",
                }):
                    operation = execute_operation(queued.json()["operation_id"])
                self.assertEqual(operation["status"], "COMPLETED")
                self.assertEqual(reopened.application(self.application_id)["state"],
                                 "CONFIRMED")
                self.assertGreaterEqual(
                    len(reopened.application(self.application_id)["trace"]),
                    len(paused["trace"]))
                counts = __import__("httpx").get(origin + "/_test/request-counts").json()
                self.assertEqual(counts, {"review": 1, "submit": 1})
            finally:
                reopened.engine.dispose()

    def test_supported_manual_stages_are_listed_and_request_ids_cannot_change_meaning(self):
        stages = ["SAVED", "READY", "APPLIED", "RECRUITER_CONTACT", "INTERVIEW",
                  "TECHNICAL_INTERVIEW", "FINAL_INTERVIEW", "OFFER", "REJECTED", "WITHDRAWN"]
        for index, status in enumerate(stages):
            response = self.client.put(self.url + "/status", json={
                "status": status, "request_id": f"stage-{index}"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["status"], status)
        listed = self.client.get("/applications?profile_id=fixture")
        self.assertEqual(listed.status_code, 200, listed.text)
        row = next(item for item in listed.json()["applications"]
                   if item["id"] == self.application_id)
        self.assertEqual(row["pipeline_status"], "WITHDRAWN")
        self.assertEqual(row["pipeline_attribution"], "USER_REPORTED")

        conflict = self.client.put(self.url + "/status", json={
            "status": "OFFER", "request_id": "stage-0"})
        self.assertEqual(conflict.status_code, 422)
        note_conflict = self.client.post(self.url + "/notes", json={
            "text": "First note", "request_id": "same-event"})
        self.assertEqual(note_conflict.status_code, 201, note_conflict.text)
        reused = self.client.post(self.url + "/notes", json={
            "text": "Changed note", "request_id": "same-event"})
        self.assertEqual(reused.status_code, 422)
        final = self.client.get(self.url)
        self.assertEqual(final.json()["status"], "WITHDRAWN")
        self.assertEqual([row["text"] for row in final.json()["notes"]], ["First note"])

    def test_mock_actions_are_profile_scoped(self):
        url = f"/profiles/fixture/applications/{self.application_id}/mock-run"
        foreign = self.client.post(
            f"/profiles/other/applications/{self.application_id}/mock-run",
            json={"submit": False})
        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(self.store.count("worker_operations"), 0)
        own = self.client.post(url, json={"submit": False})
        self.assertEqual(own.status_code, 202, own.text)
        self.assertEqual(self.store.count("worker_operations"), 1)

    def test_mock_intervention_window_is_current_and_resume_is_fresh(self):
        with fixture_server() as origin:
            with self.store.engine.begin() as connection:
                connection.execute(update(m.routes).where(
                    m.routes.c.id == self.store.application(self.application_id)["route_id"]
                ).values(url=origin + "/ats/apply/B?challenge=true"))
            record_mock_slot_reviews(self.store, self.application_id, origin)

            stopped = apply_mock(self.store, self.application_id, origin, self.root,
                                 submit=True, request_id="challenge-api-initial")
            self.assertEqual(stopped["state"], "USER_INTERVENTION_REQUIRED")
            with self.store.engine.connect() as connection:
                first_attempt = connection.execute(select(m.attempts).where(
                    m.attempts.c.application_id == self.application_id
                )).mappings().one()
            self.assertEqual(first_attempt["state"], "USER_INTERVENTION_REQUIRED")
            self.assertEqual(__import__("httpx").get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

            from services.applications.manual_auth import _resolve_auth_attempt
            self.assertIsNone(_resolve_auth_attempt(
                self.store, self.application_id, "0" * 64, self.root,
                challenge_intervention=True))
            foreign = self.client.post(
                f"/profiles/other/applications/{self.application_id}/manual-auth")
            self.assertEqual(foreign.status_code, 404)

            from apps.api import manual_auth as manual_auth_api
            with patch.object(manual_auth_api, "open_mock_authentication",
                              return_value="MANUAL_AUTH_WINDOW_CLOSED") as opened:
                stale = self.client.post(
                    f"/profiles/fixture/applications/{self.application_id}/manual-auth",
                    json={"expected_attempt_id": "0" * 32})
                self.assertEqual(stale.status_code, 409)
                opened.assert_not_called()
                response = self.client.post(
                    f"/profiles/fixture/applications/{self.application_id}/manual-auth",
                    json={"expected_attempt_id": first_attempt["id"]})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["status"], "MANUAL_INTERVENTION_WINDOW_CLOSED")
            self.assertEqual(response.json()["attempt_id"], first_attempt["id"])
            self.assertTrue(opened.call_args.kwargs["challenge_intervention"])

            from playwright.sync_api import sync_playwright
            with owned_profile(self.root / self.application_id / "browser-profile"), sync_playwright() as playwright:
                context = playwright.chromium.launch_persistent_context(
                    str(self.root / self.application_id / "browser-profile"), headless=True)
                try:
                    page = context.new_page()
                    page.goto(origin + "/ats/apply/B?challenge=true")
                    page.get_by_role("button", name="Complete fictional challenge",
                                     exact=True).click()
                finally:
                    context.close()

            mock_run_url = f"/profiles/fixture/applications/{self.application_id}/mock-run"
            for payload, expected_code in [
                ({"submit": True, "request_id": "challenge-submit-denied"},
                 "APPLICATION_INTERVENTION_REQUIRES_DRY_RUN"),
                ({"submit": True}, "APPLICATION_INTERVENTION_REQUIRES_DRY_RUN"),
                ({"submit": False}, "APPLICATION_INTERVENTION_FRESH_REQUEST_REQUIRED"),
            ]:
                forbidden = self.client.post(mock_run_url, json=payload)
                self.assertEqual(forbidden.status_code, 409, forbidden.text)
                self.assertEqual(forbidden.json()["detail"]["code"], expected_code)
            with self.store.engine.connect() as connection:
                apply_operations = list(connection.execute(select(m.operations.c.id).where(
                    m.operations.c.entity_id == self.application_id,
                    m.operations.c.kind == "APPLY_MOCK")).all())
            self.assertEqual(apply_operations, [])
            self.assertEqual(self.client.get(f"{mock_run_url}s/challenge-submit-denied").status_code,
                             404)
            from services.applications.attempt_history import AttemptConflict
            from services.applications.run_requests import validate_run_operation
            with self.assertRaises(AttemptConflict) as stale_submission:
                validate_run_operation(self.store, {
                    "entity_id": self.application_id, "params": {"submit": True},
                })
            self.assertEqual(stale_submission.exception.code,
                             "APPLICATION_INTERVENTION_REQUIRES_DRY_RUN")

            request = {"submit": False, "request_id": "challenge-api-fresh"}
            resumed = self.client.post(
                f"/profiles/fixture/applications/{self.application_id}/mock-run", json=request)
            self.assertEqual(resumed.status_code, 202, resumed.text)
            from workers.tasks import execute_operation
            with patch.dict("os.environ", {
                "MJOBS_DATABASE_URL": f"sqlite:///{self.database.as_posix()}",
                "MJOBS_OUTPUT_DIR": str(self.root),
                "MJOBS_MOCK_ORIGIN": origin,
                "MJOBS_OPERATION_MODE": "FIXTURE",
            }):
                completed = execute_operation(resumed.json()["operation_id"])
            self.assertEqual(completed["status"], "COMPLETED")
            self.assertEqual(self.store.application(self.application_id)["state"],
                             "DRY_RUN_COMPLETE")
            self.assertEqual(__import__("httpx").get(origin + "/_test/request-counts").json()["submit"], 0)
            replay = self.client.post(
                f"/profiles/fixture/applications/{self.application_id}/mock-run", json=request)
            self.assertEqual(replay.status_code, 202, replay.text)
            self.assertTrue(replay.json()["replayed"])
            self.assertEqual(resumed.json()["operation_id"], replay.json()["operation_id"])

    def test_challenge_state_blocks_stale_submission_retry_and_legacy_retry(self):
        from datetime import datetime, timedelta, timezone

        from services.applications.run_requests import queue_mock_run
        from workers.operations import OperationActionError, recover_expired, retry_dead_letter
        from workers.dispatch import enqueue_operation

        stale_submit = queue_mock_run(
            self.store, "fixture", self.application_id, submit=True,
            request_id="submitted-before-challenge")
        legacy_dry_run = enqueue_operation(
            self.store, "APPLY_MOCK", self.application_id, {"submit": False})
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id
            ).values(state="USER_INTERVENTION_REQUIRED"))
            for operation_id in (stale_submit["operation_id"], legacy_dry_run):
                connection.execute(update(m.operations).where(
                    m.operations.c.id == operation_id
                ).values(state="DEAD_LETTERED", error="RETRY_LIMIT",
                         lease_expires_at=None))

        with self.assertRaisesRegex(OperationActionError,
                                    "APPLICATION_INTERVENTION_REQUIRES_DRY_RUN"):
            retry_dead_letter(self.store, stale_submit["operation_id"])
        with self.assertRaisesRegex(OperationActionError,
                                    "APPLICATION_INTERVENTION_FRESH_REQUEST_REQUIRED"):
            retry_dead_letter(self.store, legacy_dry_run)
        with self.store.engine.connect() as connection:
            self.assertEqual([connection.execute(select(m.operations.c.state).where(
                m.operations.c.id == operation_id)).scalar_one()
                for operation_id in (stale_submit["operation_id"], legacy_dry_run)],
                ["DEAD_LETTERED", "DEAD_LETTERED"])

        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == stale_submit["operation_id"]
            ).values(state="RUNNING", attempt_count=1, started_at=datetime.now(timezone.utc).isoformat(),
                     lease_expires_at=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()))
        self.assertEqual(recover_expired(self.store), 1)
        with self.store.engine.connect() as connection:
            recovered = connection.execute(select(m.operations).where(
                m.operations.c.id == stale_submit["operation_id"]
            )).mappings().one()
        self.assertEqual((recovered["state"], recovered["error"]),
                         ("BLOCKED", "APPLICATION_INTERVENTION_REQUIRES_DRY_RUN"))

    def test_concurrent_updates_allocate_a_single_ordered_history(self):
        barrier = Barrier(3)

        def update(status, request_id):
            barrier.wait(timeout=5)
            return self.client.put(self.url + "/status", json={
                "status": status, "request_id": request_id})

        updates = [("SAVED", "parallel-saved"), ("INTERVIEW", "parallel-interview"),
                   ("OFFER", "parallel-offer")]
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(update, status, request_id)
                       for status, request_id in updates]
            responses = [future.result(timeout=10) for future in futures]
        self.assertTrue(all(response.status_code == 200 for response in responses),
                        [response.text for response in responses])
        history = self.client.get(self.url).json()["history"]
        self.assertEqual([item["sequence"] for item in history], [1, 2, 3])
        self.assertEqual({item["status"] for item in history},
                         {"SAVED", "INTERVIEW", "OFFER"})
        self.assertEqual(self.client.get(self.url).json()["status"], history[-1]["status"])


class ApplicationStepTraceTests(unittest.TestCase):
    """The mock attempt trace is durable, ordered, and contains no form values."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-application-step-trace-")
        self.root = Path(self.temp.name)
        self.database = self.root / "trace.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _attempt(self, store, application_id):
        with store.engine.connect() as connection:
            rows = list(connection.execute(select(m.attempts).where(
                m.attempts.c.application_id == application_id
            ).order_by(m.attempts.c.started_at)).mappings())
        self.assertEqual(len(rows), 1)
        return dict(rows[0])

    def _prepare(self, origin):
        from services.discovery.pipeline import discover
        from services.documents.generate import prepare

        discover(self.store, origin, "fixture")
        verify_discovered_jobs(self.store)
        job = next(row for row in self.store.jobs("fixture")
                   if row["requisition"] == "B")
        application_id = prepare(self.store, job["id"], "fixture", self.root)
        record_mock_slot_reviews(self.store, application_id, origin)
        return application_id

    def test_mock_attempt_records_all_phases_in_order_without_form_values_after_reopen(self):
        from fixtures.mock_server import fixture_server
        from services.applications.mock_adapter import apply_mock
        import json

        expected = [
            "NAVIGATE:COMPLETED", "DETECT_FORM:COMPLETED",
            "UPLOAD_RESUME:COMPLETED", "FILL_CONTACT:COMPLETED",
            "FILL_LOCATION:COMPLETED", "ANSWER_STANDARD:COMPLETED",
            "ANSWER_CUSTOM:COMPLETED", "VALIDATE:COMPLETED",
            "SUBMIT:COMPLETED", "VERIFY_CONFIRMATION:COMPLETED",
        ]
        with fixture_server() as origin:
            application_id = self._prepare(origin)
            result = apply_mock(self.store, application_id, origin, self.root, submit=True)
            self.assertEqual(result["state"], "CONFIRMED")
            self.assertEqual(self.store.application(application_id)["trace"][-1],
                             "VERIFY_CONFIRMATION")
            self.store.engine.dispose()
            reopened = Store(f"sqlite:///{self.database.as_posix()}")
            try:
                reopened.migrate()
                trace = self._attempt(reopened, application_id)["steps"]
                self.assertEqual(trace, expected)
                serialized = json.dumps(trace)
                private_values = [PROFILE["name"], PROFILE["email"]]
                private_values.extend(row["text"] for row in PROFILE.get("answers", []))
                self.assertTrue(all(value not in serialized for value in private_values if value),
                                "attempt trace must not echo candidate answer or contact values")
                with TestClient(create_app(reopened, "http://127.0.0.1:1", self.root,
                                           operation_mode="FIXTURE")) as client:
                    response = client.get(
                        f"/profiles/fixture/applications/{application_id}")
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["attempts"][0]["steps"], expected)
                receipt = origin + "/ats/receipts/" + application_id
                self.assertEqual(__import__("httpx").get(receipt).json()["submission_count"], 1)
            finally:
                reopened.engine.dispose()

    def test_interrupted_contact_phase_is_persisted_as_failed_without_private_values(self):
        from fixtures.mock_server import fixture_server
        from playwright.sync_api import Locator
        from services.applications.mock_adapter import apply_mock
        from unittest.mock import patch
        import json

        with fixture_server() as origin:
            application_id = self._prepare(origin)
            original_fill = Locator.fill

            def interrupt_after_email(locator, value, *args, **kwargs):
                result = original_fill(locator, value, *args, **kwargs)
                if locator.get_attribute("name") == "email":
                    raise RuntimeError("PRIVATE_FAILURE synthetic answer=SECRET_SENTINEL")
                return result

            with patch.object(Locator, "fill", interrupt_after_email):
                with self.assertRaisesRegex(RuntimeError, "PRIVATE_FAILURE"):
                    apply_mock(self.store, application_id, origin, self.root)

            self.store.engine.dispose()
            reopened = Store(f"sqlite:///{self.database.as_posix()}")
            try:
                reopened.migrate()
                attempt = self._attempt(reopened, application_id)
                self.assertEqual(attempt["state"], "REVIEW_REQUIRED")
                self.assertIn("NAVIGATE:COMPLETED", attempt["steps"])
                self.assertIn("DETECT_FORM:COMPLETED", attempt["steps"])
                self.assertIn("UPLOAD_RESUME:COMPLETED", attempt["steps"])
                self.assertIn("FILL_CONTACT:FAILED", attempt["steps"])
                serialized = json.dumps(attempt["steps"])
                self.assertNotIn(PROFILE["email"], serialized)
                self.assertNotIn(PROFILE["name"], serialized)
                self.assertNotIn("SECRET_SENTINEL", serialized)
                self.assertEqual(__import__("httpx").get(
                    origin + "/ats/receipts/" + application_id
                ).json(), {"status": "not_found"})
            finally:
                reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
