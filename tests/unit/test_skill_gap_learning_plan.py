"""Opt-in learning themes use only bounded deterministic heatmap aggregates."""
from __future__ import annotations

import json

from services.ai.providers import ProviderCapabilities
from services.ai.tasks import AITaskConfiguration, AITaskRouter
from services.learning.skill_gap_learning_plan import (
    MAX_PLAN_SKILLS,
    create_skill_gap_learning_plan,
)


def _row(skill_id, *, required=2, gap_required=1, unknown=0):
    return {
        "skill_id": skill_id,
        "skill": skill_id,
        "job_count": 3,
        "required_job_count": required,
        "preferred_job_count": 1,
        "no_approved_evidence_job_count": gap_required,
        "no_evidence_required_job_count": gap_required,
        "no_evidence_applied_job_count": 0,
        "no_evidence_interview_job_count": 0,
        "unknown_posting_metadata_job_count": unknown,
        "evidence_jobs": [{"title": "PRIVATE JOB TITLE", "company": "PRIVATE COMPANY"}],
    }


def _heatmap():
    return {
        "profile_version": "version-secret",
        "jobs_examined": 99,
        "unknown_requirements_job_count": 4,
        "skills": [
            _row("PYTHON"),
            _row("AWS"),
            _row("KUBERNETES", required=0, gap_required=0, unknown=5),
        ],
    }


class _FakeStructuredProvider:
    capabilities = ProviderCapabilities(text_generation=True, structured_output=True)
    name = "fake"

    def __init__(self, raw):
        self.raw = raw
        self.calls = []

    def generate(self, **request):
        self.calls.append(request)
        return self.raw


def _router(provider, *, task="skill_gap_learning_plan"):
    configuration = AITaskConfiguration.from_mapping({
        task: {"provider": "openai", "model": "fake-model"},
    })
    return AITaskRouter(configuration, provider_factory=lambda _name: provider)


def _valid_result():
    return json.dumps({"themes": [
        {"stage": "FOUNDATIONS", "skill_ids": ["PYTHON"]},
        {"stage": "PRACTICE", "skill_ids": ["AWS"]},
    ]})


def test_ai_is_opt_in_and_default_fallback_preserves_heatmap_without_router_call():
    provider = _FakeStructuredProvider(_valid_result())
    heatmap = _heatmap()

    result = create_skill_gap_learning_plan(heatmap, _router(provider))

    assert result == {"status": "DISABLED", "heatmap": heatmap, "plan": None}
    assert provider.calls == []


def test_disabled_default_configuration_falls_back_even_when_opted_in():
    heatmap = _heatmap()
    result = create_skill_gap_learning_plan(
        heatmap, AITaskRouter(AITaskConfiguration.default()), enabled=True,
    )

    assert result == {"status": "DISABLED", "heatmap": heatmap, "plan": None}


def test_structured_plan_uses_only_ranked_ids_and_aggregate_counts():
    provider = _FakeStructuredProvider(_valid_result())
    heatmap = _heatmap()

    result = create_skill_gap_learning_plan(heatmap, _router(provider), enabled=True)

    assert result["status"] == "READY"
    assert result["heatmap"] is heatmap
    assert result["plan"] == {"themes": [
        {"stage": "FOUNDATIONS", "label": "Foundations", "skill_ids": ["PYTHON"]},
        {"stage": "PRACTICE", "label": "Guided practice", "skill_ids": ["AWS"]},
    ]}
    assert len(provider.calls) == 1
    request = provider.calls[0]
    assert request["task"] == "skill_gap_learning_plan"
    assert request["timeout_seconds"] == 20.0
    assert request["response_schema"]["additionalProperties"] is False
    prompt = request["prompt"]
    assert "PYTHON" in prompt and "AWS" in prompt
    assert "PRIVATE JOB TITLE" not in prompt
    assert "PRIVATE COMPANY" not in prompt
    assert "version-secret" not in prompt
    assert "KUBERNETES" not in prompt


def test_fabricated_skill_unsupported_stage_duplicate_and_theme_copy_fall_back():
    invalid_results = (
        {"themes": [{"stage": "FOUNDATIONS", "skill_ids": ["PYTHON", "AWS", "FAKE"]}]},
        {"themes": [{"stage": "FOUNDATIONS", "skill_ids": ["PYTHON", "AWS", "AWS"]}]},
        {"themes": [{"stage": "UNSAFE", "skill_ids": ["PYTHON", "AWS"]}]},
        {"themes": [{"stage": "FOUNDATIONS", "skill_ids": ["PYTHON", "AWS"],
                     "description": "Claims an absent skill"}]},
    )
    for payload in invalid_results:
        heatmap = _heatmap()
        result = create_skill_gap_learning_plan(
            heatmap, _router(_FakeStructuredProvider(json.dumps(payload))), enabled=True,
        )
        assert result == {"status": "UNAVAILABLE", "heatmap": heatmap, "plan": None}


def test_invalid_or_duplicate_heatmap_skill_ids_never_reach_provider():
    for skills in (
        [_row("SK_PRIVATE")],
        [_row("PYTHON"), _row("PYTHON")],
    ):
        provider = _FakeStructuredProvider(_valid_result())
        heatmap = {"skills": skills}
        result = create_skill_gap_learning_plan(heatmap, _router(provider), enabled=True)
        assert result == {"status": "UNAVAILABLE", "heatmap": heatmap, "plan": None}
        assert provider.calls == []


def test_plan_input_is_capped_and_only_eligible_skills_are_sent():
    ids = ["PYTHON", "AWS", "KUBERNETES", "DOCKER", "LINUX", "SQL"]
    skills = [_row(skill_id) for skill_id in ids]
    skills[2] = _row("KUBERNETES", required=0, gap_required=0, unknown=1)
    heatmap = {"skills": skills}
    sent_ids = ids[:2] + ids[3:]
    themes = [{"stage": "FOUNDATIONS", "skill_ids": sent_ids}]
    provider = _FakeStructuredProvider(json.dumps({"themes": themes}))

    result = create_skill_gap_learning_plan(heatmap, _router(provider), enabled=True)

    assert result["status"] == "READY"
    assert "KUBERNETES" not in provider.calls[0]["prompt"]
    assert all(skill_id in provider.calls[0]["prompt"] for skill_id in sent_ids)

    capped = {"skills": [_row(skill_id) for skill_id in
                         ["PYTHON", "AWS", "KUBERNETES", "DOCKER", "LINUX", "SQL",
                          "JAVA", "RUST", "REACT", "GO", "CSHARP", "CPP", "PACS",
                          "NAS", "SAN", "RUBRIK", "VEEAM", "ANSIBLE", "TERRAFORM",
                          "CISCO", "INTUNE"]]}
    bounded_provider = _FakeStructuredProvider(json.dumps({"themes": [
        {"stage": "FOUNDATIONS", "skill_ids": [
            row["skill_id"] for row in capped["skills"][:MAX_PLAN_SKILLS]
        ]},
    ]}))
    capped_result = create_skill_gap_learning_plan(
        capped, _router(bounded_provider), enabled=True,
    )
    assert capped_result["status"] == "READY"
    assert capped["skills"][-1]["skill_id"] not in bounded_provider.calls[0]["prompt"]
