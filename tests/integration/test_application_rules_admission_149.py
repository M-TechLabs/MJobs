"""MJ-REQ-149: rules are wired into admission as an optional refusal-only gate."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from fixtures.mock_server import create_mock_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import rule_gate as rg
from services.applications import rule_receipts as rr
from services.applications.submission_admission import authorize_submission
from services.discovery import pipeline
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


class RulesAdmissionTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(os.environ, {
            "MJOBS_SUBMISSION_MINIMUM_MATCH_SCORE": "80"})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in (rg.ENABLED_SETTING_NAME, rg.RULES_SETTING_NAME):
            os.environ.pop(name, None)
        tmp = tempfile.TemporaryDirectory(prefix="mjobs-rules-adm-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(f"sqlite:///{(self.root / 'r.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        origin = "http://127.0.0.1:18741"
        with TestClient(create_mock_app(), base_url=origin) as fixture:
            def get(request):
                response = fixture.get(str(request.url), follow_redirects=False)
                return httpx.Response(response.status_code, headers=dict(response.headers),
                                      content=response.content)
            with patch.object(pipeline, "SourceTransport",
                              return_value=httpx.MockTransport(get)):
                pipeline.discover(self.store, origin, "fixture")
        job = self.store.jobs("fixture")[0]
        self.application = prepare(self.store, job["id"], "fixture", self.root)
        self.store.transition(self.application, ["PREPARED"], "FILLING")
        self.store.transition(self.application, ["FILLING"], "READY_TO_SUBMIT")

    def _state(self):
        with self.store.engine.connect() as c:
            row = c.execute(select(m.applications.c.state, m.applications.c.trace).where(
                m.applications.c.id == self.application)).mappings().one()
            events = c.execute(select(m.audit.c.action).where(
                m.audit.c.entity_id == self.application)).scalars().all()
        return row["state"], list(row["trace"]), sorted(events)

    def _authorize(self, environ=None):
        with patch.dict(os.environ, environ or {}):
            return authorize_submission(self.store, self.application, 95)

    def _set_profile_rules(self, settings):
        profile = self.store.profile("fixture")
        profile["preferences"]["application_rules"] = settings
        self.store.save_profile(profile, expected_version=profile["version"])

    def _receipt_rows(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(
                m.audit.c.id, m.audit.c.timestamp, m.audit.c.payload,
            ).where(
                m.audit.c.entity_id == self.application,
                m.audit.c.action == rr.ACTION,
            ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings()]

    def _receipts(self):
        with self.store.engine.connect() as connection:
            return rr.list_receipts(
                connection, "fixture", application_id=self.application)

    def test_disabled_by_default_matches_unwired_behavior(self):
        baseline = self._authorize()
        with patch("services.applications.submission_admission.evaluate_application_rules",
                   return_value=None) as gate:
            self.assertEqual(self._authorize(), baseline)
        gate.assert_called()
        # Rules present but not enabled: unchanged.
        self.assertEqual(self._authorize({rg.RULES_SETTING_NAME: "{broken"}), baseline)
        self.assertEqual(self._receipts(), [])

    def test_enabled_rules_that_deny_block_before_any_claim(self):
        before = self._state()
        deny = [{"id": "never", "field": "match_score", "op": "gte", "value": 101}]
        decision = self._authorize({rg.ENABLED_SETTING_NAME: "true",
                                    rg.RULES_SETTING_NAME: json.dumps(deny)})
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons[0], rg.RULES_DENIED)
        after = self._state()
        self.assertEqual(after[:2], before[:2])
        self.assertEqual(after[0], "READY_TO_SUBMIT")
        self.assertEqual(after[2].count("SUBMITTING"), 0)
        self.assertEqual(after[2].count(rr.ACTION), 1)
        receipts = self._receipts()
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]
        self.assertEqual(receipt["decision"], rr.DECISION_DENIED)
        self.assertEqual(receipt["source"], rg.SOURCE_DEPLOYMENT)
        self.assertEqual(receipt["outcomes"], [{
            "rule_id": "never", "layer": "DEPLOYMENT", "passed": False,
            "reason": "RULE_FAILED",
        }])
        self.assertEqual(receipt["reason_codes"], [
            rg.RULES_DENIED, "APPLICATION_RULE_never_RULE_FAILED"])
        self.assertIs(receipt["external_submission_enabled"], False)
        payload = self._receipt_rows()[0]["payload"]
        self.assertEqual(set(payload), {
            "profile_id", "application_id", "job_id", "profile_version",
            "source", "decision", "outcomes", "reason_codes",
            "external_submission_enabled", "application_context",
        })
        # Rule thresholds and job facts are never persisted in the receipt.
        self.assertNotIn("101", json.dumps(payload))
        self.assertEqual(payload["profile_id"], "fixture")
        self.assertEqual(payload["application_id"], self.application)

    def test_enabled_with_bad_config_fails_closed(self):
        before = self._state()
        for env in ({rg.ENABLED_SETTING_NAME: "true"},
                    {rg.ENABLED_SETTING_NAME: "true", rg.RULES_SETTING_NAME: "[{"},
                    {rg.ENABLED_SETTING_NAME: "maybe"}):
            decision = self._authorize(env)
            self.assertEqual((decision.allowed, decision.reasons),
                             (False, (rg.RULES_UNAVAILABLE,)))
        after = self._state()
        self.assertEqual(after[:2], before[:2])
        self.assertEqual(after[2].count("SUBMITTING"), 0)
        receipts = self._receipts()
        self.assertEqual(len(receipts), 3)
        for receipt in receipts:
            self.assertEqual(
                (receipt["decision"], receipt["source"], receipt["outcomes"],
                 receipt["reason_codes"]),
                (rr.DECISION_UNAVAILABLE, rg.SOURCE_INVALID, [],
                 [rg.RULES_UNAVAILABLE]))

    def test_allow_never_widens_other_gates(self):
        baseline = self._authorize()
        self.assertFalse(baseline.allowed)  # mock needs form classification first
        self.assertEqual(self._receipts(), [])
        allow = [{"id": "ok", "field": "match_score", "op": "gte", "value": 0}]
        decision = self._authorize({rg.ENABLED_SETTING_NAME: "true",
                                    rg.RULES_SETTING_NAME: json.dumps(allow)})
        self.assertEqual(decision, baseline)
        self.assertEqual(self._state()[0], "READY_TO_SUBMIT")
        receipts = self._receipts()
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["decision"], rr.DECISION_ALLOWED)
        self.assertEqual(receipts[0]["source"], rg.SOURCE_DEPLOYMENT)
        self.assertEqual(receipts[0]["outcomes"], [{
            "rule_id": "ok", "layer": "DEPLOYMENT", "passed": True,
            "reason": None,
        }])
        self.assertEqual(receipts[0]["reason_codes"], [])

    def test_profile_rules_apply_without_env_and_only_tighten_env(self):
        baseline = self._authorize()
        self.assertEqual(baseline.reasons, ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",))
        self.assertEqual(self._receipts(), [])
        deny = [{"id": "never", "field": "match_score", "op": "gte", "value": 101}]
        allow = [{"id": "ok", "field": "match_score", "op": "gte", "value": 0}]
        self._set_profile_rules({"enabled": True, "rules": deny})
        before = self._state()
        denied = self._authorize()
        self.assertEqual(denied.reasons[0], rg.RULES_DENIED)
        after = self._state()
        self.assertEqual(after[:2], before[:2])
        self.assertEqual(after[2].count("SUBMITTING"), 0)
        latest = self._receipts()[0]
        self.assertEqual((latest["decision"], latest["source"]),
                         (rr.DECISION_DENIED, rg.SOURCE_PROFILE))
        # Passing profile rules add no permission and cannot lift a deployment denial.
        self._set_profile_rules({"enabled": True, "rules": allow})
        self.assertEqual(self._authorize(), baseline)
        latest = self._receipts()[0]
        self.assertEqual((latest["decision"], latest["source"]),
                         (rr.DECISION_ALLOWED, rg.SOURCE_PROFILE))
        env_deny = {rg.ENABLED_SETTING_NAME: "true",
                    rg.RULES_SETTING_NAME: json.dumps(deny)}
        self.assertEqual(self._authorize(env_deny).reasons[0], rg.RULES_DENIED)
        latest = self._receipts()[0]
        self.assertEqual((latest["decision"], latest["source"]),
                         (rr.DECISION_DENIED, rg.SOURCE_BOTH))
        self.assertEqual([(row["rule_id"], row["layer"], row["passed"])
                          for row in latest["outcomes"]],
                         [("never", "DEPLOYMENT", False), ("ok", "PROFILE", True)])
        # Neither can a saved but disabled or an empty profile ruleset.
        for settings in ({"enabled": False, "rules": allow}, {"enabled": False, "rules": []}):
            self._set_profile_rules(settings)
            self.assertEqual(self._authorize(env_deny).reasons[0], rg.RULES_DENIED)
            latest = self._receipts()[0]
            self.assertEqual((latest["decision"], latest["source"]),
                             (rr.DECISION_DENIED, rg.SOURCE_DEPLOYMENT))

    def test_rule_receipt_write_failure_fails_closed_without_claim(self):
        allow = [{"id": "ok", "field": "match_score", "op": "gte", "value": 0}]
        before = self._state()
        with patch("services.applications.rule_gate.write_receipt",
                   side_effect=RuntimeError("receipt store unavailable")):
            decision = self._authorize({
                rg.ENABLED_SETTING_NAME: "true",
                rg.RULES_SETTING_NAME: json.dumps(allow),
            })
        self.assertEqual((decision.allowed, decision.reasons),
                         (False, (rg.RULES_UNAVAILABLE,)))
        after = self._state()
        self.assertEqual(after[:2], before[:2])
        self.assertEqual(after[2].count(rr.ACTION), 0)
        self.assertEqual(after[2].count("SUBMITTING"), 0)
        self.assertEqual(self._receipts(), [])
        # Disabled rules never attempt a receipt write.
        with patch("services.applications.rule_gate.write_receipt",
                   side_effect=AssertionError("must not write a receipt")):
            baseline = self._authorize()
        self.assertEqual(baseline.reasons, ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",))


if __name__ == "__main__":
    unittest.main()
