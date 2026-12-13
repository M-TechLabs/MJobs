"""Explicit profile-scoped learning-plan API uses synthetic router providers."""
from __future__ import annotations

import json
from importlib import import_module
from pathlib import Path
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from packages.persistence import models as m
from packages.persistence.store import Store
from services.ai.providers import AIProviderError, ProviderCapabilities
from services.ai.tasks import AITaskConfiguration, AITaskRouter
from tests.integration.test_spine import PROFILE


class _FakeProvider:
    name = "synthetic"
    capabilities = ProviderCapabilities(text_generation=True, structured_output=True)

    def __init__(self, raw=None, error=None):
        self.raw = raw
        self.error = error
        self.calls = []

    def generate(self, **request):
        self.calls.append(request)
        if self.error is not None:
            raise self.error
        return self.raw


class SkillGapLearningPlanApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-learning-plan-api-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'learning.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({
            **PROFILE, "id": "other", "name": "Other Profile",
            "email": "other@example.test",
        })

        module = import_module("apps.api.skill_gap_heatmap")
        app = FastAPI()
        app.include_router(module.create_skill_gap_heatmap_router(
            self.store, router_factory=self._router_factory,
        ))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.router_factory_calls = 0
        self.provider = None

    def _router_factory(self, configuration):
        self.router_factory_calls += 1
        provider_name = configuration.for_task("skill_gap_learning_plan").provider
        if provider_name != "openai":
            return AITaskRouter(configuration)
        return AITaskRouter(
            configuration,
            provider_factory=lambda _name: self.provider,
        )

    def _seed_match(self, profile_id, suffix, skill):
        job_id = f"learning-plan-job-{suffix}"
        company_id = f"learning-plan-company-{suffix}"
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=company_id, name=f"Synthetic Employer {suffix}",
                domain="example.test",
            ))
            connection.execute(m.jobs.insert().values(
                id=job_id, company_id=company_id, requisition=suffix,
                title="Synthetic systems role", description="Synthetic posting",
                skills=[skill], location="Remote", remote_type="REMOTE",
                attributes={},
            ))
            connection.execute(m.matches.insert().values(
                id=f"learning-plan-match-{suffix}", job_id=job_id,
                profile_id=profile_id,
                profile_version=self.store.profile(profile_id)["version"],
                score=42.0, missing=[skill],
                components={"requirements": [{
                    "skill": skill, "strength": "REQUIRED",
                    "profile_evidence": "NO_APPROVED_EVIDENCE",
                }]},
            ))

    def _enable_learning_plan(self, profile_id="fixture"):
        self.store.save_ai_task_settings(profile_id, {
            "skill_gap_learning_plan": {"provider": "openai", "model": "synthetic"},
        })

    def _request(self, profile_id="fixture", *, version=None, headers=None):
        if version is None:
            version = self.store.profile(profile_id)["version"]
        return self.client.post(
            f"/profiles/{profile_id}/skill-gap-heatmap/learning-plan",
            json={"profile_version": version}, headers=headers,
        )

    def test_disabled_default_skips_router_factory_and_preserves_heatmap(self):
        self._seed_match("fixture", "python", "Python")

        response = self._request()

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["learning_plan_status"], "DISABLED")
        self.assertIsNone(payload["learning_plan"])
        self.assertEqual(payload["profile_version"], self.store.profile("fixture")["version"])
        self.assertEqual([row["skill_id"] for row in payload["skills"]], ["PYTHON"])
        self.assertEqual(self.router_factory_calls, 0)

    def test_stale_version_and_foreign_profile_header_are_denied_before_factory(self):
        self._seed_match("fixture", "python", "Python")
        self._enable_learning_plan()

        stale = self._request(version="0" * 64)
        foreign = self._request(headers={"X-Profile-ID": "other"})

        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(
            stale.json()["detail"]["code"], "SKILL_GAP_PROFILE_VERSION_STALE",
        )
        self.assertNotIn("Python", stale.text)
        self.assertEqual(foreign.status_code, 404, foreign.text)
        self.assertEqual(
            foreign.json()["detail"]["code"], "SKILL_GAP_PROFILE_NOT_FOUND",
        )
        self.assertEqual(self.router_factory_calls, 0)

    def test_enabled_request_sends_only_selected_profile_aggregates_and_known_ids(self):
        self._seed_match("fixture", "python", "Python")
        self._seed_match("other", "go", "Go")
        self._enable_learning_plan()
        self.provider = _FakeProvider(json.dumps({"themes": [{
            "stage": "FOUNDATIONS", "skill_ids": ["PYTHON"],
        }]}))

        response = self._request(headers={"X-Profile-ID": "fixture"})

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["learning_plan_status"], "READY")
        self.assertEqual(payload["learning_plan"], {"themes": [{
            "stage": "FOUNDATIONS", "label": "Foundations",
            "skill_ids": ["PYTHON"],
        }]})
        self.assertEqual([row["skill_id"] for row in payload["skills"]], ["PYTHON"])
        self.assertEqual(self.router_factory_calls, 1)
        self.assertEqual(len(self.provider.calls), 1)
        call = self.provider.calls[0]
        self.assertEqual(call["task"], "skill_gap_learning_plan")
        self.assertEqual(call["timeout_seconds"], 20.0)
        self.assertIn("PYTHON", call["prompt"])
        self.assertNotIn("GO", call["prompt"])
        self.assertNotIn("learning-plan-job-python", call["prompt"])
        self.assertNotIn("Synthetic Employer", call["prompt"])

    def test_fabricated_output_and_provider_unavailable_return_heatmap_fallback(self):
        self._seed_match("fixture", "python", "Python")
        self._enable_learning_plan()
        for provider in (
            _FakeProvider(json.dumps({"themes": [{
                "stage": "FOUNDATIONS", "skill_ids": ["FAKE_SKILL"],
            }]})),
            _FakeProvider(error=AIProviderError("AI_PROVIDER_UNAVAILABLE")),
        ):
            with self.subTest(provider_error=provider.error is not None):
                self.provider = provider
                response = self._request()
                self.assertEqual(response.status_code, 200, response.text)
                payload = response.json()
                self.assertEqual(payload["learning_plan_status"], "UNAVAILABLE")
                self.assertIsNone(payload["learning_plan"])
                self.assertEqual([row["skill_id"] for row in payload["skills"]], ["PYTHON"])

    def test_invalid_saved_task_configuration_returns_heatmap_without_router(self):
        self._seed_match("fixture", "python", "Python")
        self.store.save_ai_task_settings("fixture", {
            "skill_gap_learning_plan": {
                "provider": "openai", "model": "sk-synthetic-invalid",
            },
        })

        response = self._request()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["learning_plan_status"], "UNAVAILABLE")
        self.assertIsNone(response.json()["learning_plan"])
        self.assertEqual(self.router_factory_calls, 0)


if __name__ == "__main__":
    unittest.main()
