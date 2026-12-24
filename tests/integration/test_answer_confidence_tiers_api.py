"""MJ-REQ-105 answer confidence tiers through the profile-scoped API."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence.profile_restore import apply_profile_restore
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.data_export import export_profile_json
from services.documents.generate import prepare
from services.documents.answers import get_answer_confidence_policy
from services.profile_restore import build_restore_plan
from tests.integration.test_spine import PROFILE


FACTS = [*PROFILE["facts"],
    {"id": "deploy-terraform", "text": "I use Terraform for deployments",
     "kind": "skill", "source": "Synthetic profile", "verified": True,
     "user_approved": True, "confidence": 95},
    {"id": "deploy-ansible", "text": "I use Ansible for configuration.",
     "kind": "skill", "source": "Synthetic profile", "verified": True,
     "user_approved": True, "confidence": 92},
    {"id": "deploy-unapproved", "text": "I use Kubernetes for deployments.",
     "kind": "skill", "source": "Synthetic profile", "verified": False,
     "user_approved": True, "confidence": 95},
]

DEFAULT_TIER_THRESHOLDS = {
    "EXACT_APPROVED": 1.0, "NORMALIZED_APPROVED": 0.99,
    "STRONG_SEMANTIC": 0.95, "FUZZY_APPROVED": 0.75,
    "GENERATED_FACTUAL": 0.85, "UNKNOWN": 0.3,
}


class AnswerConfidenceTiersApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(dict(PROFILE, facts=FACTS))
        self.store.save_profile(dict(PROFILE, id="other", name="Other fixture",
                                     email="other@example.test"))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        job = self.store.jobs()[0]
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        self.match_url = f"/profiles/fixture/applications/{self.application_id}/answers/match"
        self.generate_url = (
            f"/profiles/fixture/applications/{self.application_id}/answers/generate-factual")
        self.export_url = f"/profiles/fixture/applications/{self.application_id}/answers/export"
        self.policy_url = "/profiles/fixture/application-answer-confidence-thresholds"
        self.client = TestClient(
            create_app(self.store, "http://127.0.0.1:1", self.root))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def put_profile(self, profile):
        payload = dict(profile)
        current = next((row for row in self.store.profiles()
                        if row["id"] == payload["id"]), None)
        if current and "expected_version" not in payload:
            payload["expected_version"] = current["version"]
        return self.client.put("/profiles", json=payload)

    def test_generated_factual_proposal_and_export_manifest_tier(self):
        response = self.client.post(
            self.generate_url, json={"question": "Which tools do you use for deployments?"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        proposal = body["generated_answer"]
        self.assertTrue(proposal["generated"])
        self.assertTrue(proposal["review_required"])
        self.assertEqual(
            proposal["text"],
            "I use Terraform for deployments. I use Ansible for configuration.")
        self.assertEqual(proposal["fact_ids"], ["deploy-terraform", "deploy-ansible"])
        self.assertEqual(proposal["source"], "Generated from approved profile facts")
        self.assertEqual(body["answer_confidence"], {
            "tier": "GENERATED_FACTUAL", "score": 0.85,
            "reason": "VERBATIM_APPROVED_FACTS"})
        self.assertTrue(body["review_gate"]["review_required"])
        self.assertEqual(body["external_submission"], "OFF")

        explicit = self.client.post(self.generate_url, json={
            "question": "Which tool do you use for deployments?",
            "fact_ids": ["deploy-terraform"],
        })
        self.assertEqual(explicit.status_code, 200, explicit.text)
        self.assertEqual(explicit.json()["generated_answer"]["text"],
                         "I use Terraform for deployments")
        self.assertEqual(explicit.json()["generated_answer"]["fact_ids"],
                         ["deploy-terraform"])

        exported = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": "Which tools do you use for deployments?",
                "text": proposal["text"],
                "generated_fact_ids": proposal["fact_ids"],
                "reviewed": True,
            }],
        })
        self.assertEqual(exported.status_code, 201, exported.text)
        documents = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/documents").json()["documents"]
        row = next(item for item in documents
                   if item["id"] == exported.json()["document_id"])
        item = row["generation_context"]["items"][0]
        self.assertEqual(item["answer_mode"], "GENERATED_FACTUAL")
        self.assertEqual(item["source"], "Generated from approved profile facts")
        self.assertEqual(item["confidence_tier"], "GENERATED_FACTUAL")
        self.assertEqual(item["confidence_tier_score"], 0.85)
        self.assertEqual(item["confidence_reason"], "VERBATIM_APPROVED_FACTS")
        self.assertEqual(item["generated_fact_ids"], proposal["fact_ids"])

        denied_text = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": "Which tools do you use for deployments?",
                "text": proposal["text"] + " Also Kubernetes.",
                "generated_fact_ids": proposal["fact_ids"],
                "reviewed": True,
            }],
        })
        self.assertEqual(denied_text.status_code, 422, denied_text.text)
        denied_fact = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": "Which tools do you use for deployments?",
                "text": "I use Kubernetes for deployments.",
                "generated_fact_ids": ["deploy-unapproved"],
                "reviewed": True,
            }],
        })
        self.assertEqual(denied_fact.status_code, 422, denied_fact.text)
        denied_both = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": "Which tools do you use for deployments?",
                "text": "I use Terraform for deployments",
                "answer_id": "some-answer",
                "generated_fact_ids": ["deploy-terraform"],
                "reviewed": True,
            }],
        })
        self.assertEqual(denied_both.status_code, 422, denied_both.text)

    def test_generated_factual_endpoint_fails_closed_and_is_read_only(self):
        for question in ("What is your ethnicity?", "What is your expected salary?"):
            with self.subTest(question=question):
                response = self.client.post(self.generate_url, json={"question": question})
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json()["detail"]["code"],
                                 "ANSWER_GENERATION_SENSITIVE_QUESTION")
                self.assertNotIn("Terraform", response.text)
        legal = self.client.post(self.generate_url, json={
            "question": "Are you legally authorized to work in the United States?"})
        self.assertEqual(legal.status_code, 200, legal.text)
        self.assertFalse(legal.json()["generated_answer"]["generated"])
        self.assertIsNone(legal.json()["generated_answer"]["text"])
        self.assertEqual(legal.json()["answer_confidence"], {
            "tier": "UNKNOWN", "score": 0.30, "reason": "SENSITIVE_QUESTION"})

        none_found = self.client.post(self.generate_url, json={
            "question": "What is your favorite fictional dessert?"})
        self.assertEqual(none_found.status_code, 200, none_found.text)
        self.assertEqual(none_found.json()["answer_confidence"], {
            "tier": "UNKNOWN", "score": 0.30,
            "reason": "QUESTION_TYPE_NOT_ALLOWLISTED"})
        allowlisted_none = self.client.post(self.generate_url, json={
            "question": "Which programming languages have you used?"})
        self.assertEqual(allowlisted_none.status_code, 200, allowlisted_none.text)
        self.assertEqual(allowlisted_none.json()["answer_confidence"], {
            "tier": "UNKNOWN", "score": 0.30,
            "reason": "NO_MATCHING_APPROVED_FACTS"})

        for payload in (
            {}, {"question": ""}, {"question": "x" * 2001},
            {"question": "Which tools?", "extra": True},
            {"question": "Which tools?", "fact_ids": []},
            {"question": "Which tools?", "fact_ids": ["deploy-terraform", "deploy-terraform"]},
        ):
            with self.subTest(payload=payload):
                response = self.client.post(self.generate_url, json=payload)
                self.assertEqual(response.status_code, 422, response.text)
        other = self.client.post(
            f"/profiles/other/applications/{self.application_id}/answers/generate-factual",
            json={"question": "Which tools do you use for deployments?"})
        self.assertEqual(other.status_code, 404, other.text)

    def test_per_tier_thresholds_are_persisted_and_enforced(self):
        defaults = self.client.get(self.policy_url)
        self.assertEqual(defaults.status_code, 200, defaults.text)
        self.assertEqual(defaults.json()["policy"], {
            "minimum_saved_answer_confidence": 80,
            "minimum_question_match_confidence": 0.75,
            "tier_thresholds": DEFAULT_TIER_THRESHOLDS,
        })
        self.assertEqual(self.put_profile(dict(
            PROFILE, facts=FACTS, answers=[{
                "id": "tools", "question": "Which tools do you use?",
                "text": "Saved synthetic tools answer", "source": "Synthetic review",
                "verified": True, "user_approved": True, "confidence": 95,
            }, {
                "id": "itsm", "question": "Which ITSM tools have you used?",
                "text": "Saved synthetic ITSM answer", "source": "Synthetic review",
                "verified": True, "user_approved": True, "confidence": 95,
            }])).status_code, 200)

        # Legacy two-field PUT keeps per-tier defaults.
        saved = self.client.put(self.policy_url, json={
            "minimum_saved_answer_confidence": 80,
            "minimum_question_match_confidence": 0.75,
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["policy"]["tier_thresholds"],
                         DEFAULT_TIER_THRESHOLDS)

        tightened = {
            **DEFAULT_TIER_THRESHOLDS,
            "NORMALIZED_APPROVED": 1.0,
            "STRONG_SEMANTIC": 0.99,
            "GENERATED_FACTUAL": 0.90,
        }
        saved = self.client.put(self.policy_url, json={
            "minimum_saved_answer_confidence": 80,
            "minimum_question_match_confidence": 0.75,
            "tier_thresholds": tightened,
        })
        self.assertEqual(saved.status_code, 200, saved.text)

        normalized = self.client.post(self.match_url, json={
            "question": "which tools do you use?"})
        self.assertEqual(normalized.status_code, 200, normalized.text)
        self.assertEqual(normalized.json()["candidates"], [])
        self.assertEqual(normalized.json()["review_gate"]["reason"], "UNKNOWN_ANSWER")
        self.assertEqual(normalized.json()["answer_confidence"]["tier"], "UNKNOWN")
        self.assertEqual(normalized.json()["answer_confidence"]["score"], 0.30)

        exact = self.client.post(self.match_url, json={
            "question": "Which tools do you use?"})
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(exact.json()["candidates"][0]["confidence_tier"],
                         "EXACT_APPROVED")
        self.assertEqual(exact.json()["answer_confidence"], {
            "tier": "EXACT_APPROVED", "score": 1.0,
            "reason": "IDENTICAL_QUESTION"})

        blocked_generation = self.client.post(self.generate_url, json={
            "question": "Which tools do you use for deployments?"})
        self.assertEqual(blocked_generation.status_code, 200, blocked_generation.text)
        self.assertFalse(blocked_generation.json()["generated_answer"]["generated"])
        self.assertIsNone(blocked_generation.json()["generated_answer"]["text"])
        self.assertEqual(blocked_generation.json()["answer_confidence"], {
            "tier": "UNKNOWN", "score": 0.30,
            "reason": "CONFIGURED_TIER_THRESHOLD_NOT_MET"})

        denied_export = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": "Which IT service management tools have you used?",
                "answer_id": "itsm", "text": "Saved synthetic ITSM answer",
                "reviewed": True,
            }],
        })
        self.assertEqual(denied_export.status_code, 422, denied_export.text)

        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.client.close()
        self.client = TestClient(
            create_app(self.store, "http://127.0.0.1:1", self.root))
        readback = self.client.get(self.policy_url)
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["policy"]["tier_thresholds"], tightened)

        for invalid in (
            {**DEFAULT_TIER_THRESHOLDS, "GENERATED_FACTUAL": 1.1},
            {**DEFAULT_TIER_THRESHOLDS, "EXTRA": 0.5},
            {**DEFAULT_TIER_THRESHOLDS, "UNKNOWN": "0.3"},
        ):
            with self.subTest(invalid=invalid):
                rejected = self.client.put(self.policy_url, json={
                    "minimum_saved_answer_confidence": 80,
                    "minimum_question_match_confidence": 0.75,
                    "tier_thresholds": invalid,
                })
                self.assertEqual(rejected.status_code, 422, rejected.text)

        restored = self.client.put(self.policy_url, json={
            "minimum_saved_answer_confidence": 80,
            "minimum_question_match_confidence": 0.75,
        })
        self.assertEqual(restored.status_code, 200, restored.text)
        normalized = self.client.post(self.match_url, json={
            "question": "which tools do you use?"})
        self.assertEqual(normalized.status_code, 200, normalized.text)
        self.assertEqual(normalized.json()["candidates"][0]["confidence_tier"],
                         "NORMALIZED_APPROVED")
        self.assertEqual(normalized.json()["candidates"][0]["score"], 0.99)
        self.assertEqual(
            normalized.json()["candidates"][0]["confidence_reason"],
            "CASE_SPACING_OR_PUNCTUATION_VARIANT")
        self.assertEqual(normalized.json()["answer_confidence"], {
            "tier": "NORMALIZED_APPROVED", "score": 0.99,
            "reason": "CASE_SPACING_OR_PUNCTUATION_VARIANT"})

        generated = self.client.post(self.generate_url, json={
            "question": "Which tools do you use for deployments?"})
        self.assertEqual(generated.status_code, 200, generated.text)
        self.assertTrue(generated.json()["generated_answer"]["generated"])
        self.assertEqual(generated.json()["answer_confidence"]["tier"],
                         "GENERATED_FACTUAL")

    def test_custom_tier_thresholds_round_trip_profile_backup(self):
        tightened = {
            **DEFAULT_TIER_THRESHOLDS,
            "NORMALIZED_APPROVED": 1.0,
            "GENERATED_FACTUAL": 0.90,
        }
        saved = self.client.put(self.policy_url, json={
            "minimum_saved_answer_confidence": 85,
            "minimum_question_match_confidence": 0.80,
            "tier_thresholds": tightened,
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        exported = export_profile_json(self.store, "fixture", output_dir=self.root)
        target = Store(f"sqlite:///{(self.root / 'restored.db').as_posix()}")
        try:
            target.migrate()
            target.bind_workspace_mode("PERSONAL")
            plan = build_restore_plan(exported, "restored")
            apply_profile_restore(target, plan, self.root, "roundtrip-105")
            readback = get_answer_confidence_policy(target, "restored")
        finally:
            target.engine.dispose()
        self.assertEqual(readback, {
            "minimum_saved_answer_confidence": 85,
            "minimum_question_match_confidence": 0.80,
            "tier_thresholds": tightened,
        })

    def test_desired_salary_and_professional_license_require_review_everywhere(self):
        questions = (
            ("What salary are you looking for?", "saved-salary-looking"),
            ("What are your pay expectations?", "saved-pay-expectations"),
            ("What is your required salary?", "saved-required-salary"),
            ("Are you 18 or older?", "saved-age-18"),
            ("Are you a licensed attorney?", "saved-licensed-attorney"),
            ("Do you hold a CPA license?", "saved-cpa-license"),
            ("What is your desired salary?", "saved-desired-salary"),
            ("Do you hold a professional license?", "saved-professional-license"),
            ("What is your salary?", "saved-salary"),
            ("What are your salary needs?", "saved-salary-needs"),
            ("What is your salary history?", "saved-salary-history"),
            ("What is your pay?", "saved-pay"),
            ("Are you 18+?", "saved-age-18-plus"),
            ("Are you 21+?", "saved-age-21-plus"),
            ("Do you have experience as a licensed attorney?", "saved-licensed-experience"),
            ("What is your experience with being treated for cancer?", "saved-cancer-experience"),
            ("Do you have experience with your mental health?", "saved-mental-health-experience"),
            ("What is your experience with your salary?", "saved-salary-experience"),
            ("Do you have experience with being 21+?", "saved-age-experience"),
            ("Do you have depression?", "saved-depression"),
            ("Do you have experience with diabetes?", "saved-diabetes-experience"),
            ("Are you pregnant?", "saved-pregnant"),
            ("Are you a licensed electrician?", "saved-electrician"),
            ("What is your experience with PE license?", "saved-pe-license-experience"),
            ("Were you admitted to the bar?", "saved-bar-admission"),
            ("What is your total compensation?", "saved-total-compensation"),
            ("What are you looking to make?", "saved-looking-to-make"),
            ("Do you have a green card?", "saved-green-card"),
        )
        saved = self.put_profile(dict(
            PROFILE, facts=FACTS, answers=[{
                "id": answer_id, "question": question,
                "text": "Saved synthetic answer", "source": "Synthetic review",
                "verified": True, "user_approved": True, "confidence": 95,
            } for question, answer_id in questions]))
        self.assertEqual(saved.status_code, 200, saved.text)
        for question, answer_id in questions:
            with self.subTest(question=question):
                matched = self.client.post(self.match_url, json={"question": question})
                self.assertEqual(matched.status_code, 422, matched.text)
                self.assertEqual(matched.json()["detail"]["code"],
                                 "ANSWER_MATCH_SENSITIVE_QUESTION")
                self.assertNotIn("Saved synthetic answer", matched.text)

                generated = self.client.post(
                    self.generate_url, json={"question": question})
                self.assertEqual(generated.status_code, 422, generated.text)
                self.assertEqual(generated.json()["detail"]["code"],
                                 "ANSWER_GENERATION_SENSITIVE_QUESTION")
                explicit = self.client.post(self.generate_url, json={
                    "question": question, "fact_ids": ["deploy-terraform"]})
                self.assertEqual(explicit.status_code, 422, explicit.text)
                self.assertNotIn("Terraform", explicit.text)

                denied_generated_export = self.client.post(self.export_url, json={
                    "profile_id": "fixture",
                    "items": [{
                        "question": question,
                        "text": "I use Terraform for deployments",
                        "generated_fact_ids": ["deploy-terraform"],
                        "reviewed": True,
                    }],
                })
                self.assertEqual(denied_generated_export.status_code, 422,
                                 denied_generated_export.text)
                denied_saved_export = self.client.post(self.export_url, json={
                    "profile_id": "fixture",
                    "items": [{
                        "question": question, "answer_id": answer_id,
                        "text": "Saved synthetic answer", "reviewed": True,
                    }],
                })
                self.assertEqual(denied_saved_export.status_code, 422,
                                 denied_saved_export.text)

    def test_ordinary_license_and_compensation_analysis_questions_remain_usable(self):
        questions = (
            "Do you have experience with software license management?",
            "How have you used salary trend analysis?",
            "Describe your experience with pay equity audits.",
            "Have you worked with trade show licensing?",
            "Do you have a license for the software?",
        )
        answers = [{
            "id": f"saved-ordinary-{index}", "question": question,
            "text": f"Saved synthetic ordinary answer {index}",
            "source": "Synthetic review", "verified": True,
            "user_approved": True, "confidence": 95,
        } for index, question in enumerate(questions)]
        saved = self.put_profile(dict(PROFILE, facts=FACTS, answers=answers))
        self.assertEqual(saved.status_code, 200, saved.text)
        for index, question in enumerate(questions):
            with self.subTest(question=question):
                matched = self.client.post(self.match_url, json={"question": question})
                self.assertEqual(matched.status_code, 200, matched.text)
                self.assertEqual(
                    matched.json()["candidates"][0]["confidence_tier"],
                    "EXACT_APPROVED")
                self.assertFalse(matched.json()["review_gate"]["review_required"])
                exported = self.client.post(self.export_url, json={
                    "profile_id": "fixture",
                    "items": [{
                        "question": question,
                        "answer_id": f"saved-ordinary-{index}",
                        "text": f"Saved synthetic ordinary answer {index}",
                        "reviewed": True,
                    }],
                })
                self.assertEqual(exported.status_code, 201, exported.text)

        license_generated = self.client.post(self.generate_url, json={
            "question": "Do you have a license for the software?"})
        self.assertEqual(license_generated.status_code, 200, license_generated.text)
        self.assertFalse(
            license_generated.json()["generated_answer"]["generated"])
        self.assertEqual(license_generated.json()["answer_confidence"], {
            "tier": "UNKNOWN", "score": 0.30,
            "reason": "NO_MATCHING_APPROVED_FACTS"})

        added_fact = {
            "id": "license-management", "kind": "skill",
            "text": "I use synthetic software license management tools",
            "source": "Synthetic profile", "verified": True,
            "user_approved": True, "confidence": 95,
        }
        self.assertEqual(self.put_profile(dict(
            PROFILE, facts=[*FACTS, added_fact], answers=answers)).status_code, 200)
        allowed = self.client.post(self.generate_url, json={
            "question": "Do you have experience with software license management?"})
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertTrue(allowed.json()["generated_answer"]["generated"])
        self.assertEqual(allowed.json()["answer_confidence"], {
            "tier": "GENERATED_FACTUAL", "score": 0.85,
            "reason": "VERBATIM_APPROVED_FACTS"})

    def test_sensitive_fact_text_blocks_generated_factual_answer(self):
        sensitive_fact = {
            "id": "sensitive-fact", "kind": "skill",
            "text": "I was treated for cancer", "source": "Synthetic profile",
            "verified": True, "user_approved": True, "confidence": 95,
        }
        profile = dict(PROFILE, facts=[*FACTS, sensitive_fact], answers=[])
        self.assertEqual(self.put_profile(profile).status_code, 200)
        generated = self.client.post(self.generate_url, json={
            "question": "Which tools do you use for deployments?",
            "fact_ids": ["sensitive-fact"],
        })
        self.assertEqual(generated.status_code, 200, generated.text)
        self.assertFalse(generated.json()["generated_answer"]["generated"])
        self.assertIsNone(generated.json()["generated_answer"]["text"])
        self.assertEqual(generated.json()["answer_confidence"], {
            "tier": "UNKNOWN", "score": 0.30,
            "reason": "SENSITIVE_EVIDENCE"})
        denied = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": "Which tools do you use for deployments?",
                "text": "I was treated for cancer",
                "generated_fact_ids": ["sensitive-fact"],
                "reviewed": True,
            }],
        })
        self.assertEqual(denied.status_code, 422, denied.text)

    def test_default_deny_wrapped_personal_statements_and_must_review_examples(self):
        wrapped_fact = {
            "id": "wrapped-attorney",
            "kind": "skill",
            "text": "I use Terraform for deployments. I am an attorney.",
            "source": "Synthetic profile", "verified": True,
            "user_approved": True, "confidence": 95,
        }
        profile = dict(
            PROFILE,
            facts=[*FACTS, wrapped_fact],
            answers=[{
                "id": "wrapped-saved-attorney",
                "question": "What tools do you use for deployments?",
                "text": "I use Terraform for deployments. I am an attorney.",
                "source": "Synthetic profile", "verified": True,
                "user_approved": True, "confidence": 95,
            }],
        )
        self.assertEqual(self.put_profile(profile).status_code, 200)

        for question in (
            "What is your minimum acceptable salary?",
            "What is your day rate?",
            "When were you born?",
            "Are you a member of the state bar?",
            "Do you have epilepsy?",
        ):
            with self.subTest(sensitive_saved_question=question):
                response = self.client.post(self.match_url, json={"question": question})
                self.assertEqual(response.status_code, 422, response.text)

        for question in (
            "How do you configure current rate limiters?",
            "Have you built depression screening software?",
            "What tools do you use for asthma?",
        ):
            with self.subTest(must_review_question=question):
                response = self.client.post(self.match_url, json={"question": question})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["candidates"], [])
                self.assertTrue(response.json()["review_gate"]["review_required"])

        safe_question = "What tools do you use for deployments?"
        matched = self.client.post(self.match_url, json={"question": safe_question})
        self.assertEqual(matched.status_code, 200, matched.text)
        self.assertEqual(matched.json()["candidates"], [])
        self.assertTrue(matched.json()["review_gate"]["review_required"])

        generated = self.client.post(self.generate_url, json={
            "question": safe_question, "fact_ids": ["wrapped-attorney"],
        })
        self.assertEqual(generated.status_code, 200, generated.text)
        self.assertFalse(generated.json()["generated_answer"]["generated"])
        self.assertEqual(generated.json()["answer_confidence"]["reason"],
                         "SENSITIVE_EVIDENCE")

        asthma = self.client.post(self.generate_url, json={
            "question": "What tools do you use for asthma?",
            "fact_ids": ["deploy-terraform"],
        })
        self.assertEqual(asthma.status_code, 200, asthma.text)
        self.assertFalse(asthma.json()["generated_answer"]["generated"])
        self.assertEqual(asthma.json()["answer_confidence"]["reason"],
                         "QUESTION_TYPE_NOT_ALLOWLISTED")

        exported = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": safe_question,
                "answer_id": "wrapped-saved-attorney",
                "text": "I use Terraform for deployments. I am an attorney.",
                "reviewed": True,
            }],
        })
        self.assertEqual(exported.status_code, 422, exported.text)


if __name__ == "__main__":
    unittest.main()
