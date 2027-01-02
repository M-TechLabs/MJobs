"""MJ-REQ-105 confidence tiers through profile-scoped API and export."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence.profile_restore import apply_profile_restore
from packages.persistence.store import Store
from services.data_export import export_profile_backup
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.documents.answers import get_answer_confidence_policy
from services.profile_restore import build_restore_plan
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


FACTS = [
    *PROFILE["facts"],
    {
        "id": "deploy-terraform",
        "text": "I use Terraform for deployments",
        "kind": "skill",
        "source": "Synthetic profile",
        "verified": True,
        "user_approved": True,
        "confidence": 95,
    },
    {
        "id": "deploy-ansible",
        "text": "I use Ansible for configuration.",
        "kind": "skill",
        "source": "Synthetic profile",
        "verified": True,
        "user_approved": True,
        "confidence": 92,
    },
    {
        "id": "deploy-unapproved",
        "text": "I use Kubernetes for deployments.",
        "kind": "skill",
        "source": "Synthetic profile",
        "verified": False,
        "user_approved": True,
        "confidence": 95,
    },
]

DEFAULT_TIER_THRESHOLDS = {
    "EXACT_APPROVED": 1.0,
    "NORMALIZED_APPROVED": 0.99,
    "STRONG_SEMANTIC": 0.95,
    "FUZZY_APPROVED": 0.75,
    "GENERATED_FACTUAL": 0.85,
    "UNKNOWN": 0.30,
}

DEFAULT_POLICY = {
    "minimum_saved_answer_confidence": 80,
    "minimum_question_match_confidence": 0.75,
    "tier_thresholds": DEFAULT_TIER_THRESHOLDS,
}


class AnswerConfidenceTiersApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE, facts=FACTS, answers=[]))
        self.store.save_profile(dict(
            PROFILE, id="other", name="Other fixture",
            email="other@example.test", facts=FACTS, answers=[],
        ))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
        job = self.store.jobs()[0]
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        self.policy_url = "/profiles/fixture/application-answer-confidence-thresholds"
        self.match_url = (
            f"/profiles/fixture/applications/{self.application_id}/answers/match"
        )
        self.generate_url = (
            f"/profiles/fixture/applications/{self.application_id}"
            "/answers/generate-factual"
        )
        self.export_url = (
            f"/profiles/fixture/applications/{self.application_id}/answers/export"
        )
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))
        from apps.api.application_answer_matching import (
            create_application_answer_matching_router,
        )
        self.client.app.include_router(
            create_application_answer_matching_router(self.store),
        )

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def put_profile(self, profile):
        payload = dict(profile)
        current = next(
            (row for row in self.store.profiles() if row["id"] == payload["id"]),
            None,
        )
        if current and "expected_version" not in payload:
            payload["expected_version"] = current["version"]
        return self.client.put("/profiles", json=payload)

    def save_answers(self, answers, *, profile_id="fixture"):
        profile = self.store.profile(profile_id)
        return self.put_profile(dict(
            PROFILE,
            id=profile_id,
            name=profile["name"],
            email=profile["email"],
            facts=FACTS,
            answers=answers,
        ))

    def policy(self, **tier_overrides):
        return {
            "minimum_saved_answer_confidence": 80,
            "minimum_question_match_confidence": 0.75,
            "tier_thresholds": {
                **DEFAULT_TIER_THRESHOLDS,
                **tier_overrides,
            },
        }

    def approved_answer(self, answer_id, question, text=None, confidence=95):
        return {
            "id": answer_id,
            "question": question,
            "text": text or f"Synthetic answer for {answer_id}.",
            "source": "Synthetic review",
            "verified": True,
            "user_approved": True,
            "confidence": confidence,
        }

    def test_per_tier_thresholds_are_profile_scoped_persisted_and_validated(self):
        defaults = self.client.get(self.policy_url)
        self.assertEqual(defaults.status_code, 200, defaults.text)
        self.assertEqual(defaults.json()["policy"], DEFAULT_POLICY)
        self.assertEqual(
            self.client.get(
                "/profiles/other/application-answer-confidence-thresholds",
            ).json()["policy"],
            DEFAULT_POLICY,
        )

        # A legacy two-field payload keeps every per-tier default.
        legacy = self.client.put(self.policy_url, json={
            "minimum_saved_answer_confidence": 90,
            "minimum_question_match_confidence": 0.9,
        })
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(legacy.json()["policy"]["tier_thresholds"],
                         DEFAULT_TIER_THRESHOLDS)

        saved = self.client.put(
            self.policy_url,
            json=self.policy(
                NORMALIZED_APPROVED=1.0,
                STRONG_SEMANTIC=0.99,
                FUZZY_APPROVED=0.95,
                GENERATED_FACTUAL=0.90,
                UNKNOWN=0.0,
            ),
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        expected = self.policy(
            NORMALIZED_APPROVED=1.0,
            STRONG_SEMANTIC=0.99,
            FUZZY_APPROVED=0.95,
            GENERATED_FACTUAL=0.90,
            UNKNOWN=0.0,
        )["tier_thresholds"]
        self.assertEqual(saved.json()["policy"]["tier_thresholds"], expected)
        self.assertEqual(
            self.client.get(
                "/profiles/other/application-answer-confidence-thresholds",
            ).json()["policy"],
            DEFAULT_POLICY,
        )

        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.client.close()
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))
        self.assertEqual(
            self.client.get(self.policy_url).json()["policy"]["tier_thresholds"],
            expected,
        )

        for invalid in (
            {"EXACT_APPROVED": 1.1, **{
                key: value for key, value in DEFAULT_TIER_THRESHOLDS.items()
                if key != "EXACT_APPROVED"}},
            {**DEFAULT_TIER_THRESHOLDS, "EXTRA": 0.5},
            {key: value for key, value in DEFAULT_TIER_THRESHOLDS.items()
             if key != "UNKNOWN"},
            {**DEFAULT_TIER_THRESHOLDS, "UNKNOWN": True},
            {**DEFAULT_TIER_THRESHOLDS, "GENERATED_FACTUAL": -0.1},
        ):
            with self.subTest(invalid=invalid):
                response = self.client.put(self.policy_url, json={
                    "minimum_saved_answer_confidence": 80,
                    "minimum_question_match_confidence": 0.75,
                    "tier_thresholds": invalid,
                })
                self.assertEqual(response.status_code, 422, response.text)

    def test_match_reports_tiers_reasons_and_enforces_per_tier_thresholds(self):
        self.save_answers([
            self.approved_answer(
                "exact",
                "How many years of professional experience have you had?",
                "Five synthetic years.",
            ),
            self.approved_answer(
                "normalized",
                "HOW MANY YEARS OF PROFESSIONAL EXPERIENCE HAVE YOU HAD!",
                "Five synthetic years.",
            ),
            self.approved_answer(
                "semantic",
                "Which programming languages have you used?",
            ),
            self.approved_answer(
                "fuzzy",
                "How many years of professional experience have you had, please?",
                "Five synthetic years.",
            ),
        ])
        cases = (
            (
                "How many years of professional experience have you had?",
                [("exact", "EXACT_APPROVED", 1.0, "IDENTICAL_QUESTION"),
                 ("normalized", "NORMALIZED_APPROVED", 0.99,
                  "CASE_SPACING_OR_PUNCTUATION_VARIANT"),
                 ("fuzzy", "FUZZY_APPROVED", 0.9, "HIGH_WORDING_OVERLAP")],
            ),
            (
                "What coding languages have you worked with?",
                [("semantic", "STRONG_SEMANTIC", 0.95, "CURATED_PARAPHRASE")],
            ),
        )
        for question, expected in cases:
            with self.subTest(question=question):
                response = self.client.post(self.match_url, json={"question": question})
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                observed = {
                    row["answer_id"]: (
                        row["confidence_tier"],
                        row["confidence_tier_score"],
                        row["confidence_reason"],
                    )
                    for row in body["candidates"]
                }
                self.assertEqual({
                    answer_id: observed[answer_id] for answer_id, *_ in expected
                }, {
                    answer_id: (tier, score, reason)
                    for answer_id, tier, score, reason in expected
                })
                top = expected[0]
                self.assertEqual(body["answer_confidence"], {
                    "tier": top[1],
                    "score": top[2],
                    "reason": top[3],
                })

        unknown = self.client.post(self.match_url, json={
            "question": "What is your favorite fictional dessert?",
        })
        self.assertEqual(unknown.status_code, 200, unknown.text)
        self.assertEqual(unknown.json()["candidates"], [])
        self.assertEqual(unknown.json()["answer_confidence"], {
            "tier": "UNKNOWN",
            "score": 0.30,
            "reason": "UNKNOWN_ANSWER",
        })

        for overrides, question, excluded, retained in (
            ({"NORMALIZED_APPROVED": 1.0},
             "How many years of professional experience have you had?",
             "normalized", "exact"),
            ({"STRONG_SEMANTIC": 0.99},
             "What coding languages have you worked with?", "semantic", None),
            ({"FUZZY_APPROVED": 0.95},
             "How many years of professional experience have you had?",
             "fuzzy", None),
        ):
            with self.subTest(thresholds=overrides):
                self.client.put(self.policy_url, json=self.policy(**overrides))
                response = self.client.post(
                    self.match_url, json={"question": question},
                )
                self.assertEqual(response.status_code, 200, response.text)
                answer_ids = [
                    row["answer_id"] for row in response.json()["candidates"]
                ]
                self.assertNotIn(excluded, answer_ids)
                if retained:
                    self.assertIn(retained, answer_ids)
                self.client.put(self.policy_url, json=self.policy())

        # Lowering UNKNOWN never makes an unmatched or sensitive answer reusable.
        self.client.put(self.policy_url, json=self.policy(UNKNOWN=0.0))
        denied = self.client.post(self.match_url, json={
            "question": "What is your favorite fictional dessert?",
        })
        self.assertEqual(denied.json()["candidates"], [])
        self.assertEqual(denied.json()["answer_confidence"]["tier"], "UNKNOWN")

    def test_generated_factual_endpoint_proposes_verbatim_approved_facts_only(self):
        response = self.client.post(
            self.generate_url, json={"question": "Which tools do you use?"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        proposal = body["generated_answer"]
        self.assertTrue(proposal["generated"])
        self.assertTrue(proposal["review_required"])
        self.assertFalse(proposal["approved"])
        self.assertEqual(
            proposal["text"],
            "I use Terraform for deployments. I use Ansible for configuration.",
        )
        self.assertEqual(proposal["fact_ids"],
                         ["deploy-terraform", "deploy-ansible"])
        self.assertEqual(proposal["source"],
                         "Generated from approved profile facts")
        self.assertEqual(body["answer_confidence"], {
            "tier": "GENERATED_FACTUAL",
            "score": 0.85,
            "reason": "VERBATIM_APPROVED_FACTS",
        })
        self.assertTrue(body["review_gate"]["review_required"])
        self.assertEqual(body["external_submission"], "OFF")

        explicit = self.client.post(self.generate_url, json={
            "question": "Which tools do you use?",
            "fact_ids": ["deploy-terraform"],
        })
        self.assertEqual(explicit.status_code, 200, explicit.text)
        self.assertEqual(explicit.json()["generated_answer"]["text"],
                         "I use Terraform for deployments")
        self.assertEqual(explicit.json()["generated_answer"]["fact_ids"],
                         ["deploy-terraform"])

        self.client.put(self.policy_url, json=self.policy(GENERATED_FACTUAL=0.90))
        blocked = self.client.post(
            self.generate_url, json={"question": "Which tools do you use?"},
        )
        self.assertEqual(blocked.status_code, 200, blocked.text)
        self.assertFalse(blocked.json()["generated_answer"]["generated"])
        self.assertIsNone(blocked.json()["generated_answer"]["text"])
        self.assertEqual(blocked.json()["answer_confidence"], {
            "tier": "UNKNOWN",
            "score": 0.30,
            "reason": "CONFIGURED_TIER_THRESHOLD_NOT_MET",
        })
        self.client.put(self.policy_url, json=self.policy())

        for question in ("What is your ethnicity?", "What is your expected salary?"):
            with self.subTest(question=question):
                sensitive = self.client.post(
                    self.generate_url, json={"question": question},
                )
                self.assertEqual(sensitive.status_code, 422, sensitive.text)
                self.assertEqual(
                    sensitive.json()["detail"]["code"],
                    "ANSWER_GENERATION_SENSITIVE_QUESTION",
                )
                self.assertNotIn("Terraform", sensitive.text)
        legal = self.client.post(self.generate_url, json={
            "question": "Are you legally authorized to work in the United States?",
        })
        self.assertEqual(legal.status_code, 200, legal.text)
        self.assertFalse(legal.json()["generated_answer"]["generated"])
        self.assertIsNone(legal.json()["generated_answer"]["text"])
        self.assertEqual(legal.json()["answer_confidence"], {
            "tier": "UNKNOWN",
            "score": 0.30,
            "reason": "SENSITIVE_QUESTION",
        })
        none_found = self.client.post(self.generate_url, json={
            "question": "What is your favorite fictional dessert?",
        })
        self.assertEqual(none_found.status_code, 200, none_found.text)
        self.assertEqual(none_found.json()["answer_confidence"], {
            "tier": "UNKNOWN",
            "score": 0.30,
            "reason": "NO_MATCHING_APPROVED_FACTS",
        })
        for payload in (
            {},
            {"question": ""},
            {"question": "x" * 2001},
            {"question": "Which tools?", "extra": True},
            {"question": "Which tools?", "fact_ids": []},
            {"question": "Which tools?", "fact_ids": [
                "deploy-terraform", "deploy-terraform"]},
        ):
            with self.subTest(payload=payload):
                invalid = self.client.post(self.generate_url, json=payload)
                self.assertEqual(invalid.status_code, 422, invalid.text)
        other = self.client.post(
            f"/profiles/other/applications/{self.application_id}"
            "/answers/generate-factual",
            json={"question": "Which tools do you use?"},
        )
        self.assertEqual(other.status_code, 404, other.text)

        matched = self.client.post(self.match_url, json={
            "question": "Which tools do you use?",
        })
        self.assertEqual(matched.status_code, 200, matched.text)
        suggestion = matched.json()["generated_factual"]
        self.assertTrue(suggestion["generated"])
        self.assertTrue(suggestion["review_required"])
        self.assertFalse(suggestion["approved"])
        self.assertEqual(suggestion["answer_confidence"]["tier"],
                         "GENERATED_FACTUAL")

    def test_export_manifest_reports_tiers_and_reevaluates_thresholds(self):
        self.save_answers([
            self.approved_answer(
                "years-experience", "How many years of experience?",
                "Five years",
            ),
        ])
        item = {
            "question": "HOW MANY YEARS OF EXPERIENCE?",
            "answer_id": "years-experience",
            "text": "Five years",
            "reviewed": True,
        }
        response = self.client.post(self.export_url, json={
            "profile_id": "fixture", "items": [item],
        })
        self.assertEqual(response.status_code, 201, response.text)
        document_id = response.json()["document_id"]
        documents = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/documents",
        ).json()["documents"]
        row = next(entry for entry in documents if entry["id"] == document_id)
        exported = row["generation_context"]["items"][0]
        self.assertEqual(exported["match_score"], 0.99)
        self.assertEqual(exported["confidence_tier"], "NORMALIZED_APPROVED")
        self.assertEqual(exported["confidence_tier_score"], 0.99)
        self.assertEqual(
            exported["confidence_reason"],
            "CASE_SPACING_OR_PUNCTUATION_VARIANT",
        )

        manual = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": "What is your favorite color?",
                "text": "Blue",
                "reviewed": True,
            }],
        })
        self.assertEqual(manual.status_code, 201, manual.text)
        manual_id = manual.json()["document_id"]
        manual_row = next(
            entry for entry in self.client.get(
                f"/profiles/fixture/applications/{self.application_id}/documents",
            ).json()["documents"] if entry["id"] == manual_id
        )
        manual_item = manual_row["generation_context"]["items"][0]
        self.assertEqual(manual_item["confidence_tier"], "UNKNOWN")
        self.assertEqual(manual_item["confidence_tier_score"], 0.30)
        self.assertEqual(manual_item["confidence_reason"],
                         "NO_SAVED_ANSWER_EVIDENCE")

        self.client.put(
            self.policy_url, json=self.policy(NORMALIZED_APPROVED=1.0),
        )
        denied = self.client.post(self.export_url, json={
            "profile_id": "fixture", "items": [item],
        })
        self.assertEqual(denied.status_code, 422, denied.text)
        exact = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": "How many years of experience?",
                "answer_id": "years-experience",
                "text": "Five years",
                "reviewed": True,
            }],
        })
        self.assertEqual(exact.status_code, 201, exact.text)
        exact_documents = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/documents",
        ).json()["documents"]
        exact_row = next(
            entry for entry in exact_documents
            if entry["id"] == exact.json()["document_id"]
        )
        exact_item = exact_row["generation_context"]["items"][0]
        self.assertEqual(exact_item["match_score"], 1.0)
        self.assertEqual(exact_item["confidence_tier"], "EXACT_APPROVED")
        self.assertEqual(exact_item["confidence_reason"], "IDENTICAL_QUESTION")

    def test_backup_restore_preserves_per_tier_thresholds(self):
        saved = self.client.put(self.policy_url, json=self.policy(
            NORMALIZED_APPROVED=1.0,
            STRONG_SEMANTIC=0.99,
            GENERATED_FACTUAL=0.90,
        ))
        self.assertEqual(saved.status_code, 200, saved.text)
        expected = saved.json()["policy"]
        backup = export_profile_backup(
            self.store, "fixture", output_dir=self.root,
        )
        rows = backup["settings"]["answer_confidence_policy"]
        self.assertEqual(rows[0]["tier_thresholds"],
                         expected["tier_thresholds"])

        restored = Store(
            f"sqlite:///{(self.root / 'restored.db').as_posix()}",
        )
        try:
            restored.migrate()
            restored.bind_workspace_mode("FIXTURE")
            plan = build_restore_plan(backup, "restored-fixture")
            apply_profile_restore(restored, plan, self.root, "answer-tiers-105")
            self.assertEqual(
                get_answer_confidence_policy(restored, "restored-fixture"),
                expected,
            )
        finally:
            restored.engine.dispose()


if __name__ == "__main__":
    unittest.main()
