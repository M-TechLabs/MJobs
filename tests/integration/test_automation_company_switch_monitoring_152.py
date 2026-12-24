"""MJ-REQ-152: Company Discovery OFF fail-closed on monitoring admission and scheduling."""
import os
import unittest
from copy import deepcopy
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.main import create_app
from packages.persistence import models as m
from services.company_discovery.monitoring import schedule_company_sources, source_version
from services.company_discovery.public_client import PublicCompanyClient
from tests.integration.test_company_monitoring_recovery import MonitoringFixture
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


DEFAULT_SWITCHES = {
    "discovery_enabled": True,
    "company_discovery_enabled": True,
    "ai_processing_enabled": False,
    "document_generation_enabled": True,
    "application_prep_enabled": True,
    "auto_submit_enabled": False,
}


class AutomationCompanySwitchMonitoringTests(unittest.TestCase):
    def setUp(self):
        self.fixture = MonitoringFixture()
        self.store = self.fixture.store
        self.source_id = self.fixture.source["id"]
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:8090", self.fixture.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL"))
        self.addCleanup(self.client.close)
        self.addCleanup(self.fixture.close)

    def set_company_switch(self, enabled):
        current = self.client.get("/profiles/fixture/automation-switches").json()
        response = self.client.put("/profiles/fixture/automation-switches", json={
            "expected_version": current["version"],
            "switches": {**DEFAULT_SWITCHES, "company_discovery_enabled": enabled},
        })
        self.assertEqual(response.status_code, 200, response.text)

    def configure_monitoring(self):
        response = self.client.put(f"/company-sources/{self.source_id}/monitoring", json={
            "source_version": source_version(self.fixture.source),
            "revision": 0, "poll_interval": 3600,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def operation_count(self):
        with self.store.engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(m.operations)).scalar_one()

    def test_refresh_is_refused_when_company_discovery_is_off(self):
        self.configure_monitoring()
        self.set_company_switch(False)
        before = self.operation_count()

        response = self.client.post(f"/company-sources/{self.source_id}/refresh",
                                    json={"profile_id": "fixture"})

        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("AUTOMATION_COMPANY_DISCOVERY_DISABLED", response.text)
        self.assertEqual(self.operation_count(), before)

    def test_rediscover_and_verify_are_refused_when_company_discovery_is_off(self):
        self.configure_monitoring()
        self.set_company_switch(False)
        before = self.operation_count()
        body = {
            "profile_id": "fixture",
            "source_version": source_version(self.fixture.source),
            "monitoring_revision": 1,
            "request_id": "automation-switch-monitor-0001",
        }
        for path in ("rediscover", "verify"):
            with self.subTest(path=path):
                response = self.client.post(f"/company-sources/{self.source_id}/{path}", json=body)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn("AUTOMATION_COMPANY_DISCOVERY_DISABLED", response.text)
        self.assertEqual(self.operation_count(), before)

    def test_monitoring_admission_refuses_unknown_profile_with_existing_contract(self):
        self.configure_monitoring()
        before = self.operation_count()
        body = {
            "profile_id": "missing-profile",
            "source_version": source_version(self.fixture.source),
            "monitoring_revision": 1,
            "request_id": "automation-switch-unknown-0001",
        }
        for path, request in (("refresh", {"profile_id": "missing-profile"}),
                              ("rediscover", body), ("verify", body)):
            with self.subTest(path=path):
                response = self.client.post(f"/company-sources/{self.source_id}/{path}", json=request)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn("MONITOR_PROFILE_REQUIRED", response.text)
        self.assertEqual(self.operation_count(), before)

    def test_verify_distinguishes_unassociated_existing_profile_from_switch_off(self):
        self.configure_monitoring()
        stranger = deepcopy(PROFILE) | {"id": "stranger-profile"}
        self.store.save_profile(stranger)
        before = self.operation_count()
        body = {
            "profile_id": "stranger-profile",
            "source_version": source_version(self.fixture.source),
            "monitoring_revision": 1,
            "request_id": "automation-switch-stranger-0001",
        }
        response = self.client.post(f"/company-sources/{self.source_id}/verify", json=body)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("MONITOR_VERIFY_SOURCE_OUT_OF_SCOPE", response.text)
        self.assertNotIn("AUTOMATION_COMPANY_DISCOVERY_DISABLED", response.text)
        self.assertEqual(self.operation_count(), before)

    def test_refresh_is_admitted_when_company_discovery_is_on(self):
        self.configure_monitoring()
        response = self.client.post(f"/company-sources/{self.source_id}/refresh",
                                    json={"profile_id": "fixture"})
        self.assertEqual(response.status_code, 202, response.text)

    def test_scheduler_skips_profile_when_company_discovery_is_off(self):
        self.configure_monitoring()
        self.set_company_switch(False)
        before = self.operation_count()

        result = schedule_company_sources(self.store)

        self.assertEqual(result["scheduled"], [])
        self.assertIn("AUTOMATION_COMPANY_DISCOVERY_DISABLED",
                      [item["reason"] for item in result["skipped"]])
        self.assertEqual(self.operation_count(), before)

    def test_discovery_switch_off_does_not_pause_company_monitoring(self):
        self.configure_monitoring()
        current = self.client.get("/profiles/fixture/automation-switches").json()
        response = self.client.put("/profiles/fixture/automation-switches", json={
            "expected_version": current["version"],
            "switches": {**DEFAULT_SWITCHES, "discovery_enabled": False},
        })
        self.assertEqual(response.status_code, 200, response.text)

        result = schedule_company_sources(self.store)

        self.assertEqual(len(result["scheduled"]), 1)
        self.assertNotIn("AUTOMATION_COMPANY_DISCOVERY_DISABLED",
                         [item["reason"] for item in result["skipped"]])

    def test_scheduler_resumes_when_company_discovery_is_turned_back_on(self):
        self.configure_monitoring()
        self.set_company_switch(False)
        self.assertEqual(schedule_company_sources(self.store)["scheduled"], [])
        self.set_company_switch(True)

        scheduled = schedule_company_sources(self.store)["scheduled"]

        self.assertEqual(len(scheduled), 1)
        with patch.dict(os.environ, self.fixture.env), patch.object(
                PublicCompanyClient, "_request_once", self.fixture.fetch):
            result = execute_operation(scheduled[0]["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)


if __name__ == "__main__":
    unittest.main()
