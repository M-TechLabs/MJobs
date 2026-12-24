"""Production consumers of MJ-REQ-125 source policy fail closed."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

import fixtures.mock_server as mock_server
from apps.api.main import create_app
from packages.domain.safety import Policy
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.applications import controlled_dry_run as controlled_dry_run_service
from services.applications import submission_admission as admission
from services.applications.mock_adapter import apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration import test_application_form_review_flow as base_flow
from tests.integration.test_spine import PROFILE

ALLOW_UNKNOWN = {
    "sources": {},
    "unknown": {"autofill": True, "autosubmit": True},
}


class _RealAdmissionFixture:
    def __init__(self, test, preferences, *, provider="employer"):
        temporary = tempfile.TemporaryDirectory(prefix="mjobs-source-policy-")
        test.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.store = Store(f"sqlite:///{(root / 'admission.db').as_posix()}")
        test.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE) | {"preferences": preferences})
        with mock_server.fixture_server() as origin:
            discover(self.store, origin, "fixture")
        self.application_id = prepare(
            self.store, self.store.jobs("fixture")[0]["id"], "fixture", root)
        self.store.transition(self.application_id, ["PREPARED"], "FILLING")
        self.store.transition(self.application_id, ["FILLING"], "READY_TO_SUBMIT")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id).values(target="REAL"))
            application = dict(connection.execute(select(m.applications).where(
                m.applications.c.id == self.application_id)).mappings().one())
            self.application = application
            self._verify_route(connection, application, provider)
            self.store._audit(
                connection, self.application_id, "APPLICATION_QUESTION_PREFLIGHT", {
                    "result": "PASS",
                    "reason": None,
                    "observed_at": "2026-10-29T05:59:00+00:00",
                    "profile_version": application["profile_version"],
                    "document_version": application["document_version"],
                    "route_id": application["route_id"],
                    "missing": [],
                    "answer_review": [],
                })
        self.now = datetime(2026, 10, 29, 6, 0, tzinfo=timezone.utc)
        self.receipt_id = "source-policy-intent"
        self.policy = Policy(external_submissions_enabled=True)
        self.grant()
        route_probe = patch.object(
            admission, "resolve_aggregator_redirect",
            side_effect=AssertionError("Verified synthetic route must not fetch"))
        self.route_probe = route_probe.start()
        test.addCleanup(route_probe.stop)

    def _verify_route(self, connection, application, provider):
        company_id = connection.execute(select(m.jobs.c.company_id).where(
            m.jobs.c.id == application["job_id"])).scalar_one()
        upsert(connection, m.company_domains, {
            "id": identity("source-policy-domain", company_id),
            "company_id": company_id, "domain": "intent-fixture.example",
            "confidence": .95, "verified": True,
            "verification_method": "SYNTHETIC_TEST_EVIDENCE",
            "first_seen_at": "2026-10-29T05:59:00+00:00",
            "last_verified_at": "2026-10-29T05:59:00+00:00",
            "evidence": ["SYNTHETIC_VERIFIED_DOMAIN"],
        })
        connection.execute(update(m.routes).where(
            m.routes.c.id == application["route_id"]).values(
                provider=provider, tenant="",
                url="https://careers.intent-fixture.example/jobs/" + application["job_id"]))

    def grant(self, *, source_allowed=True):
        admission.grant_live_submission_intent(
            self.store, receipt_id=self.receipt_id,
            profile_id=self.application["profile_id"],
            application_id=self.application_id,
            job_id=self.application["job_id"],
            granted_at=self.now - timedelta(minutes=5),
            expires_at=self.now + timedelta(minutes=5),
            source_allowed=source_allowed,
        )

    def authorize(self, *, policy=None):
        with patch.object(admission, "_utc_now", return_value=self.now):
            return admission.authorize_submission(
                self.store, self.application_id, 100,
                policy=self.policy if policy is None else policy,
                intent_receipt_id=self.receipt_id,
            )

    def consumption_count(self):
        from sqlalchemy import func
        with self.store.engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(m.audit).where(
                m.audit.c.action == admission.CONSUMED)).scalar_one()

    def application_state(self):
        return self.store.application(self.application_id)["state"]

    def tamper_stored_policy(self, policy):
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.profile_versions).where(
                m.profile_versions.c.profile_id == self.application["profile_id"],
                m.profile_versions.c.version == self.application["profile_version"],
            ).with_for_update()).mappings().one()
            contact = copy.deepcopy(row["contact"])
            contact["preferences"]["source_submission_policy"] = policy
            connection.execute(update(m.profile_versions).where(
                m.profile_versions.c.id == row["id"]).values(contact=contact))


class RealSubmissionSourcePolicyTests(unittest.TestCase):
    def test_allowed_source_policy_row_and_switches_admit_real_submission(self):
        fixture = _RealAdmissionFixture(self, {
            "automation_switches": {"auto_submit_enabled": True},
            "source_submission_policy": {
                "sources": {"greenhouse": {
                    "autofill": True, "autosubmit": True}},
                "unknown": {"autofill": True, "autosubmit": False},
            },
        }, provider="greenhouse")
        decision = fixture.authorize()
        self.assertTrue(decision.allowed, decision.reasons)
        self.assertEqual(fixture.consumption_count(), 1)
        self.assertEqual(fixture.application_state(), "SUBMITTING")
        fixture.route_probe.assert_not_called()

    def test_disabled_unknown_row_denies_unknown_provider_without_consuming_intent(self):
        fixture = _RealAdmissionFixture(self, {
            "automation_switches": {"auto_submit_enabled": True},
            "source_submission_policy": {
                "sources": {"greenhouse": {
                    "autofill": True, "autosubmit": True}},
                "unknown": {"autofill": True, "autosubmit": False},
            },
        }, provider="employer")
        decision = fixture.authorize()
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons, ("SOURCE_AUTOSUBMIT_DISABLED",))
        self.assertEqual(fixture.application_state(), "READY_TO_SUBMIT")
        self.assertEqual(fixture.consumption_count(), 0)
        fixture.route_probe.assert_not_called()

    def test_global_auto_submit_switch_still_required_for_true_source_row(self):
        fixture = _RealAdmissionFixture(self, {
            "automation_switches": {"auto_submit_enabled": False},
            "source_submission_policy": {
                "sources": {"greenhouse": {
                    "autofill": True, "autosubmit": True}},
                "unknown": {"autofill": True, "autosubmit": True},
            },
        }, provider="greenhouse")
        decision = fixture.authorize()
        self.assertFalse(decision.allowed)
        self.assertEqual(
            decision.reasons, ("AUTOMATION_AUTO_SUBMIT_DISABLED",))
        self.assertEqual(fixture.application_state(), "READY_TO_SUBMIT")
        self.assertEqual(fixture.consumption_count(), 0)

    def test_external_gate_off_denies_even_when_source_row_allows(self):
        fixture = _RealAdmissionFixture(self, {
            "automation_switches": {"auto_submit_enabled": True},
            "source_submission_policy": {
                "sources": {}, "unknown": {"autofill": True, "autosubmit": True},
            },
        }, provider="greenhouse")
        decision = fixture.authorize(policy=Policy())
        self.assertFalse(decision.allowed)
        self.assertIn("EXTERNAL_SUBMISSION_DISABLED", decision.reasons)
        self.assertEqual(fixture.consumption_count(), 0)

    def test_malformed_stored_policy_fails_closed_and_consumes_nothing(self):
        fixture = _RealAdmissionFixture(self, {
            "automation_switches": {"auto_submit_enabled": True},
            "source_submission_policy": ALLOW_UNKNOWN,
        }, provider="greenhouse")
        fixture.tamper_stored_policy({
            "sources": {"greenhouse": {"autofill": True, "autosubmit": "yes"}},
            "unknown": {"autofill": True, "autosubmit": True},
        })
        decision = fixture.authorize()
        self.assertFalse(decision.allowed)
        self.assertEqual(
            decision.reasons, ("SOURCE_SUBMISSION_POLICY_INVALID",))
        self.assertEqual(fixture.application_state(), "READY_TO_SUBMIT")
        self.assertEqual(fixture.consumption_count(), 0)
        fixture.route_probe.assert_not_called()

    def test_intent_source_allowed_false_still_denies_when_policy_allows(self):
        fixture = _RealAdmissionFixture(self, {
            "automation_switches": {"auto_submit_enabled": True},
            "source_submission_policy": ALLOW_UNKNOWN,
        }, provider="greenhouse")
        fixture.receipt_id = "source-policy-intent-denied"
        fixture.grant(source_allowed=False)
        decision = fixture.authorize()
        self.assertFalse(decision.allowed)
        self.assertIn("SOURCE_POLICY_BLOCKED", decision.reasons)
        self.assertEqual(fixture.consumption_count(), 0)

    def test_revoked_current_policy_denies_existing_prepared_application(self):
        allowed = {
            "automation_switches": {"auto_submit_enabled": True},
            "source_submission_policy": {
                "sources": {"greenhouse": {
                    "autofill": True, "autosubmit": True}},
                "unknown": {"autofill": True, "autosubmit": False},
            },
        }
        # Main versions automation switches independently from profile content,
        # so a source-row revocation creates a new profile version while a
        # switch-only revocation updates the current version in place.
        for revoked, expected, new_version in (
                ({
                    "automation_switches": {"auto_submit_enabled": True},
                    "source_submission_policy": {
                        "sources": {"greenhouse": {
                            "autofill": True, "autosubmit": False}},
                        "unknown": {"autofill": True, "autosubmit": False},
                    },
                }, "SOURCE_AUTOSUBMIT_DISABLED", True),
                ({
                    "automation_switches": {"auto_submit_enabled": False},
                    "source_submission_policy": {
                        "sources": {"greenhouse": {
                            "autofill": True, "autosubmit": True}},
                        "unknown": {"autofill": True, "autosubmit": False},
                    },
                }, "AUTOMATION_AUTO_SUBMIT_DISABLED", False)):
            with self.subTest(expected=expected):
                fixture = _RealAdmissionFixture(
                    self, allowed, provider="greenhouse")
                fixture.store.save_profile(
                    dict(PROFILE) | {"preferences": revoked})
                current = fixture.store.profile("fixture")
                if new_version:
                    self.assertNotEqual(
                        current["version"],
                        fixture.application["profile_version"],
                    )
                else:
                    self.assertEqual(
                        current["version"],
                        fixture.application["profile_version"],
                    )
                    self.assertFalse(current["preferences"][
                        "automation_switches"]["auto_submit_enabled"])
                decision = fixture.authorize()
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.reasons, (expected,))
                self.assertEqual(fixture.application_state(), "READY_TO_SUBMIT")
                self.assertEqual(fixture.consumption_count(), 0)
                fixture.route_probe.assert_not_called()

    def test_present_falsy_non_mapping_stored_policy_fails_closed(self):
        fixture = _RealAdmissionFixture(self, {
            "automation_switches": {"auto_submit_enabled": True},
            "source_submission_policy": ALLOW_UNKNOWN,
        }, provider="greenhouse")
        for stored in (None, [], "", False, 0):
            with self.subTest(stored=stored):
                fixture.tamper_stored_policy(stored)
                decision = fixture.authorize()
                self.assertFalse(decision.allowed)
                self.assertEqual(
                    decision.reasons, ("SOURCE_SUBMISSION_POLICY_INVALID",))
                self.assertEqual(fixture.application_state(), "READY_TO_SUBMIT")
                self.assertEqual(fixture.consumption_count(), 0)
                fixture.route_probe.assert_not_called()


class MockAdapterAutofillPolicyTests(unittest.TestCase):
    def _apply(self, preferences, *, native_provider=None,
               revoke_preferences=None):
        temporary = tempfile.TemporaryDirectory(prefix="mjobs-source-autofill-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        store = Store(f"sqlite:///{(root / 'policy.db').as_posix()}")
        self.addCleanup(store.engine.dispose)
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(dict(PROFILE) | {"preferences": preferences})
        with mock_server.fixture_server() as origin:
            discover(store, origin, "fixture")
            application_id = prepare(
                store, store.jobs("fixture")[0]["id"], "fixture", root)
            if native_provider is not None:
                route_id = store.application(application_id)["route_id"]
                with store.engine.begin() as connection:
                    requisition = connection.execute(select(
                        m.routes.c.requisition).where(
                            m.routes.c.id == route_id)).scalar_one()
                    connection.execute(update(m.routes).where(
                        m.routes.c.id == route_id).values(
                            provider="mock-ats", tenant="example",
                            requisition=requisition,
                            url=f"{origin}/ats/native/{native_provider}/{requisition}"))
            if revoke_preferences is not None:
                store.save_profile(
                    dict(PROFILE) | {"preferences": revoke_preferences})
            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("Browser must not start")):
                return apply_mock(store, application_id, origin, root)

    def test_disabled_autofill_blocks_mock_fill_before_browser(self):
        result = self._apply({
            "source_submission_policy": {
                "sources": {},
                "unknown": {"autofill": False, "autosubmit": False},
            },
        })
        self.assertEqual(result["state"], "REVIEW_REQUIRED")
        self.assertEqual(result["trace"][-1], "SOURCE_AUTOFILL_DISABLED")

    def test_native_provider_source_row_blocks_autofill_before_browser(self):
        for native_provider in ("greenhouse", "lever", "ashby"):
            with self.subTest(native_provider=native_provider):
                result = self._apply({
                    "source_submission_policy": {
                        "sources": {native_provider: {
                            "autofill": False, "autosubmit": False}},
                        "unknown": {"autofill": True, "autosubmit": False},
                    },
                }, native_provider=native_provider)
                self.assertEqual(result["state"], "REVIEW_REQUIRED")
                self.assertEqual(
                    result["trace"][-1], "SOURCE_AUTOFILL_DISABLED")

    def test_revoked_new_profile_version_blocks_existing_prepared_mock_fill(self):
        result = self._apply({
            "automation_switches": {"auto_submit_enabled": True},
            "source_submission_policy": {
                "sources": {"greenhouse": {
                    "autofill": True, "autosubmit": True}},
                "unknown": {"autofill": True, "autosubmit": False},
            },
        }, native_provider="greenhouse", revoke_preferences={
            "automation_switches": {"auto_submit_enabled": False},
            "source_submission_policy": {
                "sources": {"greenhouse": {
                    "autofill": False, "autosubmit": False}},
                "unknown": {"autofill": False, "autosubmit": False},
            },
        })
        self.assertEqual(result["state"], "REVIEW_REQUIRED")
        self.assertEqual(result["trace"][-1], "SOURCE_AUTOFILL_DISABLED")


class _ControlledDryRunFixture(unittest.TestCase):
    _new_store = base_flow.ApplicationFormReviewFlowTests._new_store
    tearDown = base_flow.ApplicationFormReviewFlowTests.tearDown

    def _start(self, preferences):
        profile = copy.deepcopy(PROFILE)
        profile["answers"].append({
            "id": "weekends", "question": "Can you work weekends?",
            "text": "Yes, weekends are available.",
            "verified": True, "user_approved": True, "confidence": 100,
            "source": "fictional-test-profile",
        })
        profile["preferences"] = preferences
        self.profile_payload = copy.deepcopy(profile)
        with patch("tests.integration.test_application_form_review_flow.PROFILE",
                   profile):
            base_flow.ApplicationFormReviewFlowTests.setUp(self)

    def _revoke(self, preferences):
        payload = copy.deepcopy(self.profile_payload)
        payload["preferences"] = preferences
        self.store.save_profile(payload)


class ControlledDryRunAutofillPolicyTests(_ControlledDryRunFixture):
    def setUp(self):
        self._start({
            "source_submission_policy": {
                "sources": {},
                "unknown": {"autofill": False, "autosubmit": False},
            },
        })

    def test_preview_and_queue_fail_closed_before_browser_interaction(self):
        with patch.object(controlled_dry_run_service, "run_browser",
                          side_effect=AssertionError("Browser must not start")):
            preview = controlled_dry_run_service.preview(
                self.store, "fixture", self.application_id)
            self.assertFalse(preview["ready"])
            self.assertIn("SOURCE_AUTOFILL_DISABLED", preview["blockers"])
            with self.assertRaises(
                    controlled_dry_run_service.ControlledDryRunError) as caught:
                controlled_dry_run_service.queue(
                    self.store, "fixture", self.application_id,
                    "source-policy-run", preview["fingerprint"])
        self.assertEqual(
            caught.exception.code, "CONTROLLED_DRY_RUN_REVIEW_REQUIRED")

class ControlledDryRunRevokedPolicyTests(_ControlledDryRunFixture):
    def setUp(self):
        self._start({
            "automation_switches": {"auto_submit_enabled": True},
            "source_submission_policy": {
                "sources": {"greenhouse": {
                    "autofill": True, "autosubmit": True}},
                "unknown": {"autofill": True, "autosubmit": False},
            },
        })

    def test_revoked_new_profile_version_blocks_existing_prepared_preview(self):
        self._revoke({
            "automation_switches": {"auto_submit_enabled": False},
            "source_submission_policy": {
                "sources": {"greenhouse": {
                    "autofill": False, "autosubmit": False}},
                "unknown": {"autofill": False, "autosubmit": False},
            },
        })
        with patch.object(controlled_dry_run_service, "run_browser",
                          side_effect=AssertionError("Browser must not start")):
            preview = controlled_dry_run_service.preview(
                self.store, "fixture", self.application_id)
            self.assertFalse(preview["ready"])
            self.assertIn("SOURCE_AUTOFILL_DISABLED", preview["blockers"])
            with self.assertRaises(
                    controlled_dry_run_service.ControlledDryRunError) as caught:
                controlled_dry_run_service.queue(
                    self.store, "fixture", self.application_id,
                    "revoked-source-policy-run", preview["fingerprint"])
        self.assertEqual(
            caught.exception.code, "CONTROLLED_DRY_RUN_REVIEW_REQUIRED")


class StoredPolicyApiReadTests(unittest.TestCase):
    def test_present_falsy_non_mapping_stored_policy_read_fails_closed(self):
        temporary = tempfile.TemporaryDirectory(prefix="mjobs-policy-read-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        store = Store(f"sqlite:///{(root / 'policy-read.db').as_posix()}")
        self.addCleanup(store.engine.dispose)
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(dict(PROFILE) | {"preferences": {
            "source_submission_policy": ALLOW_UNKNOWN,
        }})
        client = TestClient(create_app(
            store, "http://127.0.0.1:1", root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(client.close)
        with store.engine.begin() as connection:
            row = connection.execute(select(m.profile_versions).where(
                m.profile_versions.c.profile_id == "fixture",
            )).mappings().one()
            contact = copy.deepcopy(row["contact"])
            contact["preferences"]["source_submission_policy"] = None
            connection.execute(update(m.profile_versions).where(
                m.profile_versions.c.id == row["id"]).values(contact=contact))
        response = client.get("/profiles/fixture/source-submission-policy")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()["detail"]["code"], "SOURCE_SUBMISSION_POLICY_INVALID",
        )


if __name__ == "__main__":
    unittest.main()
