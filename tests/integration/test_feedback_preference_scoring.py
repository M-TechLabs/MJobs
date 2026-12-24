"""Persisted deterministic feedback preferences in job-match and saved-search scoring."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.matching_explanations import create_matching_explanations_router
from apps.api.job_comparison import _scoring_snapshot, create_job_comparison_router
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.discovery.matching import recalculate
from services.discovery.manual_capture import capture_manual_job
from services.discovery.search_profiles import save_search_profile
from services.discovery.search_semantics import evaluate_search
from services.matching.explainable_breakdown import build_saved_match_breakdown
from services.matching.feedback_scoring import validate_feedback_receipt
from services.matching.selected_search_scoring import compose_selected_search_match
from services.matching.saved_search_results import (
    capture_context, job_input_sha256, persist_captured_results,
    read_latest_captured_results,
)
from services.matching.user_match_feedback import (
    apply_feedback_preference, list_feedback_preferences, record_feedback,
)


PROFILE = {
    "id": "fixture",
    "name": "Synthetic Scoring Profile",
    "email": "scoring@example.test",
    "answers": [],
    "contact": {"country": "US", "state": "OK"},
    "preferences": {
        "desired_roles": ["Systems Administrator"],
        "work_arrangements": ["REMOTE"],
        "employment_types": ["FULL_TIME"],
        "salary_expectations": "$90000-$110000 per year",
    },
    "facts": [
        {"id": "python", "kind": "skill", "text": "Python", "source": "approved fixture",
         "verified": True, "user_approved": True, "confidence": 100},
        {"id": "linux", "kind": "skill", "text": "Linux", "source": "approved fixture",
         "verified": True, "user_approved": True, "confidence": 100},
    ],
}

JOB_IDS = ("aligned-job", "mismatch-job", "unknown-job", "wrongtech-job")
SCORING_WEIGHTS = {
    "skills": 40, "salary": 20, "work_arrangement": 20, "remote_location": 20,
}


class FeedbackPreferenceScoringIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-feedback-scoring-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'feedback-scoring.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        other = deepcopy(PROFILE)
        other.update(id="other", name="Other Synthetic Profile",
                     email="other-scoring@example.test", facts=[])
        self.store.save_profile(other)
        self._save_search("feedback-search", "fixture")
        self._save_search("other-search", "other")
        self._seed_jobs()
        self._configure_scoring("feedback-search", SCORING_WEIGHTS)
        recalculate(self.store, "fixture")
        recalculate(self.store, "other")
        app = FastAPI()
        app.include_router(create_matching_explanations_router(self.store))
        app.include_router(create_job_comparison_router(self.store))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _save_search(self, search_id, profile_id):
        save_search_profile(self.store, {
            "id": search_id, "profile_id": profile_id, "name": search_id,
            "enabled": False, "include_titles": [], "exclude_titles": [],
            "required_keywords": [], "optional_keywords": [], "excluded_keywords": [],
            "exact_phrases": [], "technology_aliases": {}, "remote": "ANY",
            "employment_types": [], "source_ids": [],
        })

    def _configure_scoring(self, search_id, weights):
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.search_profiles).where(
                m.search_profiles.c.id == search_id,
            )).mappings().one()
            criteria = deepcopy(row["criteria"])
            criteria["role_scoring_profile"] = {
                "id": "feedback-scoring-profile", "version": "v1",
                "schema_version": 1, "role_family": "Feedback scoring",
                "weights": dict(weights), "thresholds": {},
            }
            connection.execute(m.search_profiles.update().where(
                m.search_profiles.c.id == search_id,
            ).values(criteria=criteria))

    def _seed_jobs(self):
        base_attributes = {
            "required_skills": ["Python", "Linux"],
            "skill_evidence": "structured_required_skills",
        }
        rows = [
            {
                "id": "aligned-job", "company_id": "company-a",
                "requisition": "aligned", "title": "Systems Administrator",
                "description": "Python and Linux systems role.",
                "skills": ["Python", "Linux"], "location": "Remote",
                "remote_type": "REMOTE_US",
                "attributes": {
                    **base_attributes,
                    "employment_type": "FULL_TIME",
                    "remote_regions": ["US"], "country": "US", "state": "OK",
                    "salary_min": 95000, "salary_max": 115000,
                    "salary_currency": "USD", "salary_period": "YEAR",
                    "salary_source": "EMPLOYER_PROVIDED",
                    "experience_level": "SENIOR",
                },
            },
            {
                "id": "mismatch-job", "company_id": "company-b",
                "requisition": "mismatch", "title": "Dental Assistant",
                "description": "Python plus Welding role.",
                "skills": ["Python", "Welding"], "location": "Toronto",
                "remote_type": "REMOTE_COUNTRY",
                "attributes": {
                    "required_skills": ["Python", "Welding"],
                    "skill_evidence": "structured_required_skills",
                    "employment_type": "PART_TIME",
                    "remote_regions": ["Canada"], "country": "CA",
                    "salary_min": 50000, "salary_max": 60000,
                    "salary_currency": "USD", "salary_period": "YEAR",
                    "salary_source": "EMPLOYER_PROVIDED",
                    "experience_level": "MID",
                },
            },
            {
                "id": "unknown-job", "company_id": "company-c",
                "requisition": "unknown", "title": "Systems Administrator",
                "description": "Python and Linux role without structured metadata.",
                "skills": ["Python", "Linux"], "location": "Unknown",
                "remote_type": "UNKNOWN",
                "attributes": dict(base_attributes),
            },
            {
                "id": "wrongtech-job", "company_id": "company-b",
                "requisition": "wrongtech", "title": "Welder",
                "description": "Welding only.",
                "skills": ["Welding"], "location": "Unknown",
                "remote_type": "UNKNOWN",
                "attributes": {
                    "required_skills": ["Welding"],
                    "skill_evidence": "structured_required_skills",
                },
            },
        ]
        with self.store.engine.begin() as connection:
            for company_id in ("company-a", "company-b", "company-c"):
                upsert(connection, m.companies, {
                    "id": company_id, "name": f"Synthetic {company_id}",
                    "domain": f"{company_id}.example.test",
                })
            for row in rows:
                upsert(connection, m.jobs, row)
                upsert(connection, m.routes, {
                    "id": f"route-{row['id']}", "job_id": row["id"],
                    "company_id": row["company_id"], "provider": "GREENHOUSE",
                    "tenant": "synthetic", "requisition": row["requisition"],
                    "url": f"https://{row['company_id']}.example.test/apply/{row['id']}",
                })

    def _criteria(self, search_id="feedback-search"):
        with self.store.engine.connect() as connection:
            return deepcopy(connection.execute(select(m.search_profiles.c.criteria).where(
                m.search_profiles.c.id == search_id,
            )).scalar_one())

    def _jobs(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(
                m.jobs, m.companies.c.name.label("company"),
            ).select_from(m.jobs.join(
                m.companies, m.companies.c.id == m.jobs.c.company_id,
            )).order_by(m.jobs.c.id)).mappings()]

    def _raw_jobs(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(m.jobs).order_by(m.jobs.c.id),
            ).mappings()]

    def _matches(self, profile_id="fixture"):
        profile = self.store.profile(profile_id)
        with self.store.engine.connect() as connection:
            rows = connection.execute(select(m.matches).where(
                m.matches.c.profile_id == profile_id,
                m.matches.c.profile_version == profile["version"],
            ).order_by(m.matches.c.job_id)).mappings().all()
        return {row["job_id"]: dict(row) for row in rows}

    def _rescore_selected_search(self):
        criteria = self._criteria()
        recalculate(
            self.store, "fixture", candidate_job_ids=list(JOB_IDS),
            scoring_criteria=criteria,
        )

    def _apply(self, job_id, category, dimension, direction, request_id):
        feedback = record_feedback(
            self.store, "fixture", job_id, category, f"feedback-{request_id}",
        )
        return apply_feedback_preference(
            self.store, "fixture", feedback["feedback"]["id"],
            dimension, direction, f"apply-{request_id}",
        )

    def test_saved_search_scoring_uses_reviewed_preferences_and_keeps_hard_rules(self):
        criteria_before = self._criteria()
        profile_before = self.store.profile("fixture")
        jobs = self._jobs()
        eligibility_before = {
            job["id"]: evaluate_search(criteria_before, job)["matched"] for job in jobs
        }
        other_before = self._matches("other")
        self._rescore_selected_search()
        baseline = self._matches()
        baseline_aligned = baseline["aligned-job"]["score"]
        baseline_mismatch = baseline["mismatch-job"]["score"]
        baseline_unknown = baseline["unknown-job"]["score"]

        applied = self._apply(
            "aligned-job", "BAD_SALARY", "salary", "increase", "salary-increase",
        )
        self.assertEqual(applied["preference"]["dimension"], "salary")
        # Applying a reviewed preference is an audit decision; it does not
        # silently rewrite stored matches until they are scored again.
        self.assertEqual(self._matches(), baseline)
        self.assertEqual(self.store.profile("fixture"), profile_before)
        self.assertEqual(self._criteria(), criteria_before)

        self._rescore_selected_search()
        rescored = self._matches()
        self.assertLess(rescored["mismatch-job"]["score"], baseline_mismatch)
        self.assertEqual(rescored["aligned-job"]["score"], baseline_aligned)
        self.assertEqual(rescored["unknown-job"]["score"], baseline_unknown)
        mismatch_rows = {
            row["dimension"]: row
            for row in rescored["mismatch-job"]["components"]["scoring_contributions"]
        }
        self.assertEqual(mismatch_rows["feedback_preference_salary"]["weight"], 15.0)
        self.assertEqual(mismatch_rows["feedback_preference_salary"]["raw_score"], 0.0)
        self.assertEqual(
            mismatch_rows["feedback_preference_salary"]["provenance"]["source"],
            "FEEDBACK_PREFERENCE_SALARY_FIT",
        )
        unknown_rows = {
            row["dimension"]: row
            for row in rescored["unknown-job"]["components"]["scoring_contributions"]
        }
        self.assertIsNone(unknown_rows["feedback_preference_salary"]["raw_score"])
        self.assertIsNone(
            unknown_rows["feedback_preference_salary"]["weighted_contribution"],
        )

        # Re-running scoring with the same reviewed decision is byte-stable.
        snapshot = deepcopy(rescored)
        self._rescore_selected_search()
        self.assertEqual(self._matches(), snapshot)
        self.assertEqual(self._matches("other"), other_before)
        self.assertEqual(self.store.profile("fixture"), profile_before)
        self.assertEqual(self._criteria(), criteria_before)
        self.assertEqual(
            {job["id"]: evaluate_search(criteria_before, job)["matched"] for job in jobs},
            eligibility_before,
        )
        self.assertEqual(self.store.count("applications"), 0)
        self.assertEqual(self.store.count("worker_operations"), 0)

    def test_company_seniority_and_overall_preferences_bind_exact_identities(self):
        self._rescore_selected_search()
        baseline = self._matches()
        self._apply("aligned-job", "BAD_COMPANY", "company", "increase", "company")
        self._apply("aligned-job", "TOO_SENIOR", "seniority", "increase", "seniority")
        self._apply("aligned-job", "GOOD_MATCH", "overall", "increase", "overall")
        self._rescore_selected_search()
        rescored = self._matches()

        self.assertLess(rescored["aligned-job"]["score"], baseline["aligned-job"]["score"])
        aligned_rows = {
            row["dimension"]: row
            for row in rescored["aligned-job"]["components"]["scoring_contributions"]
        }
        self.assertEqual(aligned_rows["feedback_preference_company"]["raw_score"], 20.0)
        self.assertEqual(aligned_rows["feedback_preference_seniority"]["raw_score"], 20.0)
        self.assertEqual(aligned_rows["feedback_preference_overall"]["raw_score"], 100.0)
        self.assertIn("SENIOR", aligned_rows["feedback_preference_seniority"]["explanation"])

        for job_id in ("mismatch-job", "unknown-job", "wrongtech-job"):
            self.assertEqual(rescored[job_id]["score"], baseline[job_id]["score"])
            rows = {
                row["dimension"]: row
                for row in rescored[job_id]["components"]["scoring_contributions"]
            }
            for dimension in ("company", "seniority", "overall"):
                name = f"feedback_preference_{dimension}"
                self.assertIsNone(rows[name]["raw_score"], (job_id, dimension))
                self.assertEqual(rows[name]["provenance"], {"source": "UNKNOWN"})

    def test_decrease_direction_changes_emphasis_but_not_hard_rules(self):
        self._rescore_selected_search()
        baseline = self._matches()
        self._apply("aligned-job", "BAD_SALARY", "salary", "decrease", "salary-decrease")
        self._rescore_selected_search()
        rescored = self._matches()
        rows = {
            row["dimension"]: row
            for row in rescored["mismatch-job"]["components"]["scoring_contributions"]
        }
        self.assertEqual(rows["feedback_preference_salary"]["weight"], 5.0)
        self.assertEqual(rows["feedback_preference_salary"]["raw_score"], 0.0)
        self.assertLess(rescored["mismatch-job"]["score"], baseline["mismatch-job"]["score"])
        self.assertGreater(rescored["mismatch-job"]["score"], 36.0)

    def test_ordinary_match_recalculate_and_breakdown_include_feedback_receipt(self):
        baseline = self._matches()
        self.assertEqual(baseline["mismatch-job"]["score"], 50.0)
        self.assertEqual(baseline["unknown-job"]["score"], 100.0)
        self._apply("aligned-job", "BAD_SALARY", "salary", "increase", "ordinary-salary")
        recalculate(self.store, "fixture")
        rescored = self._matches()

        self.assertEqual(rescored["mismatch-job"]["score"], 43.48)
        receipt = rescored["mismatch-job"]["components"]["feedback_preference_score"]
        self.assertEqual(receipt["scope"], "ordinary")
        self.assertEqual(receipt["score_before_feedback_preferences"], 50.0)
        self.assertEqual(validate_feedback_receipt(50.0, receipt), 43.48)
        self.assertEqual(rescored["aligned-job"]["score"], 100.0)
        self.assertEqual(rescored["unknown-job"]["score"], 100.0)
        unknown_receipt = rescored["unknown-job"]["components"]["feedback_preference_score"]
        self.assertIsNone(unknown_receipt["contributions"][0]["raw_score"])

        breakdown = build_saved_match_breakdown(
            rescored["mismatch-job"]["score"],
            rescored["mismatch-job"]["components"],
        )
        self.assertEqual(breakdown["state"], "READY")
        self.assertEqual(breakdown["signed_subtotal"], 43.48)
        self.assertEqual(breakdown["negative_factors"][0]["dimension"],
                         "feedback_preference_salary")
        self.assertEqual(breakdown["negative_factors"][0]["points"], -6.52)

    def test_match_explanation_api_readback_is_current_and_detects_preference_changes(self):
        profile = self.store.profile("fixture")
        self._apply("aligned-job", "BAD_SALARY", "salary", "increase", "api-salary")
        self._rescore_selected_search()
        url = (
            "/profiles/fixture/search-profiles/feedback-search/jobs/mismatch-job"
            "/match-explanation"
        )
        before_read = self._matches()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["score"], before_read["mismatch-job"]["score"])
        rows = {row["dimension"]: row for row in body["scoring_contributions"]}
        self.assertEqual(rows["feedback_preference_salary"]["raw_score"], 0.0)
        self.assertEqual(rows["feedback_preference_salary"]["weight"], 15.0)
        self.assertEqual(self._matches(), before_read)
        snapshot = _scoring_snapshot(
            self._criteria(), before_read["mismatch-job"],
            job=next(
                job for job in self._raw_jobs() if job["id"] == "mismatch-job"
            ),
            profile=profile,
            feedback_preferences=list_feedback_preferences(
                self.store, "fixture",
            )["items"],
        )
        assert any(
            row["dimension"] == "feedback_preference_salary" for row in snapshot
        )
        breakdown = build_saved_match_breakdown(
            body["score"], before_read["mismatch-job"]["components"],
        )
        self.assertEqual(breakdown["state"], "READY")
        self.assertEqual(breakdown["total_score"], body["score"])

        compare_url = (
            "/profiles/fixture/search-profiles/feedback-search/jobs/compare"
        )
        compared = self.client.post(compare_url, json={
            "job_ids": ["aligned-job", "mismatch-job"],
        })
        self.assertEqual(compared.status_code, 200, compared.text)
        self.assertIn("jobs", compared.json())

        # A new reviewed preference without rescoring makes the saved
        # explanation fail closed as stale instead of claiming a current score.
        self._apply(
            "aligned-job", "WRONG_TECHNOLOGY", "technology", "increase",
            "api-technology",
        )
        stale = self.client.get(url)
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(
            stale.json()["detail"]["code"], "MATCH_EXPLANATION_STALE_CONTEXT",
        )
        self.assertEqual(self._matches(), before_read)
        stale_compare = self.client.post(compare_url, json={
            "job_ids": ["aligned-job", "mismatch-job"],
        })
        self.assertEqual(stale_compare.status_code, 409, stale_compare.text)
        self.assertEqual(
            stale_compare.json()["detail"]["code"],
            "JOB_COMPARISON_STALE_CONTEXT",
        )

        self._rescore_selected_search()
        refreshed = self.client.get(url)
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        refreshed_rows = {
            row["dimension"]: row for row in refreshed.json()["scoring_contributions"]
        }
        self.assertIn("feedback_preference_salary", refreshed_rows)
        self.assertIn("feedback_preference_technology", refreshed_rows)
        self.assertEqual(refreshed.json()["score"], self._matches()["mismatch-job"]["score"])

    def test_saved_search_capture_context_tracks_feedback_preference_digest(self):
        context_before = capture_context(self.store, "fixture", "feedback-search")
        self.assertIn("feedback_preferences_sha256", context_before)
        profile = self.store.profile("fixture")
        criteria = self._criteria()
        baseline_matches = self._matches()
        results = []
        for job in self._raw_jobs():
            baseline = {"score": baseline_matches[job["id"]]["score"], "missing": []}
            composed = compose_selected_search_match(
                job, baseline, criteria, candidate_profile=profile,
            )
            results.append({
                "job_id": job["id"], "job_input_sha256": job_input_sha256(job),
                "score": composed["score"], "missing": [],
                "components": {
                    "method": "structured_required_skills",
                    "skill_evidence_coverage": {
                        "covered_weight": 0.0, "possible_weight": 0.0,
                        "percentage": baseline["score"],
                    },
                    "scoring_profile": composed["scoring_profile"],
                    "scoring_contributions": composed["scoring_contributions"],
                },
            })
        persisted = persist_captured_results(
            self.store, context=context_before, request_id="feedback-context",
            evaluated_at=datetime(2026, 12, 20, 12, tzinfo=timezone.utc),
            results=results,
        )
        self.assertFalse(persisted["replayed"])
        self.assertEqual(
            read_latest_captured_results(self.store, "fixture", "feedback-search"),
            {key: value for key, value in persisted.items() if key != "replayed"},
        )

        legacy_context = {
            key: value for key, value in context_before.items()
            if key != "feedback_preferences_sha256"
        }
        legacy_results = deepcopy(results)
        legacy_persisted = persist_captured_results(
            self.store, context=legacy_context, request_id="legacy-context",
            evaluated_at=datetime(2026, 12, 20, 12, 0, 0, 500000, tzinfo=timezone.utc),
            results=legacy_results,
        )
        self.assertEqual(legacy_persisted["context"], legacy_context)
        self.assertEqual(
            read_latest_captured_results(self.store, "fixture", "feedback-search"),
            {key: value for key, value in legacy_persisted.items() if key != "replayed"},
        )

        self._apply("aligned-job", "BAD_SALARY", "salary", "increase", "context-salary")
        context_after = capture_context(self.store, "fixture", "feedback-search")
        self.assertNotEqual(
            context_before["feedback_preferences_sha256"],
            context_after["feedback_preferences_sha256"],
        )
        with self.assertRaisesRegex(ValueError, "SEARCH_MATCH_CONTEXT_STALE"):
            read_latest_captured_results(self.store, "fixture", "feedback-search")
        with self.assertRaisesRegex(ValueError, "SEARCH_MATCH_CONTEXT_STALE"):
            persist_captured_results(
                self.store, context=context_before, request_id="feedback-context-new",
                evaluated_at=datetime(2026, 12, 20, 12, 0, 1, tzinfo=timezone.utc),
                results=results,
            )

    def test_legacy_default_saved_search_explanation_supports_feedback_rows(self):
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.search_profiles).where(
                m.search_profiles.c.id == "feedback-search",
            )).mappings().one()
            criteria = deepcopy(row["criteria"])
            criteria.pop("role_scoring_profile", None)
            connection.execute(m.search_profiles.update().where(
                m.search_profiles.c.id == "feedback-search",
            ).values(criteria=criteria))
        self._apply("aligned-job", "BAD_SALARY", "salary", "increase", "legacy-default")
        self._rescore_selected_search()
        stored = self._matches()["mismatch-job"]
        self.assertEqual(
            stored["components"]["scoring_profile"]["selection"], "LEGACY_DEFAULT",
        )
        dimensions = {
            row["dimension"] for row in stored["components"]["scoring_contributions"]
        }
        self.assertEqual(
            dimensions, {"skills", "feedback_preference_salary"},
        )
        url = (
            "/profiles/fixture/search-profiles/feedback-search/jobs/mismatch-job"
            "/match-explanation"
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["resolution"], "LEGACY_DEFAULT")
        rows = {row["dimension"]: row for row in body["scoring_contributions"]}
        self.assertEqual(rows["feedback_preference_salary"]["raw_score"], 0.0)
        self.assertEqual(rows["skills"]["raw_score"], 50.0)
        self.assertEqual(body["score"], stored["score"])
        breakdown = build_saved_match_breakdown(body["score"], stored["components"])
        self.assertEqual(breakdown["state"], "READY")

    def test_manual_capture_legacy_writer_records_feedback_receipt(self):
        self._apply("aligned-job", "BAD_SALARY", "salary", "increase", "manual-salary")
        self._save_search("legacy-search", "fixture")
        captured = capture_manual_job(self.store, {
            "request_id": "manual-feedback-job",
            "title": "Systems Administrator",
            "company": "Manual Fixture Employer",
            "description": "Python and Linux role with a stated salary range.",
            "reference_url": "https://jobs.example.invalid/manual-feedback",
            "application_url": "https://apply.example.invalid/manual-feedback",
            "profile_id": "fixture",
        })
        job_id = captured["job"]["id"]
        match = captured["job"]["match"]
        receipt = match["components"]["feedback_preference_score"]
        self.assertEqual(receipt["scope"], "ordinary")
        self.assertEqual(
            match["components"]["scoring_method_version"], "preferred-denial-points-v1",
        )
        self.assertEqual(
            validate_feedback_receipt(
                receipt["score_before_feedback_preferences"], receipt,
                expected_scope="ordinary",
            ),
            match["score"],
        )
        self.assertEqual(self.store.job(job_id, profile_id="fixture")["id"], job_id)
        explanation = self.client.get(
            f"/profiles/fixture/search-profiles/legacy-search/jobs/{job_id}"
            "/match-explanation",
        )
        self.assertEqual(explanation.status_code, 200, explanation.text)
        body = explanation.json()
        self.assertEqual(body["resolution"], "LEGACY_DEFAULT")
        self.assertEqual(body["score"], match["score"])
        self.assertEqual(
            body["scoring_contributions"][0]["raw_score"], match["score"],
        )

    def test_preparation_admission_snapshot_uses_feedback_adjusted_score(self):
        from services.matching.preparation_priority import admission_snapshot

        profile = self.store.profile("fixture")
        job = next(
            row for row in self._raw_jobs() if row["id"] == "mismatch-job"
        )
        baseline = admission_snapshot(
            job, profile, "2026-12-24T01:00:00+00:00",
        )
        self.assertEqual(baseline["match_score"], 50.0)
        self._apply(
            "aligned-job", "BAD_SALARY", "salary", "increase",
            "preparation-salary",
        )
        recalculate(self.store, "fixture")
        adjusted = admission_snapshot(
            job, profile, "2026-12-24T01:00:00+00:00",
            feedback_preferences=list_feedback_preferences(
                self.store, "fixture",
            )["items"],
        )
        self.assertEqual(adjusted["match_score"], 43.48)
        self.assertEqual(
            adjusted["match_score"],
            self._matches()["mismatch-job"]["score"],
        )

    def test_legacy_default_explanations_and_compare_reconcile_feedback_and_denial(self):
        profile = deepcopy(self.store.profile("fixture"))
        profile["facts"].append({
            "id": "kubernetes-denial", "kind": "skill",
            "text": "No experience with Kubernetes",
            "source": "approved fixture", "verified": True,
            "user_approved": True, "confidence": 100,
        })
        profile["preferences"]["salary_expectations"] = "$90,000-$110,000 per year"
        self.store.save_profile(profile)
        self._save_search("legacy-denial-search", "fixture")
        with self.store.engine.begin() as connection:
            rows = (
                ("legacy-target-job", "company-a", "legacy-target", "Systems Administrator", {
                    "required_skills": ["Python"],
                    "preferred_skills": ["Kubernetes"],
                    "skill_evidence": "structured_requirements",
                    "salary_min": 50000, "salary_max": 60000,
                    "salary_currency": "USD", "salary_period": "YEAR",
                    "salary_source": "EMPLOYER_PROVIDED",
                }),
                ("legacy-control-job", "company-b", "legacy-control", "Systems Administrator", {
                    "required_skills": ["Python"],
                    "skill_evidence": "structured_requirements",
                    "salary_min": 95000, "salary_max": 105000,
                    "salary_currency": "USD", "salary_period": "YEAR",
                    "salary_source": "EMPLOYER_PROVIDED",
                }),
            )
            for job_id, company_id, requisition, title, attributes in rows:
                upsert(connection, m.jobs, {
                    "id": job_id, "company_id": company_id,
                    "requisition": requisition, "title": title,
                    "description": "Synthetic legacy-default breakdown fixture.",
                    "skills": (
                        ["Python", "Kubernetes"]
                        if job_id == "legacy-target-job" else ["Python"]
                    ),
                    "location": "Remote", "remote_type": "REMOTE",
                    "attributes": attributes,
                })
                upsert(connection, m.routes, {
                    "id": f"route-{job_id}", "job_id": job_id,
                    "company_id": company_id, "provider": "GREENHOUSE",
                    "tenant": "synthetic", "requisition": requisition,
                    "url": f"https://{company_id}.example.test/apply/{job_id}",
                })
        recalculate(self.store, "fixture")
        target = self._matches()["legacy-target-job"]
        self.assertEqual(target["score"], 63.67)
        self.assertEqual(target["components"]["preferred_skill_deduction_points"], 3.0)
        feedback = record_feedback(
            self.store, "fixture", "legacy-target-job", "BAD_SALARY",
            "legacy-denial-feedback",
        )
        apply_feedback_preference(
            self.store, "fixture", feedback["feedback"]["id"],
            "salary", "increase", "legacy-denial-apply",
        )
        recalculate(self.store, "fixture")
        rescored = self._matches()["legacy-target-job"]
        self.assertEqual(rescored["score"], 55.37)
        self.assertEqual(
            rescored["components"]["feedback_preference_score"]
            ["score_before_feedback_preferences"],
            63.67,
        )

        explanation_url = (
            "/profiles/fixture/search-profiles/legacy-denial-search/jobs/"
            "legacy-target-job/match-explanation"
        )
        response = self.client.get(explanation_url)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["score"], 55.37)
        self.assertEqual(body["resolution"], "LEGACY_DEFAULT")
        self.assertEqual(body["preferred_skill_deduction_points"], 3.0)
        self.assertEqual(
            body["feedback_preference_score"],
            rescored["components"]["feedback_preference_score"],
        )
        rows = {row["dimension"]: row for row in body["scoring_contributions"]}
        self.assertEqual(
            set(rows), {
                "skills", "feedback_preference_salary",
                "preferred_skill_deduction_kubernetes",
            },
        )
        self.assertEqual(rows["skills"]["weighted_contribution"], 66.67)
        self.assertEqual(
            rows["feedback_preference_salary"]["weighted_contribution"], -8.3,
        )
        self.assertEqual(rows["preferred_skill_deduction_kubernetes"]
                         ["weighted_contribution"], -3.0)
        self.assertEqual(rows["preferred_skill_deduction_kubernetes"]
                         ["provenance"]["source"], "EXPLICIT_APPROVED_DENIAL")
        self.assertIn("Kubernetes", rows["preferred_skill_deduction_kubernetes"]
                      ["explanation"])
        self.assertEqual(
            round(sum(row["weighted_contribution"] for row in rows.values()), 2),
            body["score"],
        )

        compare_url = (
            "/profiles/fixture/search-profiles/legacy-denial-search/jobs/compare"
        )
        compared = self.client.post(compare_url, json={
            "job_ids": ["legacy-target-job", "legacy-control-job"],
        })
        self.assertEqual(compared.status_code, 200, compared.text)
        compared_jobs = {
            job["job_id"]: job for job in compared.json()["jobs"]
        }
        target_job = compared_jobs["legacy-target-job"]
        self.assertEqual(target_job["match_score"], 55.37)
        self.assertEqual(
            target_job["scoring_contributions"], body["scoring_contributions"],
        )
        self.assertEqual(
            round(sum(
                row["weighted_contribution"]
                for row in target_job["scoring_contributions"]
                if row["weighted_contribution"] is not None
            ), 2),
            target_job["match_score"],
        )
        control = compared_jobs["legacy-control-job"]
        self.assertEqual(control["match_score"], 100.0)
        self.assertEqual(
            round(sum(
                row["weighted_contribution"]
                for row in control["scoring_contributions"]
                if row["weighted_contribution"] is not None
            ), 2),
            control["match_score"],
        )

        # The selected-search recalculation path for a legacy-default search
        # keeps its composed contributions and appends the denial deduction.
        criteria = self._criteria("legacy-denial-search")
        recalculate(
            self.store, "fixture", candidate_job_ids=["legacy-target-job"],
            scoring_criteria=criteria,
        )
        selected = self._matches()["legacy-target-job"]
        self.assertEqual(selected["score"], 54.97)
        self.assertEqual(
            selected["components"]["scoring_method_scope"], "selected_search",
        )
        selected_response = self.client.get(explanation_url)
        self.assertEqual(selected_response.status_code, 200, selected_response.text)
        selected_body = selected_response.json()
        self.assertEqual(selected_body["score"], 54.97)
        selected_rows = {
            row["dimension"]: row for row in selected_body["scoring_contributions"]
        }
        self.assertEqual(
            set(selected_rows), {
                "skills", "feedback_preference_salary",
                "preferred_skill_deduction_kubernetes",
            },
        )
        self.assertEqual(
            round(sum(
                row["weighted_contribution"]
                for row in selected_rows.values()
                if row["weighted_contribution"] is not None
            ), 2),
            selected_body["score"],
        )


if __name__ == "__main__":
    unittest.main()
