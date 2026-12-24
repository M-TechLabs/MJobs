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

    def test_disabled_by_default_matches_unwired_behavior(self):
        baseline = self._authorize()
        with patch("services.applications.submission_admission.evaluate_application_rules",
                   return_value=None) as gate:
            self.assertEqual(self._authorize(), baseline)
        gate.assert_called()
        # Rules present but not enabled: unchanged.
        self.assertEqual(self._authorize({rg.RULES_SETTING_NAME: "{broken"}), baseline)

    def test_enabled_rules_that_deny_block_before_any_claim(self):
        before = self._state()
        deny = [{"id": "never", "field": "match_score", "op": "gte", "value": 101}]
        decision = self._authorize({rg.ENABLED_SETTING_NAME: "true",
                                    rg.RULES_SETTING_NAME: json.dumps(deny)})
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons[0], rg.RULES_DENIED)
        self.assertEqual(self._state(), before)
        self.assertEqual(self._state()[0], "READY_TO_SUBMIT")

    def test_enabled_with_bad_config_fails_closed(self):
        before = self._state()
        for env in ({rg.ENABLED_SETTING_NAME: "true"},
                    {rg.ENABLED_SETTING_NAME: "true", rg.RULES_SETTING_NAME: "[{"},
                    {rg.ENABLED_SETTING_NAME: "maybe"}):
            decision = self._authorize(env)
            self.assertEqual((decision.allowed, decision.reasons),
                             (False, (rg.RULES_UNAVAILABLE,)))
        self.assertEqual(self._state(), before)

    def test_allow_never_widens_other_gates(self):
        baseline = self._authorize()
        self.assertFalse(baseline.allowed)  # mock needs form classification first
        allow = [{"id": "ok", "field": "match_score", "op": "gte", "value": 0}]
        decision = self._authorize({rg.ENABLED_SETTING_NAME: "true",
                                    rg.RULES_SETTING_NAME: json.dumps(allow)})
        self.assertEqual(decision, baseline)
        self.assertEqual(self._state()[0], "READY_TO_SUBMIT")

    def test_profile_rules_apply_without_env_and_only_tighten_env(self):
        baseline = self._authorize()
        self.assertEqual(baseline.reasons, ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",))
        deny = [{"id": "never", "field": "match_score", "op": "gte", "value": 101}]
        allow = [{"id": "ok", "field": "match_score", "op": "gte", "value": 0}]
        self._set_profile_rules({"enabled": True, "rules": deny})
        before = self._state()
        denied = self._authorize()
        self.assertEqual(denied.reasons[0], rg.RULES_DENIED)
        self.assertEqual(self._state(), before)
        # Passing profile rules add no permission and cannot lift a deployment denial.
        self._set_profile_rules({"enabled": True, "rules": allow})
        self.assertEqual(self._authorize(), baseline)
        env_deny = {rg.ENABLED_SETTING_NAME: "true",
                    rg.RULES_SETTING_NAME: json.dumps(deny)}
        self.assertEqual(self._authorize(env_deny).reasons[0], rg.RULES_DENIED)
        # Neither can a saved but disabled or an empty profile ruleset.
        for settings in ({"enabled": False, "rules": allow}, {"enabled": False, "rules": []}):
            self._set_profile_rules(settings)
            self.assertEqual(self._authorize(env_deny).reasons[0], rg.RULES_DENIED)


if __name__ == "__main__":
    unittest.main()
