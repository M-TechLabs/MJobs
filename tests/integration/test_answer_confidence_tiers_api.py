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

    def approve(self, question, text, fact_ids=None):
        body = {"question": question, "text": text}
        if fact_ids:
            body["fact_ids"] = fact_ids
        response = self.client.post("/profiles/fixture/answer-approvals", json=body)
        self.assertEqual(response.status_code, 200, response.text)

    def test_generated_factual_proposal_and_export_manifest_tier(self):
        response = self.client.post(
            self.generate_url, json={"question": "Which tools do you use?"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        proposal = body["generated_answer"]
        self.assertTrue(proposal["generated"])
        self.assertTrue(proposal["review_required"])
        self.assertFalse(proposal["approved"])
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
            "question": "Which tools do you use?",
            "fact_ids": ["deploy-terraform"],
        })
        self.assertEqual(explicit.status_code, 200, explicit.text)
        self.assertEqual(explicit.json()["generated_answer"]["text"],
                         "I use Terraform for deployments")
        self.assertEqual(explicit.json()["generated_answer"]["fact_ids"],
                         ["deploy-terraform"])

        request = {
            "profile_id": "fixture",
            "items": [{
                "question": "Which tools do you use?",
                "text": proposal["text"],
                "generated_fact_ids": proposal["fact_ids"],
                "reviewed": True,
            }],
        }
        # "reviewed" on the export request is not an approval of the text.
        unapproved = self.client.post(self.export_url, json=request)
        self.assertEqual(unapproved.status_code, 422, unapproved.text)
        self.approve("Which tools do you use?", proposal["text"],
                     proposal["fact_ids"])
        approved = self.client.post(self.generate_url, json={
            "question": "Which tools do you use?"})
        self.assertTrue(approved.json()["generated_answer"]["review_required"])
        self.assertFalse(approved.json()["generated_answer"]["approved"])
        self.assertTrue(approved.json()["review_gate"]["review_required"])
        # Even an approved generated answer is never automatically reusable.
        reused = self.client.post(self.export_url, json=request)
        self.assertEqual(reused.status_code, 422, reused.text)
        manual = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": "Which tools do you use?",
                "text": proposal["text"],
                "reviewed": True,
            }],
        })
        self.assertEqual(manual.status_code, 201, manual.text)
        documents = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/documents").json()["documents"]
        row = next(item for item in documents
                   if item["id"] == manual.json()["document_id"])
        item = row["generation_context"]["items"][0]
        self.assertEqual(item["answer_mode"], "USER_ENTERED")
        self.assertEqual(item["source"], "Entered and reviewed for this application")
        self.assertEqual(item["confidence_tier"], "UNKNOWN")
        self.assertEqual(item["confidence_reason"], "NO_SAVED_ANSWER_EVIDENCE")
        self.assertIsNone(item["answer_id"])
        self.assertNotIn("generated_fact_ids", item)

        denied_text = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": "Which tools do you use?",
                "text": proposal["text"] + " Also Kubernetes.",
                "generated_fact_ids": proposal["fact_ids"],
                "reviewed": True,
            }],
        })
        self.assertEqual(denied_text.status_code, 422, denied_text.text)
        denied_fact = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": "Which tools do you use?",
                "text": "I use Kubernetes for deployments.",
                "generated_fact_ids": ["deploy-unapproved"],
                "reviewed": True,
            }],
        })
        self.assertEqual(denied_fact.status_code, 422, denied_fact.text)
        denied_both = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": "Which tools do you use?",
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
            "reason": "NO_MATCHING_APPROVED_FACTS"})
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
            json={"question": "Which tools do you use?"})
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
        self.approve("Which tools do you use?", "Saved synthetic tools answer")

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
            "question": "Which tools do you use?"})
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
            "question": "Which tools do you use?"})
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

    def assert_needs_approval(self, question, answer_id, text):
        """Nothing is auto-usable before approval, whatever the wording says."""
        matched = self.client.post(self.match_url, json={"question": question})
        if matched.status_code == 422:
            self.assertEqual(matched.json()["detail"]["code"],
                             "ANSWER_MATCH_SENSITIVE_QUESTION")
            self.assertNotIn(text, matched.text)
        else:
            self.assertEqual(matched.status_code, 200, matched.text)
            self.assertTrue(matched.json()["review_gate"]["review_required"])
            self.assertFalse(any(row["approved"] for row in matched.json()["candidates"]))
        request = {"profile_id": "fixture", "items": [{
            "question": question, "answer_id": answer_id, "text": text,
            "reviewed": True}]}
        exported = self.client.post(self.export_url, json=request)
        self.assertEqual(exported.status_code, 422, exported.text)
        return matched, request

    def test_saved_answers_are_never_used_before_exact_approval(self):
        rows = (
            ("What is your salary?", "I earn a synthetic amount."),
            ("Are you 18+?", "Yes, synthetic."),
            ("Which tools do you use?", "I have PTSD."),
            ("What tools do you use for asthma?", "Synthetic tools answer."),
            ("Which tools do you use?", "I have PTSD and use tools"),
            ("Do you have experience with software license management?",
             "Synthetic license management answer."),
        )
        answers = [{
            "id": f"saved-{index}", "question": question, "text": text,
            "source": "Synthetic review", "verified": True,
            "user_approved": True, "confidence": 95,
        } for index, (question, text) in enumerate(rows)]
        self.assertEqual(self.put_profile(dict(
            PROFILE, facts=FACTS, answers=answers)).status_code, 200)
        for index, (question, text) in enumerate(rows):
            with self.subTest(question=question):
                matched, request = self.assert_needs_approval(
                    question, f"saved-{index}", text)
                if matched.status_code == 422:
                    continue  # still hard-blocked as sensitive
                self.approve(question, text)
                after = self.client.post(self.match_url, json={"question": question})
                self.assertTrue(after.json()["review_gate"]["review_required"])
                self.assertFalse(any(row["approved"] for row in after.json()["candidates"]))
                exported = self.client.post(self.export_url, json=request)
                self.assertEqual(exported.status_code, 422, exported.text)

        # An allowlisted low-risk question becomes reusable only after approval
        # and only while its stored free-text answer stays safe.
        safe = {"id": "safe", "question": "How did you hear about this job?",
                "text": "LinkedIn", "source": "Synthetic review", "verified": True,
                "user_approved": True, "confidence": 95}
        self.assertEqual(self.put_profile(dict(
            PROFILE, facts=FACTS, answers=[safe])).status_code, 200)
        matched, request = self.assert_needs_approval(
            safe["question"], "safe", safe["text"])
        self.assertEqual(matched.status_code, 200, matched.text)
        self.assertEqual(matched.json()["review_gate"]["reason"], "REVIEW_REQUIRED")
        self.approve(safe["question"], safe["text"])
        after = self.client.post(self.match_url, json={"question": safe["question"]})
        self.assertTrue(after.json()["review_gate"]["review_required"])
        self.assertEqual(after.json()["review_gate"]["reason"], "REVIEW_REQUIRED")
        self.assertTrue(after.json()["candidates"][0]["approved"])
        exported = self.client.post(self.export_url, json=request)
        self.assertEqual(exported.status_code, 422, exported.text)

        self.assertEqual(self.put_profile(dict(
            PROFILE, facts=FACTS,
            answers=[{**safe, "text": "I have PTSD and use tools"}])).status_code, 200)
        self.approve(safe["question"], "I have PTSD and use tools")
        after = self.client.post(self.match_url, json={"question": safe["question"]})
        self.assertTrue(after.json()["review_gate"]["review_required"])
        self.assertEqual(after.json()["candidates"], [])
        rejected = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{"question": safe["question"],
                       "answer_id": "safe", "text": "I have PTSD and use tools",
                       "reviewed": True}],
        })
        self.assertEqual(rejected.status_code, 422, rejected.text)

    def test_sensitive_fact_text_blocks_generated_factual_answer(self):
        sensitive_fact = {
            "id": "sensitive-fact", "kind": "skill",
            "text": "I am a US citizen", "source": "Synthetic profile",
            "verified": True, "user_approved": True, "confidence": 95,
        }
        profile = dict(PROFILE, facts=[*FACTS, sensitive_fact], answers=[])
        self.assertEqual(self.put_profile(profile).status_code, 200)
        generated = self.client.post(self.generate_url, json={
            "question": "Which tools do you use?",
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
                "question": "Which tools do you use?",
                "text": "I am a US citizen",
                "generated_fact_ids": ["sensitive-fact"],
                "reviewed": True,
            }],
        })
        self.assertEqual(denied.status_code, 422, denied.text)

if __name__ == "__main__":
    unittest.main()
