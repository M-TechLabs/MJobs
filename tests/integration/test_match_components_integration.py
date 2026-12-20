"""Integration tests for Match Components (MJ-REQ-113)."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.matching.components import evaluate_match_components


PROFILE = {
    "id": "profile-components-int",
    "name": "Sam Architect",
    "email": "sam@architect.test",
    "preferences": {
        "desired_roles": ["Senior Platform Engineer"],
        "work_arrangements": ["REMOTE"],
        "employment_types": ["FULL_TIME"],
        "salary_expectations": "$140,000 annually",
    },
    "facts": [
        {"id": "fact-1", "kind": "title", "text": "Senior Platform Engineer", "source": "RESUME", "user_approved": True, "verified": True, "confidence": 1.0},
        {"id": "fact-2", "kind": "skill", "text": "Python", "source": "RESUME", "user_approved": True, "verified": True, "confidence": 1.0},
        {"id": "fact-3", "kind": "skill", "text": "PostgreSQL", "source": "RESUME", "user_approved": True, "verified": True, "confidence": 1.0},
        {"id": "fact-4", "kind": "experience", "text": "Architected distributed systems in Python", "source": "RESUME", "user_approved": True, "verified": True, "confidence": 1.0},
        {"id": "fact-5", "kind": "education", "text": "Master of Science in Software Engineering", "source": "RESUME", "user_approved": True, "verified": True, "confidence": 1.0},
    ],
}


class MatchComponentsIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-match-components-int-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'match_components.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))

    def _seed_job(self, job_id: str, title: str, attributes: dict):
        company_id = f"comp-{job_id}"
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=company_id, name="Platform Corp", domain="platformcorp.example",
            ))
            connection.execute(m.jobs.insert().values(
                id=job_id,
                company_id=company_id,
                requisition=f"req-{job_id}",
                title=title,
                description="High scale platform role",
                skills=["Python", "PostgreSQL"],
                location="Remote",
                remote_type="REMOTE",
                attributes=attributes,
            ))

    def test_database_job_evaluation(self):
        attrs = {
            "required_skills": ["Python", "PostgreSQL"],
            "education_requirement": "BACHELORS_REQUIRED",
            "salary_min": 150000,
            "salary_max": 180000,
            "employment_type": "FULL_TIME",
        }
        self._seed_job("job-platform-1", "Senior Platform Engineer", attrs)

        with self.store.engine.connect() as connection:
            job = dict(connection.execute(select(m.jobs).where(m.jobs.c.id == "job-platform-1")).mappings().one())

        profile = self.store.profile(PROFILE["id"])
        result = evaluate_match_components(job, profile)

        self.assertIsNotNone(result["score"])
        self.assertGreaterEqual(result["score"], 90.0)
        self.assertTrue(result["advisory"])
        self.assertEqual(len(result["dimensions"]), 12)

        # Check that known dimensions reflect actual facts
        self.assertIn("title_similarity", result["known_dimensions"])
        self.assertIn("required_skills", result["known_dimensions"])
        self.assertIn("education", result["known_dimensions"])
        self.assertIn("salary", result["known_dimensions"])

    def test_negative_requirements_dealbreaker(self):
        # Seed a job with avoid terms and dealbreaker clearance
        attrs = {
            "required_skills": ["Python"],
            "security_clearance_required": True,
            "polygraph_required": True,
        }
        self._seed_job("job-clearance-1", "Security Engineer", attrs)

        with self.store.engine.connect() as connection:
            job = dict(connection.execute(select(m.jobs).where(m.jobs.c.id == "job-clearance-1")).mappings().one())

        profile = deepcopy(PROFILE)
        profile["id"] = "profile-avoid"
        profile["preferences"]["avoid_terms"] = ["polygraph", "crypto"]
        self.store.save_profile(profile)

        saved_profile = self.store.profile("profile-avoid")
        result = evaluate_match_components(job, saved_profile)

        self.assertIn("polygraph", result["negative_signals_triggered"])
        # Negative requirements trigger penalty should reduce raw score significantly
        neg_dim = next(d for d in result["dimensions"] if d["dimension"] == "negative_requirements")
        self.assertEqual(neg_dim["raw_score"], 0.0)

    def test_sparse_job_unknown_dimensions(self):
        # Seed job with zero metadata/attributes
        self._seed_job("job-sparse-1", "Engineer", {})

        with self.store.engine.connect() as connection:
            job = dict(connection.execute(select(m.jobs).where(m.jobs.c.id == "job-sparse-1")).mappings().one())

        profile = self.store.profile(PROFILE["id"])
        result = evaluate_match_components(job, profile)

        self.assertIn("certifications", result["unknown_dimensions"])
        self.assertIn("industry", result["unknown_dimensions"])
        self.assertIn("company_preference", result["unknown_dimensions"])
        self.assertLess(result["coverage_percent"], 100.0)

    def test_false_boolean_flag_does_not_trigger_negative_gate_and_currency_mismatch_is_unknown(self):
        attrs = {
            "required_skills": ["Python"],
            "polygraph_required": False,
            "salary_min": 150000,
            "salary_max": 180000,
            "salary_currency": "GBP",
        }
        self._seed_job("job-false-flag-1", "JavaScript Platform Engineer", attrs)

        with self.store.engine.connect() as connection:
            job = dict(connection.execute(select(m.jobs).where(m.jobs.c.id == "job-false-flag-1")).mappings().one())

        profile = deepcopy(PROFILE)
        profile["id"] = "profile-false-flag"
        profile["preferences"]["avoid_terms"] = ["polygraph", "java"]
        self.store.save_profile(profile)

        saved_profile = self.store.profile("profile-false-flag")
        result = evaluate_match_components(job, saved_profile)

        self.assertEqual(result["negative_signals_triggered"], [])
        self.assertIn("salary", result["unknown_dimensions"])
        salary_dim = next(d for d in result["dimensions"] if d["dimension"] == "salary")
        self.assertEqual(salary_dim["provenance"].get("reason"), "CURRENCY_MISMATCH")

    def test_normalized_pipeline_attributes_drive_experience_and_negative_gates(self):
        attrs = {
            "required_skills": ["Python"],
            "experience_requirements": {
                "requirements": [{"minimum_years": 8.0, "requirement_strength": "REQUIRED"}],
                "minimum_years": 8.0,
                "maximum_years": None,
                "preferred_years": None,
                "equivalent_experience_accepted": False,
            },
            "clearance": {"level": "TS_SCI", "raw": "TS/SCI", "clause": "Must hold TS/SCI."},
            "negative_conditions": {
                "flags": ["CLEARANCE_REQUIRED"],
                "travel_percent": None,
                "evidence": [{"condition": "CLEARANCE_REQUIRED", "raw": "TS/SCI", "clause": "Must hold TS/SCI."}],
            },
            "polygraph_required": "true",
        }
        self._seed_job("job-norm-1", "Systems Platform Engineer", attrs)

        with self.store.engine.connect() as connection:
            job = dict(connection.execute(select(m.jobs).where(m.jobs.c.id == "job-norm-1")).mappings().one())

        profile = deepcopy(PROFILE)
        profile["id"] = "profile-norm-gate"
        profile["preferences"]["avoid_terms"] = ["clearance", "polygraph"]
        self.store.save_profile(profile)

        saved_profile = self.store.profile("profile-norm-gate")
        result = evaluate_match_components(job, saved_profile)

        self.assertIn("clearance", result["negative_signals_triggered"])
        self.assertIn("polygraph", result["negative_signals_triggered"])
        self.assertEqual(result["score"], 0.0)
        exp_dim = next(d for d in result["dimensions"] if d["dimension"] == "experience")
        self.assertEqual(exp_dim["provenance"]["required_years"], 8.0)
        self.assertIsNone(exp_dim["provenance"]["candidate_years"])
        self.assertFalse(exp_dim["provenance"]["level_verified"])
