"""MJ-REQ-149 per-profile application rule configuration API."""
import json
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import rule_gate as rg
from services.applications import rule_receipts as rr
from tests.integration.test_spine import PROFILE

ISSUE_RULES = [
    {"id": "score", "field": "match_score", "op": "gte", "value": 85},
    {"id": "remote", "field": "remote", "op": "is_true"},
    {"id": "salary", "field": "salary", "op": "salary_minimum", "value": 100000,
     "allow_unknown": True},
    {"id": "level", "field": "experience_level", "op": "level_below", "value": "SENIOR"},
    {"id": "blacklist", "field": "blacklisted_company", "op": "is_false"},
    {"id": "clearance", "field": "clearance_required", "op": "is_false"},
]
NORMALIZED_RULES = [
    {"id": "score", "field": "match_score", "op": "gte", "value": 85, "allow_unknown": False},
    {"id": "remote", "field": "remote", "op": "is_true", "allow_unknown": False},
    {"id": "salary", "field": "salary", "op": "salary_minimum", "value": 100000,
     "allow_unknown": True},
    {"id": "level", "field": "experience_level", "op": "level_below", "value": "SENIOR",
     "allow_unknown": False},
    {"id": "blacklist", "field": "blacklisted_company", "op": "is_false",
     "allow_unknown": False},
    {"id": "clearance", "field": "clearance_required", "op": "is_false",
     "allow_unknown": False},
]


