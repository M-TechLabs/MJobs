"""Configured limits govern durable admission without performing any submission."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from sqlalchemy import func, select, update

from fixtures.mock_server import create_mock_app
from packages.domain.safety import Policy
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now, upsert
from services.applications.mock_adapter import _authorize
from services.applications import submission_admission
from services.applications.submission_admission import ROUTE_CHECKED, authorize_submission
from services.applications.attempt_history import (
    FINISHED, STARTED, _event_id, finish_attempt, input_fingerprint, input_snapshot,
)
from tests.integration.mock_admission_review_fixture import prepare_mock_admission_review
from services.company_discovery.domains import confirm_company_name
from services.dedupe.routes import route_underlying_key
from services.discovery import pipeline
from services.discovery.search_profiles import get_search_profile, save_search_profile
from services.documents.generate import prepare
from services.discovery.matching import recalculate
from tests.integration.test_spine import PROFILE
KEYS = ("MJOBS_SUBMISSION_HOURLY_LIMIT", "MJOBS_SUBMISSION_DAILY_LIMIT",
        "MJOBS_SUBMISSION_COMPANY_LIMIT")
SCORE_KEY = "MJOBS_SUBMISSION_MINIMUM_MATCH_SCORE"
ROUTE_LIMIT_KEY = "MJOBS_SUBMISSION_MAX_APPLICATION_ROUTES_PER_CANONICAL_JOB"
from tests.integration.verified_company_fixture import verify_discovered_jobs


import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


class ConfiguredSubmissionLimitTests(unittest.TestCase):
    def _new_store(self):
        store = Store(f"sqlite:///{(self.root / 'caps.db').as_posix()}")
        store.migrate()
        return store

    def _discover_fixture(self, profile_id="fixture"):
        origin = "http://127.0.0.1:18741"
        with TestClient(create_mock_app(), base_url=origin) as fixture:
            def fixture_get(request):
                self.assertEqual(request.method, "GET")
                self.assertEqual(str(request.url.copy_with(path="/", query=None)), origin + "/")
                response = fixture.get(str(request.url), follow_redirects=False)
                return httpx.Response(response.status_code, headers=dict(response.headers),
                                      content=response.content)

            with patch.object(pipeline, "SourceTransport", return_value=httpx.MockTransport(fixture_get)):
                pipeline.discover(self.store, origin, profile_id)
                verify_discovered_jobs(self.store)

    def setUp(self):
        score_environment = patch.dict(os.environ, {SCORE_KEY: "80", ROUTE_LIMIT_KEY: "2"})
        score_environment.start()
        self.addCleanup(score_environment.stop)
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-submission-caps-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = self._new_store()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self._discover_fixture()
        self.applications = []
        self._mock_attempts = {}
        self._mock_attempt_counter = 0
        for job in self.store.jobs("fixture")[:2]:
            identifier = prepare(self.store, job["id"], "fixture", self.root)
            self.store.transition(identifier, ["PREPARED"], "FILLING")
            self.store.transition(identifier, ["FILLING"], "READY_TO_SUBMIT")
            self.applications.append(identifier)
        self.assertEqual(len(self.applications), 2)

    def _prepare_mock_admission(self, identifier, *, request_suffix="admission"):
        if identifier not in self._mock_attempts:
            self._mock_attempt_counter += 1
            self._mock_attempts[identifier] = prepare_mock_admission_review(
                self.store, identifier,
                request_id=f"{request_suffix}-{self._mock_attempt_counter}",
            )
        return self._mock_attempts[identifier]

    def _link_campaign(self, identifiers, limits, *,
                       campaign_id="campaign-submission-limits"):
        save_search_profile(self.store, {
            "id": campaign_id, "profile_id": "fixture",
            "name": "Campaign submission limits", "enabled": True,
            "source_ids": [], "include_titles": ["Systems Engineer"],
            "campaign_configuration": {"limits": limits},
        })
        campaign = get_search_profile(self.store, campaign_id)
        version = campaign["criteria"]["campaign_configuration"]["configuration_version"]
        with self.store.engine.begin() as connection:
            for identifier in identifiers:
                self.store._audit(connection, identifier, "DOCUMENTS_PREPARED", {
                    "preparation_config": {
                        "campaign_id": campaign_id,
                        "campaign_configuration_version": version,
                    },
                })
        return campaign_id, version

    def _admit(self, identifier, attempt_id, *, limits):
        with patch.dict(os.environ, limits, clear=True):
            return authorize_submission(
                self.store, identifier, 100, active_attempt_id=attempt_id)

    def _finish_mock_admission(self, identifier):
        attempt_id = self._mock_attempts.pop(identifier, None)
        if attempt_id is None:
            return
        finish_attempt(self.store, attempt_id, self.store.application(identifier),
                       error=ValueError("synthetic admission fixture stops before submit"))

    def _set_match_score(self, identifier, score):
        application = self.store.application(identifier)
        with self.store.engine.begin() as connection:
            changed = connection.execute(update(m.matches).where(
                m.matches.c.job_id == application["job_id"],
                m.matches.c.profile_id == application["profile_id"],
                m.matches.c.profile_version == application["profile_version"],
            ).values(score=score))
            self.assertEqual(changed.rowcount, 1)

    def _fresh_admission(self, identifier, confidence):
        # Reopen the durable database instead of reusing an in-memory policy or
        # supplying a caller-side match score. The argument is confidence only.
        reopened = Store(self.store.url)
        try:
            current = self.store.application(identifier)
            attempt_id = (self._prepare_mock_admission(identifier)
                          if current["target"] == "MOCK" else None)
            decision = _authorize(
                reopened, identifier, confidence, active_attempt_id=attempt_id)
            state = reopened.application(identifier)["state"]
            with reopened.engine.connect() as connection:
                audits = connection.execute(select(func.count()).select_from(m.audit).where(
                    m.audit.c.entity_id == identifier, m.audit.c.action == "SUBMITTING")).scalar_one()
            return decision, state, audits
        finally:
            reopened.engine.dispose()

    def _record_mock_attempt(self, application_id, attempt_id, steps, *, state="RUNNING",
                              snapshot=None, finish=False):
        application = self.store.application(application_id)
        with self.store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"])).mappings().one())
            documents = [dict(row) for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == application_id,
                m.documents.c.version == application["document_version"])).mappings()]
        snapshot = snapshot or input_snapshot(application, route, documents, submit=True)
        started_at = now()
        fingerprint = input_fingerprint(snapshot)
        with self.store.engine.begin() as connection:
            connection.execute(m.attempts.insert().values(
                id=attempt_id, application_id=application_id, state=state,
                steps=steps, started_at=started_at))
            connection.execute(m.audit.insert().values(
                id=_event_id(STARTED, attempt_id), entity_id=application_id,
                action=STARTED, timestamp=started_at,
                payload={"schema_version": 1, "attempt_id": attempt_id,
                         "adapter": "mock-ats", "input_fingerprint": fingerprint,
                         "browser_session": identity("mock-browser-profile", application_id),
                         "snapshot": snapshot}))
            if finish:
                finished_at = now()
                finished_payload = {
                    "schema_version": 1, "attempt_id": attempt_id, "state": state,
                    "finished_at": finished_at,
                    "current_step": steps[-1].split(":", 1)[0] if steps else None,
                    "error_code": state, "confirmation": None,
                }
                connection.execute(m.audit.insert().values(
                    id=_event_id(FINISHED, attempt_id), entity_id=application_id,
                    action=FINISHED, timestamp=finished_at, payload=finished_payload))
        return application, route

    def test_persisted_score_below_default_or_configured_minimum_never_claims(self):
        identifier = self.applications[0]
        for configured, score in ((None, 79), ("90", 89), ("100", 99)):
            self._set_match_score(identifier, score)
            environment = dict.fromkeys(KEYS, "10000")
            if configured is not None:
                environment[SCORE_KEY] = configured
            with self.subTest(minimum=configured, durable_score=score), \
                    patch.dict(os.environ, environment, clear=True):
                decision, state, audits = self._fresh_admission(identifier, 100)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.reasons, ("MATCH_BELOW_THRESHOLD",))
                self.assertEqual(state, "READY_TO_SUBMIT")
                self.assertEqual(audits, 0)

    def test_configured_minimum_equality_and_above_claim_distinct_mock_applications(self):
        for identifier, score in zip(self.applications, (90, 91)):
            self._set_match_score(identifier, score)
            with self.subTest(durable_score=score), patch.dict(os.environ, {
                    **dict.fromkeys(KEYS, "10000"), SCORE_KEY: "90"}, clear=True):
                decision, state, audits = self._fresh_admission(identifier, 100)
                self.assertTrue(decision.allowed)
                self.assertEqual(decision.reasons, ())
                self.assertEqual(state, "SUBMITTING")
                self.assertEqual(audits, 1)

    def test_zero_match_minimum_keeps_the_separate_confidence_threshold(self):
        for identifier, confidence in zip(self.applications, (79, 80)):
            self._set_match_score(identifier, 0)
            with self.subTest(confidence=confidence), patch.dict(os.environ, {
                    **dict.fromkeys(KEYS, "10000"), SCORE_KEY: "0"}, clear=True):
                decision, state, audits = self._fresh_admission(identifier, confidence)
                self.assertEqual(decision.allowed, confidence == 80)
                self.assertEqual(decision.reasons, () if confidence == 80 else ("CONFIDENCE_BELOW_THRESHOLD",))
                self.assertEqual(state, "SUBMITTING" if confidence == 80 else "READY_TO_SUBMIT")
                self.assertEqual(audits, 1 if confidence == 80 else 0)

    def test_null_match_score_is_unavailable_even_when_configured_minimum_is_zero(self):
        identifier = self.applications[0]
        self._set_match_score(identifier, None)
        reopened = Store(self.store.url)

        def durable_state():
            with reopened.engine.connect() as connection:
                application = dict(connection.execute(select(m.applications).where(
                    m.applications.c.id == identifier)).mappings().one())
                match = dict(connection.execute(select(m.matches).where(
                    m.matches.c.job_id == application["job_id"],
                    m.matches.c.profile_id == application["profile_id"],
                    m.matches.c.profile_version == application["profile_version"],
                )).mappings().one())
                attempts = [dict(row) for row in connection.execute(select(m.attempts).where(
                    m.attempts.c.application_id == identifier).order_by(
                        m.attempts.c.id)).mappings()]
                operations = [dict(row) for row in connection.execute(select(m.operations).where(
                    m.operations.c.entity_id == identifier).order_by(
                        m.operations.c.id)).mappings()]
                audit = [dict(row) for row in connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == identifier).order_by(
                        m.audit.c.id)).mappings()]
            return application, match, attempts, operations, audit

        try:
            before = durable_state()
            self.assertIsNone(before[1]["score"])
            self.assertEqual(before[0]["state"], "READY_TO_SUBMIT")
            self.assertEqual(before[2], [])
            self.assertEqual(before[3], [])
            with patch.dict(os.environ, {
                    **dict.fromkeys(KEYS, "10000"), SCORE_KEY: "0",
                    ROUTE_LIMIT_KEY: "2",
            }, clear=True):
                decision = _authorize(reopened, identifier, 100)
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.reasons, ("MATCH_SCORE_UNAVAILABLE",))
            after = durable_state()
            self.assertEqual(after, before)
            self.assertEqual(after[0]["state"], "READY_TO_SUBMIT")
            self.assertEqual(after[2], [])
            self.assertEqual(after[3], [])
            self.assertFalse(any(row["action"] == "SUBMITTING" for row in after[4]))
            self.assertFalse(any(row["action"] == "LIVE_SUBMISSION_INTENT_CONSUMED"
                                 for row in after[4]))
        finally:
            reopened.engine.dispose()

    def test_zero_match_minimum_does_not_enable_real_submission_or_route_fetch(self):
        identifier = self.applications[0]
        self._set_match_score(identifier, 0)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == identifier).values(target="REAL"))
        with patch.dict(os.environ, {**dict.fromkeys(KEYS, "10000"), SCORE_KEY: "0"}, clear=True), \
                patch("services.applications.submission_admission.resolve_aggregator_redirect",
                      side_effect=AssertionError("disabled submission fetched a route")):
            decision, state, audits = self._fresh_admission(identifier, 100)
        self.assertFalse(decision.allowed)
        self.assertIn("EXTERNAL_SUBMISSION_DISABLED", decision.reasons)
        self.assertNotIn("MATCH_BELOW_THRESHOLD", decision.reasons)
        self.assertEqual(state, "READY_TO_SUBMIT")
        self.assertEqual(audits, 0)

    def test_zero_each_cap_blocks_actual_mock_admission_without_claiming(self):
        for key, reason in zip(KEYS, ("HOURLY_LIMIT_REACHED", "DAILY_LIMIT_REACHED", "COMPANY_LIMIT_REACHED")):
            with self.subTest(setting=key), patch.dict(os.environ, {
                    **dict.fromkeys(KEYS, "10000"), key: "0"}):
                decision = _authorize(self.store, self.applications[0], 100)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.reasons, (reason,))
                self.assertEqual(self.store.application(self.applications[0])["state"], "READY_TO_SUBMIT")
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(func.count()).select_from(m.audit).where(
                m.audit.c.action == "SUBMITTING")).scalar_one(), 0)

    def test_zero_canonical_job_route_cap_blocks_before_reservation(self):
        application_id = self.applications[0]
        with patch.dict(os.environ, {**dict.fromkeys(KEYS, "10000"),
                                     ROUTE_LIMIT_KEY: "0"}, clear=True):
            decision = authorize_submission(self.store, application_id, 100)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons, ("APPLICATION_ROUTE_LIMIT_REACHED",))
        self.assertEqual(self.store.application(application_id)["state"], "READY_TO_SUBMIT")
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(func.count()).select_from(m.audit).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "SUBMITTING")).scalar_one(), 0)

    def _insert_route(self, identifier, application_id, *, provider, tenant, requisition):
        application = self.store.application(application_id)
        with self.store.engine.connect() as connection:
            company_id = connection.execute(select(m.jobs.c.company_id).where(
                m.jobs.c.id == application["job_id"])).scalar_one()
        with self.store.engine.begin() as connection:
            upsert(connection, m.routes, {
                "id": identifier, "job_id": application["job_id"],
                "company_id": company_id, "provider": provider, "tenant": tenant,
                "requisition": requisition,
                "url": f"https://{tenant}.fixture.invalid/jobs/{requisition}",
            })
        return identifier

    def _reopen_for_route(self, application_id, route_id):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == application_id).values(
                    state="READY_TO_SUBMIT", route_id=route_id, submitted_at=None))

    def test_canonical_job_route_cap_counts_guarded_distinct_reservations_across_reopen(self):
        application_id = self.applications[0]
        first = self.store.application(application_id)
        first_route = first["route_id"]
        # The route table has a unique company/provider/tenant/requisition
        # key, so a second row with the same underlying route cannot exist.
        # Reopening the same route exercises the repeated-identity case.
        alias = first_route
        second = self._insert_route(
            "route-limit-second", application_id, provider="mock-ats",
            tenant="example", requisition="distinct-second")
        third = self._insert_route(
            "route-limit-third", application_id, provider="mock-ats",
            tenant="example", requisition="distinct-third")
        with self.store.engine.connect() as connection:
            third_route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == third)).mappings().one())
            application = self.store.application(application_id)
            documents = [dict(row) for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == application_id,
                m.documents.c.version == application["document_version"],
            )).mappings()]
        dry_run_id = "route-limit-dry-run"
        dry_run_time = now()
        dry_run_snapshot = input_snapshot(
            {**application, "route_id": third}, third_route, documents, submit=False)
        with self.store.engine.begin() as connection:
            connection.execute(m.attempts.insert().values(
                id=dry_run_id, application_id=application_id,
                state="DRY_RUN_COMPLETE", steps=[], started_at=dry_run_time))
            connection.execute(m.audit.insert().values(
                id=_event_id(STARTED, dry_run_id), entity_id=application_id,
                action=STARTED, timestamp=dry_run_time,
                payload={"schema_version": 1, "attempt_id": dry_run_id,
                         "input_fingerprint": input_fingerprint(dry_run_snapshot),
                         "snapshot": dry_run_snapshot}))
        with self.store.engine.begin() as connection:
            for route_id in (second, third):
                route_row = dict(connection.execute(select(m.routes).where(
                    m.routes.c.id == route_id)).mappings().one())
                connection.execute(m.application_route_choices.insert().values(
                    id=f"planned-{route_id}", application_id=application_id,
                    route_id=route_id,
                    underlying_key=route_underlying_key(route_row),
                    requested_mode="ALL_DISTINCT", state="PLANNED", created_at=now()))
        limits = {**dict.fromkeys(KEYS, "10000"), ROUTE_LIMIT_KEY: "2"}

        with patch.dict(os.environ, limits, clear=True):
            first_attempt = self._prepare_mock_admission(application_id)
            first_decision = authorize_submission(
                self.store, application_id, 100, active_attempt_id=first_attempt)
            self.assertTrue(first_decision.allowed, first_decision.reasons)
            self._finish_mock_admission(application_id)
            self._reopen_for_route(application_id, alias)
            alias_attempt = self._prepare_mock_admission(application_id)
            alias_decision = authorize_submission(
                self.store, application_id, 100, active_attempt_id=alias_attempt)
            self.assertTrue(alias_decision.allowed, alias_decision.reasons)

            self._finish_mock_admission(application_id)
            self._reopen_for_route(application_id, second)
            second_attempt = self._prepare_mock_admission(application_id)
            reopened = Store(self.store.url)
            try:
                second_decision = authorize_submission(
                    reopened, application_id, 100, active_attempt_id=second_attempt)
                self.assertTrue(second_decision.allowed, second_decision.reasons)
            finally:
                reopened.engine.dispose()

            self._finish_mock_admission(application_id)
            self._reopen_for_route(application_id, third)
            third_attempt = self._prepare_mock_admission(application_id)
            reopened = Store(self.store.url)
            try:
                blocked = authorize_submission(
                    reopened, application_id, 100, active_attempt_id=third_attempt)
                self.assertFalse(blocked.allowed)
                self.assertEqual(blocked.reasons, ("APPLICATION_ROUTE_LIMIT_REACHED",))
                self.assertEqual(reopened.application(application_id)["state"], "READY_TO_SUBMIT")
                with reopened.engine.connect() as connection:
                    receipts = connection.execute(select(m.audit.c.payload).where(
                        m.audit.c.entity_id == application_id,
                        m.audit.c.action == "SUBMITTING").order_by(
                            m.audit.c.timestamp, m.audit.c.id)).scalars().all()
                self.assertEqual(len(receipts), 3)
                digests = [row["route_key_sha256"] for row in receipts]
                self.assertEqual(digests[0], digests[1])
                self.assertNotEqual(digests[0], digests[2])
                self.assertTrue(all("underlying_key" not in row for row in receipts))
            finally:
                reopened.engine.dispose()

    def test_current_validated_mock_attempt_is_bound_to_atomic_route_reservation(self):
        application_id = self.applications[0]
        attempt_id = self._prepare_mock_admission(application_id)
        with patch.dict(os.environ, {**dict.fromkeys(KEYS, "10000"), ROUTE_LIMIT_KEY: "1"},
                        clear=True):
            decision = authorize_submission(
                self.store, application_id, 100, active_attempt_id=attempt_id)
        self.assertTrue(decision.allowed, decision.reasons)
        self.assertEqual(self.store.application(application_id)["state"], "SUBMITTING")
        with self.store.engine.connect() as connection:
            receipt = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "SUBMITTING")).scalar_one()
        self.assertEqual(receipt["schema_version"], 2)
        self.assertEqual(receipt["attempt_id"], attempt_id)
        self.assertEqual(set(receipt), {
            "provider", "schema_version", "profile_id", "job_id", "route_id",
            "route_key_sha256", "attempt_id"})

        reopened = Store(self.store.url)
        try:
            current = reopened.application(application_id)
            with reopened.engine.connect() as connection:
                job = dict(connection.execute(select(m.jobs).where(
                    m.jobs.c.id == current["job_id"])).mappings().one())
                reservations, digest = submission_admission._route_limit_history(
                    connection, current, job)
            self.assertIsNotNone(reservations)
            self.assertEqual(reservations, {receipt["route_key_sha256"]})
            self.assertEqual(digest, receipt["route_key_sha256"])
        finally:
            reopened.engine.dispose()

    def test_unknown_active_attempt_id_does_not_hide_running_history(self):
        application_id = self.applications[0]
        self._record_mock_attempt(application_id, "b" * 32, ["VALIDATE:COMPLETED"])
        with patch.dict(os.environ, {**dict.fromkeys(KEYS, "10000"), ROUTE_LIMIT_KEY: "1"},
                        clear=True):
            decision = authorize_submission(
                self.store, application_id, 100, active_attempt_id="c" * 32)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons,
                         ("APPLICATION_ROUTE_LIMIT_HISTORY_UNAVAILABLE",))
        self.assertEqual(self.store.application(application_id)["state"], "READY_TO_SUBMIT")

    def test_foreign_application_attempt_cannot_be_suppressed(self):
        application_id, foreign_application_id = self.applications
        foreign_attempt_id = "3" * 32
        self._record_mock_attempt(
            foreign_application_id, foreign_attempt_id, ["VALIDATE:COMPLETED"])
        with patch.dict(os.environ, {**dict.fromkeys(KEYS, "10000"), ROUTE_LIMIT_KEY: "1"},
                        clear=True):
            decision = authorize_submission(
                self.store, application_id, 100,
                active_attempt_id=foreign_attempt_id)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons,
                         ("APPLICATION_ROUTE_LIMIT_HISTORY_UNAVAILABLE",))
        self.assertEqual(self.store.application(application_id)["state"], "READY_TO_SUBMIT")

    def test_active_mock_attempt_must_match_the_current_route(self):
        application_id = self.applications[0]
        alternate_id = self._insert_route(
            "active-attempt-stale-route", application_id, provider="fixture-ats",
            tenant="fixture-tenant", requisition="stale-active-route")
        application = self.store.application(application_id)
        with self.store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == alternate_id)).mappings().one())
            documents = [dict(row) for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == application_id,
                m.documents.c.version == application["document_version"])).mappings()]
        stale_route_application = {**application, "route_id": alternate_id}
        stale_route_snapshot = input_snapshot(
            stale_route_application, route, documents, submit=True)
        self._assert_active_attempt_rejected(
            "4" * 32, ["VALIDATE:COMPLETED"], stale_route_snapshot)

    def _assert_active_attempt_rejected(self, attempt_id, steps, snapshot=None):
        application_id = self.applications[0]
        self._record_mock_attempt(application_id, attempt_id, steps, snapshot=snapshot)
        with patch.dict(os.environ, {**dict.fromkeys(KEYS, "10000"), ROUTE_LIMIT_KEY: "1"},
                        clear=True):
            decision = authorize_submission(
                self.store, application_id, 100, active_attempt_id=attempt_id)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons,
                         ("APPLICATION_ROUTE_LIMIT_HISTORY_UNAVAILABLE",))
        self.assertEqual(self.store.application(application_id)["state"], "READY_TO_SUBMIT")

    def test_active_mock_attempt_requires_current_profile_revision(self):
        application_id = self.applications[0]
        application = self.store.application(application_id)
        with self.store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"])).mappings().one())
            documents = [dict(row) for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == application_id,
                m.documents.c.version == application["document_version"])).mappings()]
        stale_snapshot = input_snapshot(application, route, documents, submit=True)
        stale_snapshot["profile_version"] = "stale-profile-version"
        self._assert_active_attempt_rejected("d" * 32, ["VALIDATE:COMPLETED"], stale_snapshot)

    def test_active_mock_attempt_requires_completed_validation_marker(self):
        self._assert_active_attempt_rejected("e" * 32, [])

    def test_active_mock_attempt_with_submit_marker_is_not_suppressed(self):
        self._assert_active_attempt_rejected(
            "f" * 32, ["VALIDATE:COMPLETED", "SUBMIT:STARTED"])

    def test_terminal_unsent_attempt_requires_bound_finish_and_no_submit_step(self):
        application_id = self.applications[0]
        terminal_id = "1" * 32
        self._record_mock_attempt(
            application_id, terminal_id, ["VALIDATE:COMPLETED"],
            state="REVIEW_REQUIRED", finish=True)
        with self.store.engine.connect() as connection:
            application = self.store.application(application_id)
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == application["job_id"])).mappings().one())
            reservations, digest = submission_admission._route_limit_history(
                connection, application, job)
        self.assertEqual(reservations, set())
        self.assertIsNotNone(digest)

    def test_post_submit_attempt_without_matching_reservation_stays_blocked(self):
        application_id = self.applications[0]
        attempt_id = "2" * 32
        self._record_mock_attempt(
            application_id, attempt_id, ["VALIDATE:COMPLETED", "SUBMIT:STARTED"],
            state="REVIEW_REQUIRED", finish=True)
        with self.store.engine.connect() as connection:
            application = self.store.application(application_id)
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == application["job_id"])).mappings().one())
            reservations, digest = submission_admission._route_limit_history(
                connection, application, job)
        self.assertIsNone(reservations)
        self.assertIsNone(digest)

    def test_schema_two_receipt_must_bind_the_attempts_exact_route_id(self):
        application_id = self.applications[0]
        application = self.store.application(application_id)
        with self.store.engine.connect() as connection:
            current_route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"])).mappings().one())
        alias_id = self._insert_route(
            "v2-receipt-route-alias", application_id, provider="fixture-alias",
            tenant="alias-tenant", requisition=current_route["requisition"])
        with self.store.engine.connect() as connection:
            alias_route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == alias_id)).mappings().one())
        self.assertEqual(submission_admission._route_digest(current_route),
                         submission_admission._route_digest(alias_route))
        attempt_id = "5" * 32
        self._record_mock_attempt(
            application_id, attempt_id, ["SUBMIT:STARTED"])
        with self.store.engine.begin() as connection:
            self.store._audit(connection, application_id, "SUBMITTING", {
                "provider": "mock-ats", "schema_version": 2,
                "profile_id": application["profile_id"],
                "job_id": application["job_id"], "route_id": alias_id,
                "route_key_sha256": submission_admission._route_digest(alias_route),
                "attempt_id": attempt_id,
            })
        with self.store.engine.connect() as connection:
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == application["job_id"])).mappings().one())
            reservations, digest = submission_admission._route_limit_history(
                connection, application, job)
        self.assertIsNone(reservations)
        self.assertIsNone(digest)

    def test_mixed_v1_other_owner_and_v2_exact_attempt_history_is_preserved(self):
        application_id = self.applications[0]
        application = self.store.application(application_id)
        old_attempt_id = "6" * 32
        self._record_mock_attempt(
            application_id, old_attempt_id, ["SUBMIT:STARTED"])
        with self.store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"])).mappings().one())
        old_receipt = {
            "provider": "mock-ats", "schema_version": 2,
            "profile_id": application["profile_id"], "job_id": application["job_id"],
            "route_id": application["route_id"],
            "route_key_sha256": submission_admission._route_digest(route),
            "attempt_id": old_attempt_id,
        }
        with self.store.engine.begin() as connection:
            self.store._audit(connection, application_id, "SUBMITTING", old_receipt)

        other_profile = {
            **PROFILE, "id": "fixture-route-history-second-profile",
            "email": "route-history-second@example.test",
            "answers": [dict(row) for row in PROFILE["answers"]],
            "facts": [dict(row) for row in PROFILE["facts"]],
        }
        self.store.save_profile(other_profile)
        # Postings are already bound to verified company feeds; re-discovery would
        # rewrite their source, so the second profile reuses the same verified jobs.
        other_application_id = prepare(
            self.store, application["job_id"], other_profile["id"], self.root)
        self.store.transition(other_application_id, ["PREPARED"], "FILLING")
        self.store.transition(other_application_id, ["FILLING"], "READY_TO_SUBMIT")

        active_attempt_id = "7" * 32
        self._record_mock_attempt(
            application_id, active_attempt_id, ["VALIDATE:COMPLETED"])
        other_application = self.store.application(other_application_id)
        self.assertEqual(other_application["job_id"], application["job_id"])
        with self.store.engine.connect() as connection:
            other_route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == other_application["route_id"])).mappings().one())
        other_digest = submission_admission._route_digest(other_route)
        with self.store.engine.begin() as connection:
            self.store._audit(connection, other_application_id, "SUBMITTING", {
                "provider": "mock-ats", "schema_version": 1,
                "profile_id": other_application["profile_id"],
                "job_id": other_application["job_id"],
                "route_id": other_application["route_id"],
                "route_key_sha256": other_digest,
            })
        with self.store.engine.connect() as connection:
            current = self.store.application(application_id)
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == application["job_id"])).mappings().one())
            reservations, digest = submission_admission._route_limit_history(
                connection, current, job, active_attempt_id=active_attempt_id)
        self.assertIsNotNone(reservations)
        self.assertEqual(reservations,
                         {old_receipt["route_key_sha256"], other_digest})
        self.assertEqual(digest, old_receipt["route_key_sha256"])


    def test_legacy_submission_reservation_falls_back_to_bound_attempt_snapshot(self):
        application_id = self.applications[0]
        application = self.store.application(application_id)
        first_route_id = application["route_id"]
        with self.store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == first_route_id)).mappings().one())
            documents = [dict(row) for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == application_id,
                m.documents.c.version == application["document_version"],
            )).mappings()]
        legacy_time = now()
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id="legacy-submitting-route-receipt", entity_id=application_id,
                action="SUBMITTING", timestamp=legacy_time,
                payload={"provider": "mock-ats"}))
        attempt_id = "legacy-submission-attempt"
        attempt_time = now()
        snapshot = input_snapshot(application, route, documents, submit=True)
        fingerprint = input_fingerprint(snapshot)
        with self.store.engine.begin() as connection:
            connection.execute(m.attempts.insert().values(
                id=attempt_id, application_id=application_id, state="CONFIRMED",
                steps=[], started_at=attempt_time))
            connection.execute(m.audit.insert().values(
                id=_event_id(STARTED, attempt_id), entity_id=application_id,
                action=STARTED, timestamp=attempt_time,
                payload={"schema_version": 1, "attempt_id": attempt_id,
                         "input_fingerprint": fingerprint, "snapshot": snapshot}))
        # This route identity already has its own unique row. Reuse it for the
        # same-key legacy fallback check rather than inserting a forbidden
        # duplicate company/provider/tenant/requisition tuple.
        alias = first_route_id
        distinct = self._insert_route(
            "legacy-route-limit-distinct", application_id, provider="fixture-ats",
            tenant="fixture-tenant", requisition="legacy-distinct")

        with patch.dict(os.environ, {**dict.fromkeys(KEYS, "10000"), ROUTE_LIMIT_KEY: "1"},
                        clear=True):
            self._reopen_for_route(application_id, alias)
            current_attempt = self._prepare_mock_admission(application_id)
            alias_decision = authorize_submission(
                self.store, application_id, 100, active_attempt_id=current_attempt)
            self.assertTrue(alias_decision.allowed, alias_decision.reasons)

            self._finish_mock_admission(application_id)
            self._reopen_for_route(application_id, distinct)
            blocked = authorize_submission(self.store, application_id, 100)
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.reasons, ("APPLICATION_ROUTE_LIMIT_REACHED",))
        self.assertEqual(self.store.application(application_id)["state"], "READY_TO_SUBMIT")

    def test_legacy_finalized_dry_run_without_start_receipt_does_not_consume_route_cap(self):
        application_id = self.applications[0]
        with self.store.engine.begin() as connection:
            connection.execute(m.attempts.insert().values(
                id="legacy-dry-run-without-start-receipt",
                application_id=application_id, state="DRY_RUN_COMPLETE",
                steps=[], started_at=now()))

        with patch.dict(os.environ, {**dict.fromkeys(KEYS, "10000"), ROUTE_LIMIT_KEY: "1"},
                        clear=True):
            attempt_id = self._prepare_mock_admission(application_id)
            decision = authorize_submission(
                self.store, application_id, 100, active_attempt_id=attempt_id)
        self.assertTrue(decision.allowed, decision.reasons)
        self.assertEqual(self.store.application(application_id)["state"], "SUBMITTING")
        with self.store.engine.connect() as connection:
            receipts = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "SUBMITTING")).scalars().all()
        self.assertEqual(len(receipts), 1)
        self.assertIn("route_key_sha256", receipts[0])

    def test_unbound_legacy_submission_receipt_blocks_instead_of_freeing_capacity(self):
        application_id = self.applications[0]
        distinct = self._insert_route(
            "unknown-legacy-route-limit-distinct", application_id, provider="fixture-ats",
            tenant="fixture-tenant", requisition="unknown-legacy-distinct")
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id="unbound-legacy-submitting-route-receipt", entity_id=application_id,
                action="SUBMITTING", timestamp=now(), payload={"provider": "mock-ats"}))
        self._reopen_for_route(application_id, distinct)

        with patch.dict(os.environ, {**dict.fromkeys(KEYS, "10000"), ROUTE_LIMIT_KEY: "2"},
                        clear=True):
            blocked = authorize_submission(self.store, application_id, 100)
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.reasons,
                         ("APPLICATION_ROUTE_LIMIT_HISTORY_UNAVAILABLE",))
        self.assertEqual(self.store.application(application_id)["state"], "READY_TO_SUBMIT")

    def test_concurrent_admissions_share_one_transactional_route_receipt(self):
        application_id = self.applications[0]
        attempt_id = self._prepare_mock_admission(application_id)
        limits = {**dict.fromkeys(KEYS, "10000"), ROUTE_LIMIT_KEY: "1"}
        start = Barrier(2, timeout=5)

        def contend():
            start.wait()
            return authorize_submission(self.store, application_id, 100,
                                        active_attempt_id=attempt_id)

        with patch.dict(os.environ, limits, clear=True):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [future.result(timeout=30) for future in (
                    pool.submit(contend), pool.submit(contend))]
        self.assertEqual(sum(result.allowed for result in results), 1)
        self.assertEqual(
            sorted(reason for result in results if not result.allowed
                   for reason in result.reasons),
            ["INVALID_SUBMISSION_STATE"],
        )
        reopened = Store(self.store.url)
        try:
            self.assertEqual(reopened.application(application_id)["state"], "SUBMITTING")
            with reopened.engine.connect() as connection:
                receipts = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == "SUBMITTING")).scalars().all()
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]["profile_id"], "fixture")
            self.assertEqual(receipts[0]["job_id"],
                             reopened.application(application_id)["job_id"])
        finally:
            reopened.engine.dispose()

    def test_canonical_job_route_cap_serializes_distinct_profiles(self):
        first_id = self.applications[0]
        first = self.store.application(first_id)
        second_profile = {**PROFILE, "id": "fixture-route-cap-second",
                          "email": "route-cap-second@example.test"}
        self.store.save_profile(second_profile)
        job = self.store.job(first["job_id"])
        confirm_company_name(self.store, job["company_id"], job["company"],
                             profile_id=second_profile["id"], job_id=job["id"])
        second_id = prepare(self.store, first["job_id"], second_profile["id"], self.root)
        self.store.transition(second_id, ["PREPARED"], "FILLING")
        self.store.transition(second_id, ["FILLING"], "READY_TO_SUBMIT")
        recalculate(self.store, second_profile["id"])
        first = self.store.application(first_id)
        second = self.store.application(second_id)
        self.assertEqual(first["job_id"], second["job_id"])
        self.assertNotEqual(first["profile_id"], second["profile_id"])
        self.assertEqual({first["target"], second["target"]}, {"MOCK"})
        second_route = self._insert_route(
            "route-limit-second-profile-distinct", second_id,
            provider="mock-ats", tenant="example",
            requisition="second-profile-distinct")
        self._reopen_for_route(second_id, second_route)
        self._set_match_score(first_id, 90)
        self._set_match_score(second_id, 90)

        attempt_ids = {
            identifier: self._prepare_mock_admission(identifier)
            for identifier in (first_id, second_id)
        }

        def contend(identifier):
            start.wait()
            return authorize_submission(self.store, identifier, 100,
                                        active_attempt_id=attempt_ids[identifier])

        with patch.dict(os.environ, {**dict.fromkeys(KEYS, "10000"),
                                     ROUTE_LIMIT_KEY: "1"}, clear=True):
            # Both currently-running attempts are unresolved relative to the
            # other's route history. The safe result is fail-closed, not a
            # fabricated winner selected from ambiguous active work.
            start = Barrier(2, timeout=5)
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = {identifier: pool.submit(contend, identifier)
                           for identifier in (first_id, second_id)}
                racing = {identifier: future.result(timeout=30)
                          for identifier, future in futures.items()}
            self.assertTrue(all(not decision.allowed for decision in racing.values()))
            self.assertTrue(all(decision.reasons == (
                "APPLICATION_ROUTE_LIMIT_HISTORY_UNAVAILABLE",)
                for decision in racing.values()))
            self._finish_mock_admission(first_id)
            self._finish_mock_admission(second_id)

            # Once those attempts have durable terminal no-submit receipts, a
            # new exact attempt can reserve the first distinct route. The
            # second profile then observes that durable reservation and is
            # denied by the actual per-canonical-job cap.
            first_attempt = self._prepare_mock_admission(first_id)
            first_decision = authorize_submission(
                self.store, first_id, 100, active_attempt_id=first_attempt)
            self.assertTrue(first_decision.allowed, first_decision.reasons)
            self._finish_mock_admission(first_id)

            second_attempt = self._prepare_mock_admission(second_id)
            second_decision = authorize_submission(
                self.store, second_id, 100, active_attempt_id=second_attempt)
        self.assertFalse(second_decision.allowed)
        self.assertEqual(second_decision.reasons,
                         ("APPLICATION_ROUTE_LIMIT_REACHED",))
        reopened = Store(self.store.url)
        try:
            with reopened.engine.connect() as connection:
                rows = connection.execute(select(
                    m.applications.c.id, m.applications.c.state,
                    m.applications.c.profile_id,
                ).where(m.applications.c.job_id == first["job_id"])
                    .order_by(m.applications.c.id)).all()
                receipts = connection.execute(select(
                    m.audit.c.entity_id, m.audit.c.payload,
                ).where(m.audit.c.entity_id.in_((first_id, second_id)),
                        m.audit.c.action == "SUBMITTING")).all()
            self.assertEqual(len(rows), 2)
            self.assertEqual({row[1] for row in rows}, {"READY_TO_SUBMIT", "SUBMITTING"})
            self.assertEqual(len({row[2] for row in rows}), 2)
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0][0], first_id)
            self.assertEqual(receipts[0][1]["job_id"], first["job_id"])
            self.assertEqual(receipts[0][1]["profile_id"],
                             self.store.application(receipts[0][0])["profile_id"])
        finally:
            reopened.engine.dispose()

    def test_configured_hourly_cap_serializes_two_distinct_application_admissions(self):
        self._assert_concurrent_admissions(KEYS[0], "HOURLY_LIMIT_REACHED")

    def test_configured_daily_cap_serializes_admissions_across_companies(self):
        self._assert_concurrent_admissions(KEYS[1], "DAILY_LIMIT_REACHED", distinct_companies=True)

    def test_configured_company_cap_serializes_distinct_jobs_at_one_company(self):
        self._assert_concurrent_admissions(KEYS[2], "COMPANY_LIMIT_REACHED")

    def _assert_concurrent_admissions(self, limit_key, expected_reason, *, distinct_companies=False):
        applications = [self.store.application(identifier) for identifier in self.applications]
        self.assertEqual({row["profile_id"] for row in applications}, {"fixture"})
        self.assertEqual({row["target"] for row in applications}, {"MOCK"})
        self.assertEqual({row["state"] for row in applications}, {"READY_TO_SUBMIT"})
        job_ids = {row["job_id"] for row in applications}
        self.assertEqual(len(job_ids), 2)
        with self.store.engine.begin() as connection:
            if distinct_companies:
                upsert(connection, m.companies, {
                    "id": "second-fixture-company",
                    "name": "Second Fictional Company",
                    "domain": "http://second.fixture.test",
                })
                connection.execute(update(m.jobs).where(
                    m.jobs.c.id == applications[1]["job_id"]
                ).values(company_id="second-fixture-company"))
                connection.execute(update(m.routes).where(
                    m.routes.c.job_id == applications[1]["job_id"]
                ).values(company_id="second-fixture-company"))
            company_ids = set(connection.execute(select(m.jobs.c.company_id).where(
                m.jobs.c.id.in_(job_ids))).scalars())
        self.assertNotIn(None, company_ids)
        self.assertEqual(len(company_ids), 2 if distinct_companies else 1)

        start = Barrier(2, timeout=5)

        def contend(identifier):
            start.wait()
            return authorize_submission(self.store, identifier, 100,
                                        active_attempt_id=attempt_ids[identifier])

        limits = {**dict.fromkeys(KEYS, "10000"), limit_key: "1"}
        attempt_ids = {
            identifier: self._prepare_mock_admission(identifier)
            for identifier in self.applications
        }
        with (
            patch.dict(os.environ, limits),
            patch.object(submission_admission, "resolve_aggregator_redirect",
                         side_effect=AssertionError("Unexpected route check")) as route_check,
            patch.object(httpx.Client, "send",
                         side_effect=AssertionError("Unexpected HTTP request")) as http_send,
            patch("socket.socket", side_effect=AssertionError("Unexpected Python socket")) as socket_open,
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                contenders = {identifier: pool.submit(contend, identifier) for identifier in self.applications}
                decisions = {identifier: future.result(timeout=30) for identifier, future in contenders.items()}
            route_check.assert_not_called()
            http_send.assert_not_called()
            socket_open.assert_not_called()

        self.assertEqual(sum(decision.allowed for decision in decisions.values()), 1)
        winner = next(identifier for identifier, decision in decisions.items() if decision.allowed)
        loser = next(identifier for identifier, decision in decisions.items() if not decision.allowed)
        self.assertEqual(decisions[loser].reasons, (expected_reason,))
        reopened = Store(self.store.url)
        try:
            claimed = reopened.application(winner)
            denied = reopened.application(loser)
            self.assertEqual(claimed["state"], "SUBMITTING")
            self.assertIsNotNone(claimed["submitted_at"])
            self.assertEqual(denied["state"], "READY_TO_SUBMIT")
            self.assertIsNone(denied["submitted_at"])
            with reopened.engine.connect() as connection:
                admission_events = connection.execute(select(m.audit.c.entity_id, m.audit.c.action).where(
                    m.audit.c.action.in_(("SUBMITTING", ROUTE_CHECKED)))).all()
            self.assertEqual(admission_events, [(winner, "SUBMITTING")])
        finally:
            reopened.engine.dispose()

    def test_campaign_hourly_cap_denies_second_submission_admission(self):
        self._link_campaign(self.applications, {"hourly": 1})
        attempt_ids = {
            identifier: self._prepare_mock_admission(identifier)
            for identifier in self.applications
        }
        limits = dict.fromkeys(KEYS, "10000")
        first = self._admit(
            self.applications[0], attempt_ids[self.applications[0]], limits=limits)
        second = self._admit(
            self.applications[1], attempt_ids[self.applications[1]], limits=limits)
        self.assertTrue(first.allowed, first.reasons)
        self.assertEqual(first.reasons, ())
        self.assertFalse(second.allowed)
        self.assertEqual(second.reasons, ("HOURLY_LIMIT_REACHED",))
        self.assertEqual(self.store.application(self.applications[0])["state"], "SUBMITTING")
        self.assertEqual(self.store.application(self.applications[1])["state"], "READY_TO_SUBMIT")

    def test_campaign_daily_cap_denies_second_submission_admission(self):
        self._link_campaign(self.applications, {"daily": 1})
        attempt_ids = {
            identifier: self._prepare_mock_admission(identifier)
            for identifier in self.applications
        }
        limits = dict.fromkeys(KEYS, "10000")
        first = self._admit(
            self.applications[0], attempt_ids[self.applications[0]], limits=limits)
        second = self._admit(
            self.applications[1], attempt_ids[self.applications[1]], limits=limits)
        self.assertTrue(first.allowed, first.reasons)
        self.assertFalse(second.allowed)
        self.assertEqual(second.reasons, ("DAILY_LIMIT_REACHED",))
        self.assertEqual(self.store.application(self.applications[0])["state"], "SUBMITTING")
        self.assertEqual(self.store.application(self.applications[1])["state"], "READY_TO_SUBMIT")

    def test_campaign_limits_cannot_raise_stricter_global_submission_caps(self):
        self._link_campaign(
            self.applications, {"hourly": 50, "daily": 50, "company": 50})
        attempt_ids = {
            identifier: self._prepare_mock_admission(identifier)
            for identifier in self.applications
        }
        limits = {**dict.fromkeys(KEYS, "10000"), KEYS[1]: "1"}
        first = self._admit(
            self.applications[0], attempt_ids[self.applications[0]], limits=limits)
        second = self._admit(
            self.applications[1], attempt_ids[self.applications[1]], limits=limits)
        self.assertTrue(first.allowed, first.reasons)
        self.assertFalse(second.allowed)
        self.assertEqual(second.reasons, ("DAILY_LIMIT_REACHED",))
        self.assertEqual(self.store.application(self.applications[1])["state"], "READY_TO_SUBMIT")

    def test_campaign_hourly_cap_serializes_distinct_concurrent_admissions(self):
        self._assert_concurrent_campaign_admissions(
            {"hourly": 1}, "HOURLY_LIMIT_REACHED")

    def test_campaign_daily_cap_serializes_distinct_concurrent_admissions(self):
        self._assert_concurrent_campaign_admissions(
            {"daily": 1}, "DAILY_LIMIT_REACHED")

    def _assert_concurrent_campaign_admissions(self, campaign_limits, expected_reason):
        self._link_campaign(self.applications, campaign_limits)
        attempt_ids = {
            identifier: self._prepare_mock_admission(identifier)
            for identifier in self.applications
        }
        start = Barrier(2, timeout=5)

        def contend(identifier):
            start.wait()
            return authorize_submission(
                self.store, identifier, 100, active_attempt_id=attempt_ids[identifier])

        limits = dict.fromkeys(KEYS, "10000")
        with (
            patch.dict(os.environ, limits, clear=True),
            patch.object(submission_admission, "resolve_aggregator_redirect",
                         side_effect=AssertionError("Unexpected route check")) as route_check,
            patch.object(httpx.Client, "send",
                         side_effect=AssertionError("Unexpected HTTP request")) as http_send,
            patch("socket.socket", side_effect=AssertionError("Unexpected Python socket")) as socket_open,
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                contenders = {
                    identifier: pool.submit(contend, identifier)
                    for identifier in self.applications
                }
                decisions = {
                    identifier: future.result(timeout=30)
                    for identifier, future in contenders.items()
                }
            route_check.assert_not_called()
            http_send.assert_not_called()
            socket_open.assert_not_called()
        self.assertEqual(sum(decision.allowed for decision in decisions.values()), 1)
        winner = next(i for i, decision in decisions.items() if decision.allowed)
        loser = next(i for i, decision in decisions.items() if not decision.allowed)
        self.assertEqual(decisions[loser].reasons, (expected_reason,))
        reopened = Store(self.store.url)
        try:
            self.assertEqual(reopened.application(winner)["state"], "SUBMITTING")
            self.assertEqual(reopened.application(loser)["state"], "READY_TO_SUBMIT")
            with reopened.engine.connect() as connection:
                events = connection.execute(select(m.audit.c.entity_id, m.audit.c.action).where(
                    m.audit.c.action.in_(("SUBMITTING", ROUTE_CHECKED)))).all()
            self.assertEqual(events, [(winner, "SUBMITTING")])
        finally:
            reopened.engine.dispose()

    def test_campaign_policy_failure_denies_admission_without_claiming(self):
        self._link_campaign(self.applications, {"hourly": 1})
        attempt_ids = {
            identifier: self._prepare_mock_admission(identifier)
            for identifier in self.applications
        }
        save_search_profile(self.store, {
            "id": "campaign-submission-limits", "profile_id": "fixture",
            "name": "Campaign submission limits", "enabled": True,
            "campaign_configuration": {"limits": {"hourly": 2}},
        })
        changed = self._admit(
            self.applications[0], attempt_ids[self.applications[0]],
            limits=dict.fromkeys(KEYS, "10000"),
        )
        self.assertFalse(changed.allowed)
        self.assertEqual(changed.reasons, ("APPLICATION_CAMPAIGN_POLICY_CHANGED",))
        self.assertEqual(self.store.application(self.applications[0])["state"], "READY_TO_SUBMIT")

        save_search_profile(self.store, {
            "id": "campaign-submission-limits", "profile_id": "fixture",
            "name": "Campaign submission limits", "enabled": False,
        })
        disabled = self._admit(
            self.applications[1], attempt_ids[self.applications[1]],
            limits=dict.fromkeys(KEYS, "10000"),
        )
        self.assertFalse(disabled.allowed)
        self.assertEqual(disabled.reasons, ("APPLICATION_CAMPAIGN_POLICY_UNAVAILABLE",))
        self.assertEqual(self.store.application(self.applications[1])["state"], "READY_TO_SUBMIT")
        with self.store.engine.connect() as connection:
            submitted = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id.in_(self.applications),
                m.audit.c.action.in_(("SUBMITTING", ROUTE_CHECKED)),
            )).all()
        self.assertEqual(submitted, [])

    def test_malformed_campaign_limits_fail_closed_at_submission_admission(self):
        self._link_campaign([self.applications[0]], {"hourly": 1})
        attempt_id = self._prepare_mock_admission(self.applications[0])
        with self.store.engine.begin() as connection:
            criteria = dict(connection.execute(select(m.search_profiles.c.criteria).where(
                m.search_profiles.c.id == "campaign-submission-limits",
            )).scalar_one())
            configuration = dict(criteria["campaign_configuration"])
            configuration["limits"] = {"hourly": 0}
            criteria["campaign_configuration"] = configuration
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.id == "campaign-submission-limits",
            ).values(criteria=criteria))
        denied = self._admit(
            self.applications[0], attempt_id, limits=dict.fromkeys(KEYS, "10000"))
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reasons, ("APPLICATION_CAMPAIGN_POLICY_INVALID",))
        self.assertEqual(self.store.application(self.applications[0])["state"], "READY_TO_SUBMIT")
        with self.store.engine.connect() as connection:
            submitted = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.applications[0],
                m.audit.c.action.in_(("SUBMITTING", ROUTE_CHECKED)),
            )).all()
        self.assertEqual(submitted, [])

    def test_configured_caps_use_rolling_and_company_daily_durable_counters(self):
        first, second = (self.store.application(identifier) for identifier in self.applications)
        with self.store.engine.begin() as connection:
            company_id = connection.execute(select(m.jobs.c.company_id).where(
                m.jobs.c.id == first["job_id"])).scalar_one()
            connection.execute(update(m.jobs).where(m.jobs.c.id == second["job_id"]).values(
                company_id=company_id))
        for key, age, reason in (
                (KEYS[0], timedelta(minutes=30), "HOURLY_LIMIT_REACHED"),
                (KEYS[1], timedelta(hours=2), "DAILY_LIMIT_REACHED"),
                (KEYS[2], timedelta(hours=2), "COMPANY_LIMIT_REACHED")):
            with self.subTest(setting=key):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.applications).where(
                        m.applications.c.id == first["id"]).values(
                            state="CONFIRMED", submitted_at=(datetime.now(timezone.utc) - age).isoformat()))
                with patch.dict(os.environ, {**dict.fromkeys(KEYS, "10000"), key: "1"}):
                    attempt_id = self._prepare_mock_admission(second["id"])
                    decision = authorize_submission(
                        self.store, second["id"], 100, active_attempt_id=attempt_id)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.reasons, (reason,))
                self.assertEqual(self.store.application(second["id"])["state"], "READY_TO_SUBMIT")

    def test_explicit_internal_policy_retains_existing_override_semantics(self):
        self._set_match_score(self.applications[0], 80)
        with patch.dict(os.environ, {**dict.fromkeys(KEYS, "0"), SCORE_KEY: "100"}):
            attempt_id = self._prepare_mock_admission(self.applications[0])
            decision = authorize_submission(
                self.store, self.applications[0], 100, policy=Policy(),
                active_attempt_id=attempt_id)
        self.assertTrue(decision.allowed)

    def test_configured_caps_cannot_enable_external_submission(self):
        identifier = self.applications[0]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == identifier).values(target="REAL"))
        with patch.dict(os.environ, dict.fromkeys(KEYS, "10000")):
            decision = authorize_submission(self.store, identifier, 100)
        self.assertFalse(decision.allowed)
        self.assertIn("EXTERNAL_SUBMISSION_DISABLED", decision.reasons)
        self.assertEqual(self.store.application(identifier)["state"], "READY_TO_SUBMIT")


@unittest.skipUnless(os.environ.get("MJOBS_TEST_POSTGRES_URL"),
                     "Set MJOBS_TEST_POSTGRES_URL to an isolated disposable PostgreSQL database")
class ConfiguredSubmissionLimitPostgresTests(ConfiguredSubmissionLimitTests):
    from tests.integration.test_lever_form_review_flow import LeverFormReviewPostgresFlowTests as _Fixture
    _new_store = _Fixture._new_store
    _drop_schema = _Fixture._drop_schema


if __name__ == "__main__":
    unittest.main()
