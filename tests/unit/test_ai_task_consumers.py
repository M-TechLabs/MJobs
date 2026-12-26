"""Production consumer wiring for requirement extraction, cover letters, and answers."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest

from services.ai.providers import AIProviderDisabled, ProviderCapabilities
from services.ai.tasks import AITaskConfiguration, AITaskRouter
from services.discovery.manual_capture import capture_manual_job
from services.documents.ai_cover_letter import select_cover_letter_facts
from services.documents.ai_free_form_answer import draft_free_form_answer
from services.documents.cover_letter_preview import (
    build_cover_letter_preview, cover_letter_preview_fingerprint,
)
from services.matching.ai_requirement_extraction import extract_requirement_strengths
from tests.integration.test_spine import PROFILE


class _StructuredProvider:
    name = "synthetic"
    capabilities = ProviderCapabilities(
        text_generation=True, structured_output=True,
    )

    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def generate(self, **request):
        self.calls.append(request)
        return json.dumps(self.payload)


def _router(task: str, provider: _StructuredProvider, model: str = "synthetic-model"):
    configuration = AITaskConfiguration.from_mapping({
        task: {"provider": "openai", "model": model},
    })
    return AITaskRouter(configuration, provider_factory=lambda _name: provider)


class RequirementExtractionConsumerTests(unittest.TestCase):
    def test_configured_task_routes_and_classifies_only_supplied_skills(self):
        provider = _StructuredProvider({"items": [
            {"skill": "Windows Server", "strength": "PREFERRED"},
            {"skill": "Active Directory", "strength": "REQUIRED"},
        ]})
        result = extract_requirement_strengths(
            "Required Qualifications:\nWindows Server\nPreferred Qualifications:\nActive Directory",
            ["Windows Server", "Active Directory"],
            _router("requirement_extraction", provider, "synthetic-requirement"),
        )

        self.assertEqual(result["status"], "READY")
        self.assertEqual(result["classifications"], {
            "Windows Server": "PREFERRED",
            "Active Directory": "REQUIRED",
        })
        self.assertEqual(len(provider.calls), 1)
        request = provider.calls[0]
        self.assertEqual(request["task"], "requirement_extraction")
        self.assertEqual(request["model"], "synthetic-requirement")
        self.assertIn("Windows Server", request["prompt"])
        self.assertEqual(request["response_schema"]["additionalProperties"], False)

    def test_disabled_and_invalid_outputs_fall_back_without_adding_skills(self):
        provider = _StructuredProvider({"items": []})
        disabled = extract_requirement_strengths(
            "Required: Windows Server", ["Windows Server"],
            AITaskRouter(AITaskConfiguration.default(),
                         provider_factory=lambda _name: provider),
        )
        self.assertEqual(disabled, {"status": "DISABLED", "classifications": {}})
        self.assertEqual(provider.calls, [])

        for payload in (
            {"items": [{"skill": "Fabricated Skill", "strength": "REQUIRED"}]},
            {"items": [{"skill": "Windows Server", "strength": "MUST_HAVE"}]},
            {"items": [{"skill": "Windows Server", "strength": "REQUIRED"},
                       {"skill": "Windows Server", "strength": "PREFERRED"}]},
        ):
            with self.subTest(payload=payload):
                result = extract_requirement_strengths(
                    "Required: Windows Server", ["Windows Server"],
                    _router("requirement_extraction",
                            _StructuredProvider(payload)),
                )
                self.assertEqual(result, {"status": "UNAVAILABLE",
                                          "classifications": {}})

    def test_manual_capture_consumes_profile_settings_and_preserves_fallback(self):
        class Profiles:
            def __call__(self, configuration):
                calls.append(configuration.to_dict())
                return AITaskRouter(
                    configuration,
                    provider_factory=lambda _name: provider,
                )

        from packages.persistence.store import Store
        from services.discovery.matching import recalculate

        with tempfile.TemporaryDirectory(prefix="mjobs-requirement-consumer-") as directory:
            store = Store(f"sqlite:///{(Path(directory) / 'jobs.db').as_posix()}")
            store.migrate()
            store.save_profile(copy.deepcopy(PROFILE))
            store.save_profile(dict(PROFILE, id="other", name="Other",
                                    email="other@example.test"))
            provider = _StructuredProvider({"items": [
                {"skill": "Windows Server", "strength": "PREFERRED"},
                {"skill": "Active Directory", "strength": "REQUIRED"},
            ]})
            calls = []
            store.save_ai_task_settings("fixture", {
                "requirement_extraction": {
                    "provider": "openai", "model": "synthetic-requirement",
                },
            })
            captured = capture_manual_job(store, {
                "request_id": "ai-requirement-capture",
                "profile_id": "fixture",
                "title": "Systems Administrator",
                "company": "Synthetic Company",
                "description": (
                    "Required Qualifications:\nWindows Server\n"
                    "Preferred Qualifications:\nActive Directory"
                ),
                "reference_url": "https://jobs.example.test/requirement-consumer",
                "source_details": {},
            }, router_factory=Profiles())
            self.assertEqual(captured["job"]["attributes"]["required_skills"],
                             ["Windows Server"])
            self.assertEqual(captured["job"]["attributes"]["preferred_skills"],
                             ["Active Directory"])
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["requirement_extraction"]["model"],
                             "synthetic-requirement")
            self.assertEqual(provider.calls[0]["task"], "requirement_extraction")
            self.assertEqual(provider.calls[0]["model"], "synthetic-requirement")
            recalculate(store, "fixture")

            # A profile with disabled settings keeps the deterministic
            # classification and never constructs a router.
            fallback = capture_manual_job(store, {
                "request_id": "ai-requirement-fallback",
                "profile_id": "other",
                "title": "Systems Administrator",
                "company": "Synthetic Company",
                "description": (
                    "Required Qualifications:\nWindows Server\n"
                    "Preferred Qualifications:\nActive Directory"
                ),
                "reference_url": "https://jobs.example.test/requirement-fallback",
                "source_details": {},
            }, router_factory=Profiles())
            self.assertEqual(fallback["job"]["attributes"]["required_skills"],
                             ["Windows Server"])
            self.assertEqual(fallback["job"]["attributes"]["preferred_skills"],
                             ["Active Directory"])
            self.assertEqual(len(calls), 1)

            class FailingProvider(_StructuredProvider):
                def generate(self, **_request):
                    raise RuntimeError("synthetic provider outage")

            failed_provider = FailingProvider({})
            failed = capture_manual_job(store, {
                "request_id": "ai-requirement-provider-failure",
                "profile_id": "fixture",
                "title": "Systems Administrator",
                "company": "Synthetic Company",
                "description": (
                    "Required Qualifications:\nWindows Server\n"
                    "Preferred Qualifications:\nActive Directory"
                ),
                "reference_url": "https://jobs.example.test/requirement-failure",
                "source_details": {},
            }, router_factory=lambda configuration: AITaskRouter(
                configuration,
                provider_factory=lambda _name: failed_provider,
            ))
            self.assertEqual(failed["job"]["attributes"]["required_skills"],
                             ["Windows Server"])
            self.assertEqual(failed["job"]["attributes"]["preferred_skills"],
                             ["Active Directory"])
            store.engine.dispose()

    def test_model_may_refine_only_unknown_requirements_without_changing_explicit_strengths(self):
        from packages.persistence.store import Store

        with tempfile.TemporaryDirectory(prefix="mjobs-requirement-refine-") as directory:
            store = Store(f"sqlite:///{(Path(directory) / 'jobs.db').as_posix()}")
            store.migrate()
            store.save_profile(copy.deepcopy(PROFILE))
            store.save_ai_task_settings("fixture", {
                "requirement_extraction": {
                    "provider": "openai", "model": "synthetic-requirement",
                },
            })
            provider = _StructuredProvider({"items": [
                {"skill": "Windows Server", "strength": "REQUIRED"},
                {"skill": "Active Directory", "strength": "PREFERRED"},
                {"skill": "Docker", "strength": "NICE_TO_HAVE"},
            ]})
            captured = capture_manual_job(store, {
                "request_id": "ai-requirement-refine",
                "profile_id": "fixture",
                "title": "Systems Administrator",
                "company": "Synthetic Company",
                "description": (
                    "Required: Windows Server. Preferred: Active Directory. "
                    "Docker is used by the team."
                ),
                "reference_url": "https://jobs.example.test/requirement-refine",
                "source_details": {},
            }, router_factory=lambda configuration: AITaskRouter(
                configuration,
                provider_factory=lambda _name: provider,
            ))
            attributes = captured["job"]["attributes"]
            self.assertEqual(attributes["required_skills"], ["Windows Server"])
            self.assertEqual(attributes["preferred_skills"], ["Active Directory"])
            self.assertEqual(attributes["nice_to_have_skills"], ["Docker"])
            self.assertEqual(provider.calls[0]["task"], "requirement_extraction")
            store.engine.dispose()


class CoverLetterConsumerTests(unittest.TestCase):
    def test_fact_selection_uses_only_supplied_approved_facts(self):
        provider = _StructuredProvider({"fact_ids": ["sql"]})
        result = select_cover_letter_facts(
            _router("cover_letters", provider, "synthetic-cover"),
            job={"title": "Platform Engineer", "company": "Example Systems",
                 "skills": ["Python", "SQL"],
                 "description": "Maintain SQL pipelines and Python services."},
            facts=[
                {"fact_id": "python", "text": "Python service development"},
                {"fact_id": "sql", "text": "SQL pipeline maintenance"},
            ],
        )

        self.assertEqual(result, {"status": "READY", "fact_ids": ["sql"]})
        self.assertEqual(provider.calls[0]["task"], "cover_letters")
        self.assertEqual(provider.calls[0]["model"], "synthetic-cover")
        self.assertIn('"fact_id":"sql"', provider.calls[0]["prompt"])
        self.assertEqual(provider.calls[0]["response_schema"]["additionalProperties"],
                         False)

        invalid = select_cover_letter_facts(
            _router("cover_letters",
                    _StructuredProvider({"fact_ids": ["not-approved"]})),
            job={"title": "Platform Engineer", "company": "Example Systems"},
            facts=[{"fact_id": "sql", "text": "SQL pipeline maintenance"}],
        )
        self.assertEqual(invalid, {"status": "UNAVAILABLE", "fact_ids": []})

    def test_preview_rebuild_keeps_deterministic_text_and_uses_selected_facts(self):
        profile = {
            "id": "profile-fixture",
            "version": "a" * 64,
            "name": "Alex Example",
            "facts": [
                {"fact_id": "python", "kind": "skill",
                 "text": "Python reporting services", "source": "reviewed resume",
                 "confidence": 100, "verified": True, "user_approved": True},
                {"fact_id": "sql", "kind": "skill",
                 "text": "SQL data pipelines", "source": "reviewed resume",
                 "confidence": 100, "verified": True, "user_approved": True},
            ],
        }
        job = {
            "id": "j" * 64,
            "company_id": "company-fixture",
            "company": "Example Systems",
            "title": "Platform Engineer",
            "skills": ["Python", "SQL"],
            "description": (
                "Responsibilities:\nMaintain data pipelines.\n"
                "Build reporting services.\nRequirements:\nPython\nSQL"
            ),
            "attributes": {
                "skill_evidence": "structured_required_skills",
                "required_skills": ["Python"], "preferred_skills": ["SQL"],
                "company_identity": "VERIFIED_SOURCE",
            },
        }
        baseline = build_cover_letter_preview(
            profile, job, profile["facts"],
            expected_profile_version=profile["version"],
            expected_job_fingerprint=cover_letter_preview_fingerprint(job),
            facts_profile_id=profile["id"], company_identity_verified=True,
        )
        self.assertEqual(set(baseline["fact_ids"]), {"python", "sql"})
        selected = build_cover_letter_preview(
            profile, job, profile["facts"],
            expected_profile_version=profile["version"],
            expected_job_fingerprint=cover_letter_preview_fingerprint(job),
            facts_profile_id=profile["id"], company_identity_verified=True,
            preferred_fact_ids=["sql"],
        )
        self.assertEqual(selected["fact_ids"], ["sql"])
        self.assertIn("SQL data pipelines", selected["preview_text"])
        self.assertNotIn("Python reporting services", selected["preview_text"])
        self.assertEqual((profile, job), (profile, job))


class FreeFormAnswerConsumerTests(unittest.TestCase):
    def test_review_required_draft_uses_only_approved_facts_and_citations(self):
        provider = _StructuredProvider({
            "answer": "Yes, I maintain SQL pipelines and Python reporting services.",
            "cited_fact_ids": ["sql"],
        })
        result = draft_free_form_answer(
            _router("free_form_answers", provider, "synthetic-answer"),
            question="Which data tools have you used?",
            job={"title": "Platform Engineer", "company": "Example Systems"},
            approved_facts=[
                {"fact_id": "sql", "kind": "skill", "text": "SQL data pipelines"},
                {"fact_id": "python", "kind": "skill",
                 "text": "Python reporting services"},
            ],
            approved_answers=[],
        )

        self.assertEqual(result, {
            "status": "READY",
            "answer": "Yes, I maintain SQL pipelines and Python reporting services.",
            "cited_fact_ids": ["sql"],
        })
        self.assertEqual(provider.calls[0]["task"], "free_form_answers")
        self.assertEqual(provider.calls[0]["model"], "synthetic-answer")
        self.assertIn("Which data tools have you used?", provider.calls[0]["prompt"])
        self.assertEqual(provider.calls[0]["response_schema"]["additionalProperties"],
                         False)

    def test_disabled_empty_and_fabricated_citations_do_not_produce_a_draft(self):
        provider = _StructuredProvider({
            "answer": "Synthetic answer.", "cited_fact_ids": ["sql"],
        })
        disabled = draft_free_form_answer(
            AITaskRouter(AITaskConfiguration.default(),
                         provider_factory=lambda _name: provider),
            question="Which data tools have you used?",
            job={},
            approved_facts=[{"fact_id": "sql", "text": "SQL data pipelines"}],
        )
        self.assertEqual(disabled["status"], "DISABLED")
        self.assertEqual(provider.calls, [])

        empty = draft_free_form_answer(
            _router("free_form_answers", provider), question="Any tools?",
            job={}, approved_facts=[],
        )
        self.assertEqual(empty["status"], "EMPTY")
        self.assertEqual(provider.calls, [])

        fabricated = draft_free_form_answer(
            _router("free_form_answers", _StructuredProvider({
                "answer": "Synthetic answer.", "cited_fact_ids": ["invented"],
            })),
            question="Any tools?", job={},
            approved_facts=[{"fact_id": "sql", "text": "SQL data pipelines"}],
        )
        self.assertEqual(fabricated["status"], "UNAVAILABLE")
        self.assertIsNone(fabricated["answer"])


if __name__ == "__main__":
    unittest.main()