class ApplicationRulesApiTests(unittest.TestCase):
    def setUp(self):
        for name in (rg.ENABLED_SETTING_NAME, rg.RULES_SETTING_NAME):
            os.environ.pop(name, None)
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-application-rules-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'profile.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.profile_id = "application-rules-profile"
        self.store.save_profile(deepcopy(PROFILE) | {"id": self.profile_id})
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def _read(self, profile_id=None):
        response = self.client.get(
            f"/profiles/{profile_id or self.profile_id}/application-rules",
        )
        return response

    def _put(self, application_rules, profile_id=None, expected_version=None):
        selected = profile_id or self.profile_id
        current = self._read(selected)
        self.assertEqual(current.status_code, 200, current.text)
        return self.client.put(
            f"/profiles/{selected}/application-rules",
            json={
                "expected_version": expected_version or current.json()["version"],
                "application_rules": application_rules,
            },
        )

    def _profile_payload(self):
        profile = self.store.profile(self.profile_id)
        facts = [{
            "id": row.get("fact_id", row.get("id")),
            "text": row["text"],
            "source": row["source"],
            "verified": row["verified"],
            "user_approved": row["user_approved"],
            "confidence": row["confidence"],
            "kind": row.get("kind", "skill"),
        } for row in profile["facts"]]
        return {key: deepcopy(profile[key]) for key in (
            "id", "name", "email", "contact", "preferences", "answers",
        )} | {"facts": facts, "expected_version": profile["version"]}

    def _seed_application(self, application_id, profile_id=None, target="MOCK"):
        profile_id = profile_id or self.profile_id
        with self.store.engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.commit()
            with connection.begin():
                connection.execute(m.applications.insert().values(
                    id=application_id, job_id=f"job-{application_id}",
                    route_id=f"route-{application_id}", profile_id=profile_id,
                    profile_version="a" * 64, state="READY_TO_SUBMIT", target=target,
                    fact_ids=[], trace=[], document_version=1,
                    created_at="2026-12-24T00:00:00Z"))
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()

    def _seed_receipt(self, application_id, profile_id=None, *, decision=None,
                      source="PROFILE", target="MOCK",
                      timestamp="2026-12-24T00:00:00Z", rule_id="ok",
                      profile_version="v1"):
        profile_id = profile_id or self.profile_id
        if decision is None:
            decision = rr.DECISION_ALLOWED
        if decision == rr.DECISION_ALLOWED:
            outcomes = [{"rule_id": rule_id, "layer": "PROFILE",
                         "passed": True, "reason": None}]
            reason_codes = []
        else:
            outcomes = [{"rule_id": rule_id, "layer": "PROFILE",
                         "passed": False, "reason": "RULE_FAILED"}]
            reason_codes = [rg.RULES_DENIED,
                            f"APPLICATION_RULE_{rule_id}_RULE_FAILED"]
        context = {"profile_id": profile_id, "application_id": application_id,
                   "target": target, "job_id": f"job-{application_id}"}
        receipt = {"profile_version": profile_version, "source": source,
                   "decision": decision, "outcomes": outcomes,
                   "reason_codes": reason_codes}
        with self.store.engine.begin() as connection:
            receipt_id = rr.write_receipt(connection, context, receipt)
            connection.execute(update(m.audit).where(
                m.audit.c.id == receipt_id).values(timestamp=timestamp))
        return receipt_id

    def _rule_receipts(self, profile_id=None, **params):
        return self.client.get(
            f"/profiles/{profile_id or self.profile_id}/application-rules/receipts",
            params=params,
        )

    def test_rule_receipts_default_empty_and_unknown_profile(self):
        response = self._rule_receipts()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "profile_id": self.profile_id,
            "application_id": None,
            "receipts": [],
            "external_submission_enabled": False,
        })
        missing = self._rule_receipts("missing-profile")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["detail"]["code"], "PROFILE_NOT_FOUND")

    def test_rule_receipts_are_profile_scoped_filtered_and_ordered(self):
        other_profile = "application-rules-other-profile"
        self.store.save_profile(deepcopy(PROFILE) | {"id": other_profile})
        self._seed_application("app-1")
        self._seed_application("app-1b")
        self._seed_application("app-2", profile_id=other_profile)
        self._seed_receipt("app-1", timestamp="2026-12-24T01:00:00Z")
        self._seed_receipt("app-1", decision=rr.DECISION_DENIED,
                           timestamp="2026-12-24T02:00:00Z", rule_id="never")
        self._seed_receipt("app-1b", timestamp="2026-12-24T03:00:00Z", rule_id="ok2")
        self._seed_receipt("app-2", profile_id=other_profile,
                           timestamp="2026-12-24T04:00:00Z", rule_id="other")
        response = self._rule_receipts()
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["profile_id"], self.profile_id)
        self.assertIsNone(data["application_id"])
        self.assertIs(data["external_submission_enabled"], False)
        self.assertEqual(
            [(row["application_id"], row["decision"], row["timestamp"])
             for row in data["receipts"]],
            [("app-1b", "ALLOWED", "2026-12-24T03:00:00Z"),
             ("app-1", "DENIED", "2026-12-24T02:00:00Z"),
             ("app-1", "ALLOWED", "2026-12-24T01:00:00Z")])
        latest = data["receipts"][1]
        self.assertEqual(latest["outcomes"], [{
            "rule_id": "never", "layer": "PROFILE", "passed": False,
            "reason": "RULE_FAILED",
        }])
        self.assertEqual(latest["reason_codes"], [
            rg.RULES_DENIED, "APPLICATION_RULE_never_RULE_FAILED"])
        self.assertEqual(set(data["receipts"][0]), {
            "id", "timestamp", "profile_id", "application_id", "job_id",
            "profile_version", "source", "decision", "outcomes",
            "reason_codes", "external_submission_enabled"})
        filtered = self._rule_receipts(application_id="app-1").json()
        self.assertEqual(filtered["application_id"], "app-1")
        self.assertEqual([row["timestamp"] for row in filtered["receipts"]],
                         ["2026-12-24T02:00:00Z", "2026-12-24T01:00:00Z"])
        limited = self._rule_receipts(limit=1).json()
        self.assertEqual([row["application_id"] for row in limited["receipts"]],
                         ["app-1b"])
        other = self._rule_receipts(other_profile).json()
        self.assertEqual([row["application_id"] for row in other["receipts"]],
                         ["app-2"])
        for bad in ("missing-app", "app-2"):
            rejected = self._rule_receipts(application_id=bad)
            self.assertEqual(rejected.status_code, 404)
            self.assertEqual(rejected.json()["detail"]["code"],
                             "APPLICATION_NOT_FOUND")
        self.assertEqual(self._rule_receipts(limit=0).status_code, 422)
        self.assertEqual(self._rule_receipts(limit=101).status_code, 422)
        self.assertEqual(self._rule_receipts(limit=100).status_code, 200)

    def test_rule_receipts_skip_malformed_rows_and_extra_fields(self):
        self._seed_application("app-1")
        good_id = self._seed_receipt(
            "app-1", timestamp="2026-12-24T01:00:00Z")
        with self.store.engine.begin() as connection:
            for index, payload in enumerate((
                {"decision": "ALLOWED", "secret": "do-not-leak"},
                {"profile_id": self.profile_id, "application_id": "app-1"},
                {},
            )):
                connection.execute(m.audit.insert().values(
                    id=f"malformed-{index}", entity_id="app-1", action=rr.ACTION,
                    payload=payload, timestamp="2026-12-24T05:00:00Z"))
        response = self._rule_receipts()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([row["id"] for row in response.json()["receipts"]],
                         [good_id])
        self.assertNotIn("do-not-leak", response.text)

    def test_default_readback_save_and_profile_isolation(self):
        initial = self._read()
        self.assertEqual(initial.status_code, 200, initial.text)
        data = initial.json()
        self.assertEqual(data, {
            "profile_id": self.profile_id,
            "version": data["version"],
            "application_rules": {"enabled": False, "rules": []},
            "effective": {"active": False, "source": "NONE", "rules": []},
            "external_submission_enabled": False,
        })
        second_id = "application-rules-profile-2"
        self.store.save_profile(deepcopy(PROFILE) | {"id": second_id})

        saved = self._put({"enabled": True, "rules": ISSUE_RULES})
        self.assertEqual(saved.status_code, 200, saved.text)
        saved_data = saved.json()
        self.assertNotEqual(saved_data["version"], data["version"])
        self.assertEqual(saved_data["application_rules"],
                         {"enabled": True, "rules": NORMALIZED_RULES})
        self.assertEqual(saved_data["effective"], {
            "active": True, "source": "PROFILE", "rules": NORMALIZED_RULES,
        })
        self.assertIs(saved_data["external_submission_enabled"], False)
        self.assertEqual(self._read().json(), saved_data)
        self.assertEqual(self._read(second_id).json()["application_rules"],
                         {"enabled": False, "rules": []})
        self.assertEqual(self._read(second_id).json()["effective"]["source"], "NONE")
        self.assertEqual(
            self.store.profile(self.profile_id)["preferences"]["application_rules"],
            {"enabled": True, "rules": NORMALIZED_RULES},
        )
        settings = self.client.get("/settings")
        self.assertEqual(settings.status_code, 200, settings.text)
        self.assertIs(settings.json()["external_submission_enabled"], False)

    def test_profile_update_omitting_rules_preserves_saved_rules(self):
        saved = self._put({"enabled": True, "rules": ISSUE_RULES})
        self.assertEqual(saved.status_code, 200, saved.text)
        legacy_payload = self._profile_payload()
        legacy_payload["preferences"].pop("application_rules")
        legacy_payload["name"] = "Synthetic Updated Name"
        updated = self.client.put("/profiles", json=legacy_payload)
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(self._read().json()["application_rules"],
                         {"enabled": True, "rules": NORMALIZED_RULES})

    def test_profile_update_with_explicit_disabled_empty_rules_clears_saved_rules(self):
        saved = self._put({"enabled": True, "rules": ISSUE_RULES}).json()
        payload = self._profile_payload()
        payload["preferences"]["application_rules"] = {"enabled": False, "rules": []}
        updated = self.client.put("/profiles", json=payload)
        self.assertEqual(updated.status_code, 200, updated.text)
        current = self._read().json()
        self.assertEqual(current["application_rules"], {"enabled": False, "rules": []})
        self.assertEqual(current["effective"]["source"], "NONE")
        self.assertNotEqual(current["version"], saved["version"])
        self.assertNotIn("application_rules",
                         self.store.profile(self.profile_id)["preferences"])

    def test_non_finite_rule_values_are_rejected_before_anything_is_saved(self):
        self.assertEqual(self._put({"enabled": True, "rules": ISSUE_RULES}).status_code, 200)
        before = self.store.profile(self.profile_id)
        cases = [(op, value) for op in ("eq", "ne") for value in
                 ("NaN", "Infinity", "-Infinity", "1e400", "[1, NaN]", '{"a": Infinity}')]
        cases += [(op, value) for op in ("in", "not_in") for value in
                  ("[NaN]", "[1, Infinity]", "[[-Infinity]]", '[{"a": NaN}]')]
        for op, value in cases:
            settings = ('{"enabled": true, "rules": [{"id": "bad", "field": "match_score", '
                        f'"op": "{op}", "value": {value}}}]}}')
            payload = self._profile_payload()
            payload["preferences"]["application_rules"] = "@RULES@"
            requests = (
                (f"/profiles/{self.profile_id}/application-rules",
                 '{"expected_version": "%s", "application_rules": %s}'
                 % (before["version"], settings)),
                ("/profiles", json.dumps(payload).replace('"@RULES@"', settings)),
            )
            for path, body in requests:
                with self.subTest(path=path, op=op, value=value):
                    response = self.client.put(
                        path, content=body, headers={"content-type": "application/json"})
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertEqual(self.store.profile(self.profile_id), before)
                    self.assertEqual(self._read().status_code, 200)
                    self.assertEqual(
                        self.client.get(f"/profiles/{self.profile_id}").status_code, 200)

    def test_changed_rules_revoke_pending_lever_intent_but_identical_save_does_not(self):
        settings = {"enabled": True, "rules": ISSUE_RULES}
        version = self._put(settings).json()["version"]
        # Only this isolated fixture seeds an orphan pending ledger row.
        with self.store.engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.commit()
            with connection.begin():
                connection.execute(m.lever_bootstrap_pending_intents.insert().values(
                    id="intent", request_id="request", request_revision=1,
                    operation_id="operation", operation_attempt=1,
                    profile_id=self.profile_id, profile_version=version,
                    source_id="source", source_sha256="a" * 64,
                    binding_sha256="b" * 64, intent={"authority": "PENDING_ONLY"},
                    state="PENDING", created_at="2026-12-23T00:00:00Z"))
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()

        def intent_state():
            with self.store.engine.connect() as connection:
                return connection.execute(select(
                    m.lever_bootstrap_pending_intents.c.state)).scalar_one()

        self.assertEqual(self._put(settings).json()["version"], version)
        self.assertEqual(intent_state(), "PENDING")
        changed = self._put({"enabled": False, "rules": ISSUE_RULES})
        self.assertNotEqual(changed.json()["version"], version)
        self.assertEqual(intent_state(), "REVOKED")

    def test_invalid_rules_stale_version_and_unknown_profile_are_rejected(self):
        before = self._read().json()
        invalid_settings = [
            {"enabled": True, "rules": []},
            {"enabled": True, "rules": [{"id": "a", "field": "match_score", "op": "bogus"}]},
            {"enabled": True, "rules": [{"id": "a", "field": "match_score", "op": "gte", "value": "85"}]},
            {"enabled": True, "rules": [{"id": "a", "field": "match_score", "op": "gte", "value": True}]},
            {"enabled": True, "rules": [{"id": "a", "field": "remote", "op": "is_true", "value": True}]},
            {"enabled": True, "rules": [{"id": "a", "field": "remote", "op": "eq"}]},
            {"enabled": True, "rules": [{"id": "a", "field": "remote", "op": "in", "value": []}]},
            {"enabled": True, "rules": [{"id": "a", "field": "match_score", "op": "gte", "value": 1},
                                        {"id": "a", "field": "match_score", "op": "lte", "value": 2}]},
            {"enabled": True, "rules": [{"id": "a", "field": "remote", "op": "eq", "value": True, "x": 1}]},
            {"enabled": True, "rules": [{"id": "a", "field": "remote", "op": "eq", "value": True}] * 51},
            {"enabled": 1, "rules": ISSUE_RULES},
            {"enabled": False, "rules": "not-a-list"},
            {"enabled": False, "rules": [], "extra": True},
        ]
        for settings in invalid_settings:
            with self.subTest(settings=repr(settings)[:90]):
                rejected = self.client.put(
                    f"/profiles/{self.profile_id}/application-rules",
                    json={"expected_version": before["version"],
                          "application_rules": settings},
                )
                self.assertEqual(rejected.status_code, 422, rejected.text)
                self.assertEqual(self._read().json(), before)
        for body in (
            {"expected_version": before["version"]},
            {"application_rules": {"enabled": False, "rules": []}},
            {"expected_version": "not-a-version", "application_rules": {"enabled": False, "rules": []}},
            {"expected_version": before["version"], "application_rules": {"enabled": False, "rules": []},
             "extra": True},
        ):
            with self.subTest(body=body):
                rejected = self.client.put(
                    f"/profiles/{self.profile_id}/application-rules", json=body,
                )
                self.assertEqual(rejected.status_code, 422, rejected.text)
                self.assertEqual(self._read().json(), before)

        stale = self._put({"enabled": True, "rules": ISSUE_RULES}, expected_version="f" * 64)
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["detail"]["code"], "APPLICATION_RULES_PROFILE_STALE")
        self.assertEqual(self._read().json(), before)

        self.assertEqual(self._read("missing-profile").status_code, 404)
        self.assertEqual(self._read("missing-profile").json()["detail"]["code"],
                         "PROFILE_NOT_FOUND")
        missing = self.client.put(
            "/profiles/missing-profile/application-rules",
            json={"expected_version": "f" * 64,
                  "application_rules": {"enabled": False, "rules": []}},
        )
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json()["detail"]["code"], "PROFILE_NOT_FOUND")

    def test_saved_disabled_ruleset_is_off_but_never_disables_deployment_rules(self):
        saved = self._put({"enabled": False, "rules": ISSUE_RULES})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["application_rules"],
                         {"enabled": False, "rules": NORMALIZED_RULES})
        self.assertEqual(saved.json()["effective"],
                         {"active": False, "source": "NONE", "rules": []})

        legacy = self._put({"enabled": False, "rules": []})
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(legacy.json()["effective"]["source"], "NONE")
        # With deployment rules configured, neither an empty nor a saved-but-
        # disabled profile rule set switches the deployment gate off.
        os.environ[rg.ENABLED_SETTING_NAME] = "true"
        os.environ[rg.RULES_SETTING_NAME] = '[{"id":"ok","field":"match_score","op":"gte","value":0}]'
        try:
            self.assertEqual(self._read().json()["effective"], {
                "active": True,
                "source": "DEPLOYMENT",
                "rules": [{"id": "ok", "field": "match_score", "op": "gte",
                           "value": 0, "allow_unknown": False}],
            })
            disabled = self._put({"enabled": False, "rules": ISSUE_RULES})
            self.assertEqual(disabled.json()["effective"]["source"], "DEPLOYMENT")
            tightened = self._put({"enabled": True, "rules": ISSUE_RULES}).json()["effective"]
            self.assertEqual(tightened["source"], "DEPLOYMENT_AND_PROFILE")
            self.assertEqual([rule["id"] for rule in tightened["rules"]],
                             ["ok", *(rule["id"] for rule in ISSUE_RULES)])
        finally:
            os.environ.pop(rg.ENABLED_SETTING_NAME, None)
            os.environ.pop(rg.RULES_SETTING_NAME, None)


if __name__ == "__main__":
    unittest.main()
