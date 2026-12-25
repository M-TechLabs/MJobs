"""Persisted match rationale and immutable brief versions for MJ-REF-053 (#464)."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.job_decision_briefs import (
    job_decision_brief_versions as brief_versions,
)
from packages.persistence.store import Store
from services.discovery.lifecycle import capture_revision
from services.discovery.manual_capture import capture_manual_job
from services.discovery.matching import recalculate
from services.discovery.search_profiles import save_search_profile
from services.matching.job_decision_brief import _digest, _resolve_pointer
from tests.integration.test_spine import PROFILE


class JobDecisionBriefRationaleVersionsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-decision-brief-v-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'brief-versions.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def _capture_job(self, request_id="brief-versions"):
        response = self.client.post("/jobs/manual", json={
            "request_id": request_id,
            "title": "Backend Engineer",
            "company": "Synthetic Co",
            "description": (
                "Required skills: Python. Terraform experience is required.\n"
                "Maintain production services."
            ),
            "reference_url": f"https://jobs.example.test/{request_id}",
            "profile_id": "fixture",
        })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["job"]["id"]

    def _url(self, job_id, suffix=""):
        return f"/profiles/fixture/jobs/{job_id}/decision-brief{suffix}"

    def _append_revision(self, job_id, description):
        with self.store.engine.begin() as connection:
            job = dict(connection.execute(
                select(m.jobs).where(m.jobs.c.id == job_id)
            ).mappings().one())
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == job_id,
            ).values(description=description))
            updated = {**job, "description": description}
            capture_revision(
                connection, updated, recorded_at="2026-12-24T15:00:00Z",
                observed_at="2026-12-24T15:00:00Z",
            )

    def _selected_search_criteria(self, weights):
        save_search_profile(self.store, {
            "id": "brief-search",
            "profile_id": "fixture",
            "name": "Brief search",
            "enabled": False,
            "include_titles": [],
            "exclude_titles": [],
            "required_keywords": [],
            "optional_keywords": [],
            "excluded_keywords": [],
            "exact_phrases": [],
            "technology_aliases": {},
            "remote": "ANY",
            "employment_types": [],
            "source_ids": [],
        })
        with self.store.engine.begin() as connection:
            criteria = dict(connection.execute(
                select(m.search_profiles.c.criteria).where(
                    m.search_profiles.c.id == "brief-search",
                )
            ).scalar_one())
            criteria["role_scoring_profile"] = {
                "id": "brief-scoring",
                "version": "v1",
                "schema_version": 1,
                "role_family": "Synthetic Brief Role",
                "weights": weights,
                "thresholds": {},
            }
            connection.execute(m.search_profiles.update().where(
                m.search_profiles.c.id == "brief-search",
            ).values(criteria=criteria))
        return criteria

    def test_persisted_match_rationale_cites_job_and_profile_snapshot_evidence(self):
        job_id = self._capture_job("brief-rationale")
        response = self.client.get(self._url(job_id))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["schema_version"], 3)
        self.assertEqual(
            body["content_sha256"],
            _digest({key: value for key, value in body.items() if key != "content_sha256"}),
        )
        rationale = body["match_rationale"]
        self.assertEqual(rationale["state"], "PARTIAL")
        factors = {factor["skill"]: factor for factor in rationale["factors"]}
        python = factors["Python"]
        self.assertEqual(python["state"], "POSITIVE_MATCH_INFERENCE")
        self.assertEqual(python["attribution"], "INFERENCE_FROM_APPROVED_PROFILE_FACT")
        self.assertEqual(python["profile_fact_refs"], ["career_facts:python"])
        self.assertEqual(python["profile_fact_ref"], "career_facts:python")
        self.assertTrue(python["job_evidence_ref"].startswith("/canonical_job/"))
        self.assertIn(python["job_evidence_ref"], python["inference"])
        self.assertIn("career_facts:python", python["inference"])
        self.assertIn("Python", python["inference"])
        terraform = factors["Terraform"]
        self.assertEqual(terraform["state"], "UNKNOWN")
        self.assertEqual(terraform["reason"], "NO_APPROVED_PROFILE_EVIDENCE")
        self.assertIn("not a qualification judgement", terraform["inference"])
        self.assertNotIn("qualification", terraform["inference"].replace(
            "not a qualification judgement", ""))
        self.assertIn("MATCH_FACTOR_PROFILE_EVIDENCE_MISSING", body["unknowns"])
        self.assertNotIn("MATCH_RATIONALE_STALE_OR_UNBOUND", body["unknowns"])

        with self.store.engine.connect() as connection:
            job = dict(connection.execute(
                select(m.jobs).where(m.jobs.c.id == job_id)
            ).mappings().one())
            snapshot = {
                "canonical_job": job,
                "description_revision": None,
                "posting": None,
                "posting_snapshot": None,
                "posting_candidate": None,
            }
            resolved = _resolve_pointer(snapshot, python["job_evidence_ref"])
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved[0], "Python")

        versions = self.client.get(self._url(job_id, "/versions"))
        self.assertEqual(versions.status_code, 200, versions.text)
        payload = versions.json()
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["versions"][0]["sequence"], 1)
        self.assertEqual(payload["versions"][0]["content_sha256"], body["content_sha256"])

    def test_versions_retained_when_description_and_profile_change(self):
        job_id = self._capture_job("brief-versions")
        first = self.client.get(self._url(job_id))
        self.assertEqual(first.status_code, 200, first.text)
        first_body = first.json()

        self._append_revision(
            job_id,
            "Required skills: Python. Terraform experience is required.\n"
            "Maintain newer production services.",
        )
        recalculate(self.store, "fixture")
        second = self.client.get(self._url(job_id))
        self.assertEqual(second.status_code, 200, second.text)
        second_body = second.json()
        self.assertNotEqual(first_body["scope"]["source_version"],
                            second_body["scope"]["source_version"])
        self.assertNotEqual(first_body["content_sha256"], second_body["content_sha256"])
        self.assertIn("Maintain newer production services.",
                      [row["text"] for row in second_body["responsibilities"]])

        updated_profile = deepcopy(PROFILE)
        updated_profile["facts"] = [
            *updated_profile["facts"],
            {
                "id": "terraform", "text": "Terraform", "kind": "skill",
                "source": "fictional-test-profile", "verified": True,
                "user_approved": True, "confidence": 100,
            },
        ]
        self.store.save_profile(updated_profile)
        recalculate(self.store, "fixture")
        third = self.client.get(self._url(job_id))
        self.assertEqual(third.status_code, 200, third.text)
        third_body = third.json()
        self.assertNotEqual(second_body["scope"]["profile_version"],
                            third_body["scope"]["profile_version"])
        self.assertNotEqual(second_body["content_sha256"], third_body["content_sha256"])
        third_factors = {row["skill"]: row for row in third_body["match_rationale"]["factors"]}
        self.assertEqual(third_factors["Terraform"]["state"], "POSITIVE_MATCH_INFERENCE")

        # A repeated read of the same immutable scope adds no duplicate version.
        repeated = self.client.get(self._url(job_id))
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(repeated.json()["content_sha256"], third_body["content_sha256"])

        history = self.client.get(self._url(job_id, "/versions")).json()
        self.assertEqual(history["count"], 3)
        self.assertEqual([row["sequence"] for row in history["versions"]], [1, 2, 3])
        self.assertEqual(
            [row["content_sha256"] for row in history["versions"]],
            [first_body["content_sha256"], second_body["content_sha256"],
             third_body["content_sha256"]],
        )
        self.assertEqual(
            [row["profile_version"] for row in history["versions"]],
            [first_body["scope"]["profile_version"],
             second_body["scope"]["profile_version"],
             third_body["scope"]["profile_version"]],
        )
        for sequence, expected in ((1, first_body), (2, second_body), (3, third_body)):
            retained = self.client.get(self._url(job_id, f"/versions/{sequence}"))
            self.assertEqual(retained.status_code, 200, retained.text)
            self.assertEqual(retained.json()["brief"], expected)
            self.assertEqual(retained.json()["sequence"], sequence)

        missing = self.client.get(self._url(job_id, "/versions/99"))
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json()["detail"]["code"],
                         "JOB_DECISION_BRIEF_VERSION_NOT_FOUND")

        with self.store.engine.begin() as connection:
            connection.execute(brief_versions.update().where(
                brief_versions.c.profile_id == "fixture",
                brief_versions.c.job_id == job_id,
                brief_versions.c.sequence == 1,
            ).values(source_sha256="0" * 64))
        tampered = self.client.get(self._url(job_id, "/versions/1"))
        self.assertEqual(tampered.status_code, 409, tampered.text)
        self.assertEqual(tampered.json()["detail"]["code"],
                         "DECISION_BRIEF_VERSION_CORRUPT")

    def test_selected_search_contributions_resolve_real_evidence_and_reject_fabrication(self):
        profile = deepcopy(PROFILE)
        profile["preferences"] = {
            "desired_roles": ["Backend Engineer"],
            "salary_expectations": "$90000-$110000 per year",
        }
        self.store.save_profile(profile)
        job_id = self._capture_job("brief-selected-search")
        with self.store.engine.begin() as connection:
            row = dict(connection.execute(
                select(m.jobs).where(m.jobs.c.id == job_id)
            ).mappings().one())
            attributes = dict(row["attributes"])
            attributes.update({
                "salary_min": 90000, "salary_max": 110000,
                "salary_currency": "USD", "salary_period": "YEAR",
                "salary_source": "EMPLOYER_PROVIDED",
            })
            attributes["specialized_signals"] = {
                "ai_intensity": {
                    "score": 80,
                    "provenance": {
                        "source": "job_metadata", "evidence_ref": "signal-1",
                    },
                },
            }
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == job_id,
            ).values(attributes=attributes))
        criteria = self._selected_search_criteria({
            "skills": 40, "title": 20, "salary": 20, "ai_intensity": 20,
        })
        recalculate(self.store, "fixture", scoring_criteria=criteria)

        response = self.client.get(self._url(job_id))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        rationale = body["match_rationale"]
        self.assertIn(rationale["state"], {"READY", "PARTIAL"})
        self.assertNotIn("MATCH_FACTOR_EVIDENCE_UNRESOLVED", body["unknowns"])
        by_dimension = {
            factor["dimension"]: factor
            for factor in rationale["factors"] if factor["dimension"] != "skills"
        }
        title = by_dimension["title"]
        self.assertEqual(title["state"], "POSITIVE_MATCH_INFERENCE")
        self.assertEqual(title["job_evidence_ref"], "/canonical_job/title")
        self.assertIn("/canonical_job/title", title["inference"])
        self.assertIn("preferences.desired_roles", title["inference"])
        self.assertEqual(title["profile_preference_fields"],
                         ["preferences.desired_roles"])
        salary = by_dimension["salary"]
        self.assertEqual(salary["state"], "POSITIVE_MATCH_INFERENCE")
        self.assertEqual(
            salary["job_evidence_ref"],
            "/canonical_job/attributes/salary_min",
        )
        self.assertIn("preferences.salary_expectations", salary["inference"])
        signal = by_dimension["ai_intensity"]
        self.assertEqual(signal["state"], "POSITIVE_MATCH_INFERENCE")
        self.assertEqual(
            signal["job_evidence_ref"],
            "/canonical_job/attributes/specialized_signals/ai_intensity/score",
        )
        self.assertIn(signal["job_evidence_ref"], signal["inference"])
        with self.store.engine.connect() as connection:
            job = dict(connection.execute(
                select(m.jobs).where(m.jobs.c.id == job_id)
            ).mappings().one())
            self.assertEqual(
                _resolve_pointer({"canonical_job": job}, title["job_evidence_ref"])[0],
                "Backend Engineer",
            )
            self.assertEqual(
                _resolve_pointer({"canonical_job": job},
                                 signal["job_evidence_ref"])[0],
                80,
            )
        # The same persisted match remains explainable without the search row
        # (the fallback deterministic validation still checks every evidence ref).
        with self.store.engine.begin() as connection:
            connection.execute(m.search_profiles.delete().where(
                m.search_profiles.c.id == "brief-search",
            ))
        without_search = self.client.get(self._url(job_id))
        self.assertEqual(without_search.status_code, 200, without_search.text)
        self.assertIn("MATCH_RATIONALE_SCORING_PROFILE_UNVERIFIED",
                      without_search.json()["unknowns"])
        self.assertEqual(
            {factor["dimension"]: factor for factor in
             without_search.json()["match_rationale"]["factors"]
             if factor["dimension"] != "skills"},
            by_dimension,
        )

        # Without saved criteria the fallback checks evidence and arithmetic but
        # explicitly marks scale-ambiguous weights as unverified.
        with self.store.engine.begin() as connection:
            original_components = dict(connection.execute(
                select(m.matches.c.components).where(
                    m.matches.c.job_id == job_id,
                    m.matches.c.profile_id == "fixture",
                )
            ).scalar_one())
            doubled = dict(original_components)
            doubled["scoring_contributions"] = [
                {**row, "weight": row["weight"] * 2}
                for row in original_components["scoring_contributions"]
            ]
            connection.execute(m.matches.update().where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == "fixture",
            ).values(components=doubled))
        fallback = self.client.get(self._url(job_id))
        self.assertEqual(fallback.status_code, 200, fallback.text)
        fallback_body = fallback.json()
        self.assertIn("MATCH_RATIONALE_SCORING_PROFILE_UNVERIFIED",
                      fallback_body["unknowns"])
        self.assertNotEqual(fallback_body["match_rationale"]["state"], "READY")
        self.assertTrue(fallback_body["match_rationale"]["factors"])

        with self.store.engine.begin() as connection:
            match = dict(connection.execute(
                select(m.matches).where(
                    m.matches.c.job_id == job_id,
                    m.matches.c.profile_id == "fixture",
                )
            ).mappings().one())
            components = dict(match["components"])
            components["scoring_contributions"] = [{
                "dimension": "skills",
                "weight": 100.0,
                "raw_score": 100.0,
                "weighted_contribution": 100.0,
                "explanation": "Fabricated perfect match.",
                "provenance": {
                    "source": "USER_APPROVED_EXPERIENCE_FACTS",
                    "evidence_ref": "python",
                },
            }]
            connection.execute(m.matches.update().where(
                m.matches.c.id == match["id"],
            ).values(components=components))
        fabricated = self.client.get(self._url(job_id))
        self.assertEqual(fabricated.status_code, 200, fabricated.text)
        fabricated_body = fabricated.json()
        self.assertEqual(fabricated_body["match_rationale"],
                         {"state": "UNKNOWN", "factors": []})
        self.assertIn("MATCH_RATIONALE_CONTRIBUTIONS_INVALID",
                      fabricated_body["unknowns"])
        self.assertNotIn("Fabricated perfect match", fabricated.text)
        self.assertEqual(
            fabricated_body["content_sha256"],
            _digest({key: value for key, value in fabricated_body.items()
                     if key != "content_sha256"}),
        )

    def test_selected_search_preferred_denial_uses_legacy_baseline(self):
        profile = deepcopy(PROFILE)
        profile["preferences"] = {"desired_roles": ["Backend Engineer"]}
        profile["facts"] = [
            {
                "id": "active-directory", "text": "Active Directory",
                "kind": "skill", "source": "fictional-test-profile",
                "verified": True, "user_approved": True, "confidence": 100,
            },
            {
                "id": "preferred-kubernetes-denial",
                "text": "No experience with Kubernetes",
                "kind": "skill", "source": "fictional-test-profile",
                "verified": True, "user_approved": True, "confidence": 100,
            },
        ]
        self.store.save_profile(profile)
        job_id = self._capture_job("brief-denied-preferred")
        with self.store.engine.begin() as connection:
            row = dict(connection.execute(
                select(m.jobs).where(m.jobs.c.id == job_id)
            ).mappings().one())
            attributes = dict(row["attributes"])
            attributes.update({
                "skill_evidence": "structured_requirements",
                "required_skills": ["Active Directory"],
                "preferred_skills": ["K8s", "Kubernetes"],
                "nice_to_have_skills": [],
            })
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == job_id,
            ).values(
                skills=["Active Directory", "K8s", "Kubernetes"],
                attributes=attributes,
            ))
        criteria = self._selected_search_criteria({"skills": 100, "title": 100})
        recalculate(self.store, "fixture", scoring_criteria=criteria)
        stored_match = self.store.job(job_id, profile_id="fixture")["match"]
        self.assertEqual(
            stored_match["components"]["score_before_preferred_denial"], 83.33,
        )
        self.assertEqual(stored_match["score"], 80.33)
        skills_row = next(
            row for row in stored_match["components"]["scoring_contributions"]
            if row["dimension"] == "skills"
        )
        self.assertEqual(skills_row["raw_score"], 66.67)

        response = self.client.get(self._url(job_id))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertNotEqual(body["match_rationale"]["state"], "UNKNOWN")
        self.assertNotIn("MATCH_RATIONALE_CONTRIBUTIONS_INVALID", body["unknowns"])
        by_skill = {
            factor.get("skill"): factor
            for factor in body["match_rationale"]["factors"]
            if factor.get("skill")
        }
        self.assertEqual(by_skill["Active Directory"]["state"],
                         "POSITIVE_MATCH_INFERENCE")
        denied = by_skill["K8s"]
        self.assertEqual(denied["state"], "UNKNOWN")
        self.assertEqual(
            denied["reason"], "EXPLICIT_NEGATIVE_OR_UNCERTAIN_PROFILE_EVIDENCE",
        )
        self.assertIn("career_facts:preferred-kubernetes-denial",
                      denied["profile_fact_refs"])
        self.assertIn(denied["job_evidence_ref"], denied["inference"])
        title = next(
            factor for factor in body["match_rationale"]["factors"]
            if factor["dimension"] == "title"
        )
        self.assertEqual(title["state"], "POSITIVE_MATCH_INFERENCE")
        self.assertEqual(title["job_evidence_ref"], "/canonical_job/title")

    def test_cross_fact_conflict_cites_supporting_and_conflicting_facts(self):
        profile = deepcopy(PROFILE)
        profile["facts"] = [
            *profile["facts"],
            {
                "id": "python-denial",
                "text": "I have no Python experience",
                "kind": "experience",
                "source": "fictional-test-profile",
                "verified": True,
                "user_approved": True,
                "confidence": 100,
            },
        ]
        self.store.save_profile(profile)
        job_id = self._capture_job("brief-conflict")
        recalculate(self.store, "fixture")
        response = self.client.get(self._url(job_id))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        python = next(
            factor for factor in body["match_rationale"]["factors"]
            if factor.get("skill") == "Python"
        )
        self.assertEqual(python["state"], "UNKNOWN")
        self.assertEqual(python["reason"], "CONFLICTING_APPROVED_PROFILE_EVIDENCE")
        self.assertEqual(
            set(python["profile_fact_refs"]),
            {"career_facts:python", "career_facts:python-denial"},
        )
        self.assertIn("career_facts:python", python["inference"])
        self.assertIn("career_facts:python-denial", python["inference"])
        self.assertIn(python["job_evidence_ref"], python["inference"])
        self.assertIn("MATCH_FACTOR_PROFILE_EVIDENCE_CONFLICT", body["unknowns"])


if __name__ == "__main__":
    unittest.main()
