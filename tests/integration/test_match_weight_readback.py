"""Integration checks for match weight configuration, durable readback, and safety gates (MJ-REQ-117)."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.scoring_profiles import create_scoring_profiles_router
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.search_profiles import save_search_profile
from services.discovery.search_semantics import evaluate_search
from services.matching.engine import batch_score_job_matches, score_job_match
from services.matching.weight_configuration import (
    CONFIGURABLE_DIMENSIONS,
    PRESET_REMOTE_COMPENSATION_FOCUS,
    PRESET_TECHNICAL_SKILLS_FOCUS,
    WeightModel,
    normalize_weights,
    to_component_dimension_weights,
    validate_weights,
)
from tests.integration.test_spine import PROFILE


CANDIDATE_PROFILE = {
    "id": "profile-weight-readback",
    "name": "Jordan Engineer",
    "email": "jordan@example.test",
    "skills": ["Python", "PostgreSQL", "Kubernetes"],
    "preferences": {
        "desired_roles": ["Staff Platform Architect"],
        "work_arrangements": ["REMOTE"],
        "employment_types": ["FULL_TIME"],
        "salary_expectations": "$160,000 annually",
        "avoid_terms": ["crypto"],
    },
    "facts": [
        {
            "id": "fact-title",
            "kind": "title",
            "text": "Staff Platform Architect",
            "source": "RESUME",
            "user_approved": True,
            "verified": True,
            "confidence": 100,
        },
        {
            "id": "fact-skill-1",
            "kind": "skill",
            "text": "Python",
            "source": "RESUME",
            "user_approved": True,
            "verified": True,
            "confidence": 100,
        },
        {
            "id": "fact-skill-2",
            "kind": "skill",
            "text": "PostgreSQL",
            "source": "RESUME",
            "user_approved": True,
            "verified": True,
            "confidence": 100,
        },
        {
            "id": "fact-skill-3",
            "kind": "skill",
            "text": "Kubernetes",
            "source": "RESUME",
            "user_approved": True,
            "verified": True,
            "confidence": 100,
        },
        {
            "id": "fact-exp",
            "kind": "experience",
            "text": "10 years building Python and PostgreSQL platform services",
            "source": "RESUME",
            "user_approved": True,
            "verified": True,
            "confidence": 100,
        },
    ],
}


class MatchWeightReadbackIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-weight-readback-")
        self.addCleanup(self.directory.cleanup)
        self.db_path = Path(self.directory.name) / "weights.db"
        self.db_url = f"sqlite:///{self.db_path.as_posix()}"
        self.store = Store(self.db_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(CANDIDATE_PROFILE))
        self.store.save_profile(deepcopy(PROFILE))

        save_search_profile(self.store, {
            "id": "search-weights",
            "profile_id": CANDIDATE_PROFILE["id"],
            "name": "Platform Search",
            "enabled": False,
            "include_titles": [],
            "exclude_titles": ["Intern"],
            "required_keywords": ["Platform"],
            "optional_keywords": [],
            "excluded_keywords": ["unpaid"],
            "exact_phrases": [],
            "technology_aliases": {},
            "remote": "ANY",
            "employment_types": [],
            "source_ids": [],
        })

        self._seed_jobs()

        app = FastAPI()
        app.include_router(create_scoring_profiles_router(self.store))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _seed_jobs(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="comp-weights", name="Acme Cloud", domain="acme.example",
            ))
            connection.execute(m.jobs.insert().values(
                id="job-skills-heavy",
                company_id="comp-weights",
                requisition="req-skills",
                title="Operations Analyst",
                description="Platform engineering using Python, PostgreSQL, and Kubernetes.",
                skills=["Python", "PostgreSQL", "Kubernetes"],
                location="New York, NY",
                remote_type="ON_SITE",
                attributes={
                    "required_skills": ["Python", "PostgreSQL", "Kubernetes"],
                    "salary_min": 80000,
                    "salary_max": 95000,
                    "employment_type": "FULL_TIME",
                },
            ))
            connection.execute(m.jobs.insert().values(
                id="job-pref-heavy",
                company_id="comp-weights",
                requisition="req-pref",
                title="Staff Platform Architect",
                description="Platform architecture role using Go and Rust.",
                skills=["Go", "Rust"],
                location="Remote - US",
                remote_type="REMOTE",
                attributes={
                    "required_skills": ["Go", "Rust"],
                    "salary_min": 170000,
                    "salary_max": 200000,
                    "employment_type": "FULL_TIME",
                },
            ))
            connection.execute(m.jobs.insert().values(
                id="job-dealbreaker",
                company_id="comp-weights",
                requisition="req-dealbreaker",
                title="Staff Platform Architect",
                description="Crypto platform architecture in Python, PostgreSQL, and Kubernetes.",
                skills=["Python", "PostgreSQL", "Kubernetes", "Crypto"],
                location="Remote - US",
                remote_type="REMOTE",
                attributes={
                    "required_skills": ["Python", "PostgreSQL", "Kubernetes"],
                    "salary_min": 180000,
                    "salary_max": 220000,
                    "employment_type": "FULL_TIME",
                },
            ))
            connection.execute(m.jobs.insert().values(
                id="job-excluded-title",
                company_id="comp-weights",
                requisition="req-excluded",
                title="Staff Platform Architect Intern",
                description="Platform engineering in Python, PostgreSQL, and Kubernetes.",
                skills=["Python", "PostgreSQL", "Kubernetes"],
                location="Remote - US",
                remote_type="REMOTE",
                attributes={
                    "required_skills": ["Python", "PostgreSQL", "Kubernetes"],
                    "salary_min": 170000,
                    "salary_max": 200000,
                    "employment_type": "FULL_TIME",
                },
            ))

    def _db_jobs(self, *job_ids):
        with self.store.engine.connect() as connection:
            rows = connection.execute(
                select(m.jobs).where(m.jobs.c.id.in_(job_ids)).order_by(m.jobs.c.id)
            ).mappings()
            return [dict(row) for row in rows]

    def _snapshot(self):
        with self.store.engine.connect() as connection:
            return {
                table.name: [dict(row) for row in connection.execute(select(table)).mappings()]
                for table in m.metadata.sorted_tables
            }

    @staticmethod
    def _contrib_by_dim(match_result):
        return {
            item["dimension"]: item
            for item in match_result["breakdown"]["dimensions"]
        }

    def test_valid_weight_changes_shift_component_contributions_and_job_rank(self):
        profile = self.store.profile(CANDIDATE_PROFILE["id"])
        jobs = self._db_jobs("job-skills-heavy", "job-pref-heavy")

        skills_weights = to_component_dimension_weights({
            **PRESET_TECHNICAL_SKILLS_FOCUS,
            "skills": 70.0,
            "title": 5.0,
            "location": 5.0,
            "salary": 5.0,
        })
        pref_weights = to_component_dimension_weights({
            **PRESET_REMOTE_COMPENSATION_FOCUS,
            "skills": 5.0,
            "title": 35.0,
            "location": 30.0,
            "salary": 25.0,
        })

        skills_ranked = batch_score_job_matches(
            jobs, profile, weights=skills_weights, sort_descending=True,
        )
        pref_ranked = batch_score_job_matches(
            jobs, profile, weights=pref_weights, sort_descending=True,
        )

        self.assertEqual([r["job_id"] for r in skills_ranked], ["job-skills-heavy", "job-pref-heavy"])
        self.assertEqual([r["job_id"] for r in pref_ranked], ["job-pref-heavy", "job-skills-heavy"])

        skills_heavy_under_skills = next(r for r in skills_ranked if r["job_id"] == "job-skills-heavy")
        skills_heavy_under_pref = next(r for r in pref_ranked if r["job_id"] == "job-skills-heavy")
        self.assertGreater(
            self._contrib_by_dim(skills_heavy_under_skills)["required_skills"]["weighted_contribution"],
            self._contrib_by_dim(skills_heavy_under_pref)["required_skills"]["weighted_contribution"],
        )

        pref_heavy_under_skills = next(r for r in skills_ranked if r["job_id"] == "job-pref-heavy")
        pref_heavy_under_pref = next(r for r in pref_ranked if r["job_id"] == "job-pref-heavy")
        self.assertGreater(
            self._contrib_by_dim(pref_heavy_under_pref)["title_similarity"]["weighted_contribution"],
            self._contrib_by_dim(pref_heavy_under_skills)["title_similarity"]["weighted_contribution"],
        )
        self.assertGreater(
            self._contrib_by_dim(pref_heavy_under_pref)["remote_location"]["weighted_contribution"],
            self._contrib_by_dim(pref_heavy_under_skills)["remote_location"]["weighted_contribution"],
        )

    def test_saved_search_weight_configuration_persists_across_reopen_and_updates_preview_rank(self):
        profile_id = CANDIDATE_PROFILE["id"]
        search_id = "search-weights"
        profile = self.store.profile(profile_id)
        jobs = self._db_jobs("job-skills-heavy", "job-pref-heavy")

        with self.store.engine.begin() as connection:
            for idx, job in enumerate(jobs):
                connection.execute(m.matches.insert().values(
                    id=f"match-readback-{idx}",
                    job_id=job["id"],
                    profile_id=profile_id,
                    profile_version=profile["version"],
                    score=50.0,
                    missing=[],
                    components={},
                ))

        url = f"/profiles/{profile_id}/search-profiles/{search_id}/role-scoring-profile"
        put_resp = self.client.put(url, json={
            "expected_version": None,
            "profile": {
                "schema_version": 1,
                "role_family": "Platform Architecture",
                "weights": {"skills": 80, "title": 10, "salary": 10},
                "thresholds": {},
            },
        })
        self.assertEqual(put_resp.status_code, 200, put_resp.text)
        saved_profile = put_resp.json()["profile"]

        # Durable readback through a brand-new Store and FastAPI client against the same SQLite DB.
        reopened_store = Store(self.db_url)
        self.addCleanup(reopened_store.engine.dispose)
        reopened_app = FastAPI()
        reopened_app.include_router(create_scoring_profiles_router(reopened_store))
        reopened_client = TestClient(reopened_app)
        self.addCleanup(reopened_client.close)

        readback = reopened_client.get(url)
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["profile"], saved_profile)

        preview_resp = reopened_client.post(f"{url}/preview", json={
            "expected_version": saved_profile["version"],
            "profile": {
                "schema_version": 1,
                "role_family": "Platform Architecture",
                "weights": {"skills": 10, "title": 45, "salary": 45},
                "thresholds": {},
            },
        })
        self.assertEqual(preview_resp.status_code, 200, preview_resp.text)
        preview = preview_resp.json()
        self.assertTrue(preview["read_only"])
        by_job = {row["job_id"]: row for row in preview["jobs"]}
        self.assertEqual(set(by_job), {"job-skills-heavy", "job-pref-heavy"})
        self.assertEqual(by_job["job-skills-heavy"]["current_rank"], 1)
        self.assertEqual(by_job["job-pref-heavy"]["draft_rank"], 1)
        self.assertGreater(by_job["job-pref-heavy"]["delta"], 0.0)
        self.assertLess(by_job["job-skills-heavy"]["delta"], 0.0)

    def test_invalid_weights_are_rejected_and_normalization_with_zero_title_stays_non_negative(self):
        invalid_values = (-1.0, True, False, float("nan"), float("inf"), "25")
        for bad in invalid_values:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_weights({"title": bad})
                with self.assertRaises(ValueError):
                    WeightModel(title=bad)  # type: ignore[arg-type]

        with self.assertRaises(ValueError):
            validate_weights("not-a-mapping")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            validate_weights({dim: 0.0 for dim in CONFIGURABLE_DIMENSIONS})

        # Regression guard: zero title weight with 6 equal non-zero weights (100/6 = 16.67 * 6 = 100.02)
        # must absorb -0.02 drift via largest-remainder allocation without making title negative.
        zero_title_weights = {
            "title": 0.0,
            "skills": 1.0,
            "experience": 1.0,
            "location": 1.0,
            "salary": 1.0,
            "education": 1.0,
            "company": 1.0,
            "industry": 0.0,
        }
        normalized = normalize_weights(zero_title_weights)
        self.assertEqual(normalized["title"], 0.0)
        self.assertEqual(normalized["industry"], 0.0)
        self.assertAlmostEqual(sum(normalized.values()), 100.0, places=2)
        self.assertTrue(all(v >= 0.0 for v in normalized.values()))

        normalized_model = WeightModel(**zero_title_weights).normalized()
        self.assertEqual(normalized_model.title, 0.0)
        self.assertEqual(normalized_model.industry, 0.0)
        self.assertEqual(normalized_model.to_dict(), normalized)

        # Near-tie ordering preservation, extreme scales (1e308, 1e-310), and deterministic ties.
        edge_cases = (
            {
                "title": 1.0,
                "skills": 100.0,
                "experience": 99.99,
                "location": 1.0,
                "salary": 1.0,
                "education": 1.0,
                "company": 1.0,
                "industry": 1.0,
            },
            {
                "title": 1e308,
                "skills": 1e308,
                "experience": 0.0,
                "location": 0.0,
                "salary": 0.0,
                "education": 0.0,
                "company": 0.0,
                "industry": 0.0,
            },
            {
                "title": 1e-310,
                "skills": 2e-310,
                "experience": 0.0,
                "location": 0.0,
                "salary": 0.0,
                "education": 0.0,
                "company": 0.0,
                "industry": 0.0,
            },
            {
                "title": 0.0,
                "skills": 1.0,
                "experience": 1.0,
                "location": 1.0,
                "salary": 0.0,
                "education": 0.0,
                "company": 0.0,
                "industry": 0.0,
            },
        )
        for case in edge_cases:
            with self.subTest(case=case):
                norm_dict = normalize_weights(case)
                norm_model = WeightModel(**case).normalized().to_dict()
                self.assertEqual(norm_dict, norm_model)
                self.assertAlmostEqual(sum(norm_dict.values()), 100.0, places=2)
                self.assertTrue(all(v >= 0.0 for v in norm_dict.values()))
                for dim, raw_val in case.items():
                    if raw_val == 0.0:
                        self.assertEqual(norm_dict[dim], 0.0)
                if case["skills"] > case["experience"]:
                    self.assertGreater(norm_dict["skills"], norm_dict["experience"])

        before = self._snapshot()
        url = f"/profiles/{CANDIDATE_PROFILE['id']}/search-profiles/search-weights/role-scoring-profile"
        for bad_payload in (
            {"skills": -5},
            {"skills": 101},
            {"skills": True},
            {"skills": "50"},
            {"": 20},
        ):
            with self.subTest(bad_payload=bad_payload):
                resp = self.client.put(url, json={
                    "expected_version": None,
                    "profile": {
                        "schema_version": 1,
                        "role_family": "Platform Architecture",
                        "weights": bad_payload,
                        "thresholds": {},
                    },
                })
                self.assertEqual(resp.status_code, 422, resp.text)
        self.assertEqual(self._snapshot(), before)

    def test_weights_cannot_bypass_hard_dealbreaker_or_saved_search_eligibility(self):
        profile = self.store.profile(CANDIDATE_PROFILE["id"])
        dealbreaker_job = self._db_jobs("job-dealbreaker")[0]
        excluded_job = self._db_jobs("job-excluded-title")[0]

        boosted_weights = to_component_dimension_weights({
            "title": 100.0,
            "skills": 100.0,
            "experience": 100.0,
            "location": 100.0,
            "salary": 100.0,
            "education": 50.0,
            "company": 50.0,
            "industry": 50.0,
        })
        dealbreaker_result = score_job_match(dealbreaker_job, profile, weights=boosted_weights)
        self.assertEqual(dealbreaker_result["score"], 0.0)
        self.assertEqual(dealbreaker_result["negative_signals_triggered"], ["crypto"])

        with self.store.engine.connect() as connection:
            search_row = connection.execute(
                select(m.search_profiles).where(m.search_profiles.c.id == "search-weights")
            ).mappings().one()
        self.assertFalse(evaluate_search(search_row["criteria"], excluded_job)["matched"])

        eligible_job = self._db_jobs("job-pref-heavy")[0]
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert().values(
                id="match-eligible-control",
                job_id=eligible_job["id"],
                profile_id=profile["id"],
                profile_version=profile["version"],
                score=50.0,
                missing=[],
                components={},
            ))
            connection.execute(m.matches.insert().values(
                id="match-excluded-title",
                job_id=excluded_job["id"],
                profile_id=profile["id"],
                profile_version=profile["version"],
                score=99.0,
                missing=[],
                components={},
            ))

        preview_url = (
            f"/profiles/{profile['id']}/search-profiles/search-weights"
            "/role-scoring-profile/preview"
        )
        preview_resp = self.client.post(preview_url, json={
            "expected_version": None,
            "profile": {
                "schema_version": 1,
                "role_family": "Platform Architecture",
                "weights": {"skills": 100, "title": 100, "salary": 100},
                "thresholds": {},
            },
        })
        self.assertEqual(preview_resp.status_code, 200, preview_resp.text)
        preview_body = preview_resp.json()
        self.assertEqual(preview_body["scanned_count"], 2)
        self.assertEqual(preview_body["eligible_count"], 1)
        self.assertEqual(preview_body["skipped_count"], 0)
        preview_job_ids = {row["job_id"] for row in preview_body["jobs"]}
        self.assertEqual(preview_job_ids, {eligible_job["id"]})


if __name__ == "__main__":
    unittest.main()
