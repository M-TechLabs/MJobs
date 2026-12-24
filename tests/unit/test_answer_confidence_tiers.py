"""MJ-REQ-105 confidence tiers, thresholds, and generated-factual producer."""
import json
from pathlib import Path
import unittest

from services.documents.answer_confidence import (
    DEFAULT_TIER_THRESHOLDS,
    apply_tier_threshold,
    confidence_allowed,
    generated_factual_confidence,
    is_generated_factual_question_allowed,
    saved_match_confidence,
    unknown_confidence,
    validate_tier_thresholds,
)
from services.documents.answers import (
    DEFAULT_ANSWER_CONFIDENCE_POLICY,
    match_answer_question,
    validate_answer_confidence_policy,
)
from services.documents.generated_answers import propose_generated_factual_answer
from services.answers.review import is_review_sensitive_question


CORPUS = json.loads(
    (Path(__file__).resolve().parents[2] / "apps" / "web" / "src" /
      "answer-question-classifier-corpus.v1.json").read_text(encoding="utf-8"))


QUESTION = "Which tools do you use for deployments?"


def fact(identifier, text, **overrides):
    return {"id": identifier, "text": text, "source": "Synthetic fixture",
            "verified": True, "user_approved": True, "confidence": 95, **overrides}


FACTS = [fact("terraform", "I use Terraform for deployments"),
         fact("ansible", "I use Ansible for configuration.")]
RESPONSE = "I use Terraform for deployments. I use Ansible for configuration."


class SavedMatchTierTests(unittest.TestCase):
    def tier(self, question, saved_question, **options):
        return saved_match_confidence(
            match_answer_question(question, saved_question, **options))

    def test_identical_question_is_the_exact_tier(self):
        self.assertEqual(self.tier(QUESTION, f"  {QUESTION} "), {
            "tier": "EXACT_APPROVED", "score": 1.0,
            "reason": "IDENTICAL_QUESTION"})

    def test_presentation_only_variant_is_the_normalized_tier(self):
        for saved in ("which tools do you use for deployments",
                      "Which  tools do you use for deployments!",
                      "Which tools do you use, for deployments?"):
            with self.subTest(saved=saved):
                self.assertEqual(self.tier(QUESTION, saved), {
                    "tier": "NORMALIZED_APPROVED", "score": 0.99,
                    "reason": "CASE_SPACING_OR_PUNCTUATION_VARIANT"})

    def test_meaningful_symbols_and_non_ascii_letters_are_not_variants(self):
        for question, saved in (
            ("Do you know C++?", "Do you know C#?"),
            ("Do you know C++?", "Do you know C?"),
            ("Do you speak 中文?", "Do you speak 日本語?"),
        ):
            with self.subTest(question=question, saved=saved):
                self.assertIsNone(match_answer_question(question, saved))
                self.assertEqual(self.tier(question, saved)["tier"], "UNKNOWN")
                self.assertEqual(self.tier(question, saved)["score"], 0.30)
                self.assertEqual(
                    self.tier(question, saved)["reason"], "NO_MATCH_EVIDENCE")
        self.assertEqual(
            self.tier("Do you know C++?", "do you know c++")["score"], 0.99)

    def test_configured_threshold_separates_exact_from_normalized(self):
        variant = QUESTION.lower()
        self.assertIsNotNone(match_answer_question(
            QUESTION, variant, minimum_confidence=0.99))
        self.assertIsNone(match_answer_question(
            QUESTION, variant, minimum_confidence=1.0))
        self.assertIsNotNone(match_answer_question(
            QUESTION, QUESTION, minimum_confidence=1.0))

    def test_semantic_and_fuzzy_matches_keep_their_scores(self):
        self.assertEqual(
            self.tier("What coding languages have you worked with?",
                      "Which programming languages have you used?"), {
                "tier": "STRONG_SEMANTIC", "score": 0.95,
                "reason": "CURATED_PARAPHRASE"})
        self.assertEqual(
            self.tier("How many years of professional experience have you had?",
                      "How many years of professional experience have you had, please?"), {
                "tier": "FUZZY_APPROVED", "score": 0.9,
                "reason": "HIGH_WORDING_OVERLAP"})

    def test_absent_or_inconsistent_match_evidence_is_unknown(self):
        unknown = unknown_confidence("NO_MATCH_EVIDENCE")
        self.assertEqual(unknown["score"], 0.30)
        for match in (None, {}, {"method": "EXACT_NORMALIZATION", "score": 0.95},
                      {"method": "CURATED_SEMANTIC", "score": 1.0},
                      {"method": "FUZZY", "score": 0.99},
                      {"method": "GENERATED", "score": 0.85}):
            with self.subTest(match=match):
                self.assertEqual(saved_match_confidence(match), unknown)


class ConfigurableThresholdTests(unittest.TestCase):
    def test_defaults_and_legacy_policy_gain_all_tier_thresholds(self):
        policy = validate_answer_confidence_policy({
            "minimum_saved_answer_confidence": 80,
            "minimum_question_match_confidence": 0.75,
        })
        self.assertEqual(policy["tier_thresholds"], DEFAULT_TIER_THRESHOLDS)
        self.assertEqual(policy, DEFAULT_ANSWER_CONFIDENCE_POLICY)

    def test_tier_thresholds_reject_unknown_keys_and_out_of_range_values(self):
        for invalid in (
            {"EXACT_APPROVED": 1.1, **{k: v for k, v in DEFAULT_TIER_THRESHOLDS.items()
                                       if k != "EXACT_APPROVED"}},
            {**DEFAULT_TIER_THRESHOLDS, "EXTRA": 0.5},
            {k: v for k, v in DEFAULT_TIER_THRESHOLDS.items() if k != "UNKNOWN"},
            {**DEFAULT_TIER_THRESHOLDS, "UNKNOWN": True},
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(
                        ValueError, "ANSWER_CONFIDENCE_POLICY_INVALID"):
                    validate_tier_thresholds(invalid)

    def test_tier_threshold_can_exclude_a_match_but_never_allows_unknown(self):
        policy = validate_answer_confidence_policy({
            "minimum_saved_answer_confidence": 80,
            "minimum_question_match_confidence": 0.75,
            "tier_thresholds": {
                **DEFAULT_TIER_THRESHOLDS, "NORMALIZED_APPROVED": 1.0},
        })
        normalized = {"tier": "NORMALIZED_APPROVED", "score": 0.99,
                      "reason": "CASE_SPACING_OR_PUNCTUATION_VARIANT"}
        self.assertFalse(confidence_allowed(normalized, policy))
        self.assertEqual(
            apply_tier_threshold(normalized, policy, "CONFIGURED_TIER_THRESHOLD_NOT_MET"),
            {"tier": "UNKNOWN", "score": 0.30,
             "reason": "CONFIGURED_TIER_THRESHOLD_NOT_MET"})
        self.assertTrue(confidence_allowed(
            {"tier": "EXACT_APPROVED", "score": 1.0, "reason": "IDENTICAL_QUESTION"}, policy))
        self.assertFalse(confidence_allowed(
            {"tier": "UNKNOWN", "score": 0.30, "reason": "NO_MATCH_EVIDENCE"},
            {**policy, "tier_thresholds": {**policy["tier_thresholds"], "UNKNOWN": 0}}))


class GeneratedFactualTierTests(unittest.TestCase):
    def assertUnknown(self, reason, result):
        self.assertEqual(result, {"tier": "UNKNOWN", "score": 0.30, "reason": reason})

    def test_response_made_of_approved_facts_is_the_generated_tier(self):
        self.assertEqual(
            generated_factual_confidence(
                QUESTION, RESPONSE, ["terraform", "ansible"], FACTS), {
                "tier": "GENERATED_FACTUAL", "score": 0.85,
                "reason": "VERBATIM_APPROVED_FACTS"})
        self.assertEqual(generated_factual_confidence(
            QUESTION, "I use Terraform for deployments\nI use Ansible for configuration.",
            ["terraform", "ansible"], FACTS)["score"], 0.85)

    def test_missing_or_unresolved_evidence_is_unknown(self):
        for fact_ids, facts, reason in (
            ([], FACTS, "EVIDENCE_MISSING"),
            (None, FACTS, "EVIDENCE_MISSING"),
            (["terraform"], None, "EVIDENCE_MISSING"),
            (["absent"], FACTS, "EVIDENCE_UNRESOLVED"),
            (["terraform", "terraform"], FACTS, "EVIDENCE_UNRESOLVED"),
            (["terraform"], FACTS + [FACTS[0]], "EVIDENCE_UNRESOLVED"),
        ):
            with self.subTest(fact_ids=fact_ids, reason=reason):
                self.assertUnknown(reason, generated_factual_confidence(
                    QUESTION, "I use Terraform for deployments", fact_ids, facts))

    def test_unapproved_or_weak_evidence_is_unknown(self):
        for overrides in ({"verified": False}, {"user_approved": False},
                          {"confidence": 79}, {"confidence": True},
                          {"confidence": float("nan")}, {"source": " "},
                          {"requires_review": True}, {"allowed_for_auto_use": False}):
            with self.subTest(overrides=overrides):
                rows = [fact("terraform", "I use Terraform", **overrides)]
                self.assertUnknown("EVIDENCE_NOT_APPROVED", generated_factual_confidence(
                    QUESTION, "I use Terraform", ["terraform"], rows))
        self.assertUnknown("EVIDENCE_NOT_APPROVED", generated_factual_confidence(
            QUESTION, RESPONSE, ["terraform", "ansible"], FACTS,
            minimum_fact_confidence=96))

    def test_text_beyond_the_cited_facts_is_unknown(self):
        for response in (
            "I use Terraform for deployments and Kubernetes",
            "I do not use Terraform for deployments",
            "I use Terraform for deployments?",
            "I use Terraform",
            "I use Terraform for deployments I use Ansible for configuration.",
            "I use Terraform for deployments. I use Ansible for configuration. Daily.",
        ):
            with self.subTest(response=response):
                self.assertUnknown("RESPONSE_NOT_SUPPORTED", generated_factual_confidence(
                    QUESTION, response, ["terraform", "ansible"], FACTS))

    def test_sensitive_and_empty_inputs_are_unknown(self):
        self.assertUnknown("SENSITIVE_QUESTION", generated_factual_confidence(
            "Are you authorized to work in the US?", RESPONSE,
            ["terraform", "ansible"], FACTS))
        for question in (
            "What salary are you looking for?",
            "What are your pay expectations?",
            "What is your required salary?",
            "Are you 18 or older?",
            "Are you a licensed attorney?",
            "Do you hold a CPA license?",
            "What is your desired salary?",
            "Do you hold a professional license?",
        ):
            with self.subTest(question=question):
                self.assertTrue(is_review_sensitive_question(question))
                self.assertUnknown("SENSITIVE_QUESTION", generated_factual_confidence(
                    question, RESPONSE, ["terraform", "ansible"], FACTS))
        self.assertUnknown("QUESTION_TYPE_NOT_ALLOWLISTED",
                           generated_factual_confidence(
                               "What is your favorite color?", RESPONSE,
                               ["terraform", "ansible"], FACTS))
        self.assertEqual(generated_factual_confidence(
            "Do you have a license for the software?", RESPONSE,
            ["terraform", "ansible"], FACTS)["tier"], "GENERATED_FACTUAL")
        for question in (
            "Do you have experience as a licensed attorney?",
            "What is your experience with being treated for cancer?",
            "Do you have experience with your mental health?",
            "What is your experience with your salary?",
            "Do you have experience with being 21+?",
            "Describe your experience with being treated for cancer.",
            "What tools do you use while being treated for cancer?",
            "Which tools do you use to manage your mental health?",
        ):
            with self.subTest(embedded_sensitive=question):
                self.assertUnknown("SENSITIVE_QUESTION", generated_factual_confidence(
                    question, RESPONSE, ["terraform", "ansible"], FACTS))
        self.assertUnknown("SENSITIVE_EVIDENCE", generated_factual_confidence(
            QUESTION, "I am a US citizen", ["status"],
            [fact("status", "I am a US citizen")]))
        self.assertUnknown("QUESTION_MISSING", generated_factual_confidence(
            " ", RESPONSE, ["terraform", "ansible"], FACTS))
        self.assertUnknown("RESPONSE_MISSING", generated_factual_confidence(
            QUESTION, "", ["terraform"], FACTS))
        with self.assertRaisesRegex(
                ValueError, "ANSWER_CONFIDENCE_POLICY_INVALID"):
            generated_factual_confidence(
                QUESTION, RESPONSE, ["terraform"], FACTS,
                minimum_fact_confidence=10)

    def test_sensitive_fact_texts_are_never_generated_factual_evidence(self):
        for text in (
            "I am a licensed attorney",
            "I was treated for cancer",
            "I manage my mental health",
            "My salary is $100,000",
            "I am 21+",
            "I am 18 or older",
            "I hold a CPA license",
        ):
            with self.subTest(text=text):
                rows = [fact("sensitive-fact", text)]
                self.assertUnknown("SENSITIVE_EVIDENCE", generated_factual_confidence(
                    QUESTION, text, ["sensitive-fact"], rows))
                proposal = propose_generated_factual_answer(
                    QUESTION, rows,
                    validate_answer_confidence_policy({
                        "minimum_saved_answer_confidence": 80,
                        "minimum_question_match_confidence": 0.75}),
                    fact_ids=["sensitive-fact"])
                self.assertFalse(proposal["generated"])
                self.assertIsNone(proposal["text"])
                self.assertEqual(proposal["answer_confidence"], {
                    "tier": "UNKNOWN", "score": 0.30,
                    "reason": "SENSITIVE_EVIDENCE"})

    def test_shared_corpus_sensitive_topics_never_produce_generated_factual_answers(self):
        policy = validate_answer_confidence_policy({
            "minimum_saved_answer_confidence": 80,
            "minimum_question_match_confidence": 0.75,
        })
        for question in CORPUS["sensitive"]:
            with self.subTest(question=question):
                self.assertUnknown("SENSITIVE_QUESTION", generated_factual_confidence(
                    question, RESPONSE, ["terraform", "ansible"], FACTS))
                proposal = propose_generated_factual_answer(question, FACTS, policy)
                self.assertFalse(proposal["generated"])
                self.assertIsNone(proposal["text"])
                self.assertEqual(proposal["answer_confidence"]["reason"],
                                 "SENSITIVE_QUESTION")
        for text in CORPUS["sensitive_fact_texts"]:
            with self.subTest(fact_text=text):
                rows = [fact("sensitive-fact", text)]
                self.assertUnknown("SENSITIVE_EVIDENCE", generated_factual_confidence(
                    QUESTION, text, ["sensitive-fact"], rows))

    def test_shared_corpus_must_review_examples_and_wrappers_never_generate(self):
        policy = validate_answer_confidence_policy({
            "minimum_saved_answer_confidence": 80,
            "minimum_question_match_confidence": 0.75,
        })
        for item in CORPUS["must_review"]:
            with self.subTest(must_review=item):
                confidence = generated_factual_confidence(
                    item, RESPONSE, ["terraform", "ansible"], FACTS)
                self.assertNotEqual(confidence["tier"], "GENERATED_FACTUAL")
                proposal = propose_generated_factual_answer(item, FACTS, policy)
                self.assertFalse(proposal["generated"])
                self.assertIsNone(proposal["text"])
                rows = [fact("must-review-fact", item)]
                confidence = generated_factual_confidence(
                    QUESTION, item, ["must-review-fact"], rows)
                self.assertNotEqual(confidence["tier"], "GENERATED_FACTUAL")
                proposal = propose_generated_factual_answer(
                    QUESTION, rows, policy, fact_ids=["must-review-fact"])
                self.assertFalse(proposal["generated"])
                self.assertIsNone(proposal["text"])

        asthma_rows = [fact("asthma", "I have asthma.")]
        asthma = generated_factual_confidence(
            "What tools do you use for asthma?", "I have asthma.",
            ["asthma"], asthma_rows)
        self.assertNotEqual(asthma["tier"], "GENERATED_FACTUAL")
        self.assertUnknown("QUESTION_TYPE_NOT_ALLOWLISTED", asthma)
        self.assertEqual(
            generated_factual_confidence(
                "What tools do you use for asthma?", RESPONSE, ["terraform"], FACTS)["tier"],
            "UNKNOWN")

    def test_shared_corpus_safe_professional_topics_keep_generated_share(self):
        total = 0
        allowed = 0
        for question in CORPUS["safe_questions"]:
            total += 1
            confidence = generated_factual_confidence(
                question, "I use Terraform for deployments.", ["safe"],
                [fact("safe", "I use Terraform for deployments.")])
            if confidence["tier"] == "GENERATED_FACTUAL":
                allowed += 1
        for text in CORPUS["safe_facts"]:
            total += 1
            confidence = generated_factual_confidence(
                QUESTION, text, ["safe-fact"], [fact("safe-fact", text)])
            if confidence["tier"] == "GENERATED_FACTUAL":
                allowed += 1
        self.assertGreater(total, 0)
        self.assertGreaterEqual(allowed / total, 0.95)


class GeneratedFactualProducerTests(unittest.TestCase):
    def test_producer_selects_approved_facts_and_returns_generated_tier(self):
        policy = validate_answer_confidence_policy({
            "minimum_saved_answer_confidence": 80,
            "minimum_question_match_confidence": 0.75,
        })
        result = propose_generated_factual_answer(QUESTION, FACTS, policy)
        self.assertTrue(result["generated"])
        self.assertTrue(result["review_required"])
        self.assertEqual(result["text"],
                         "I use Terraform for deployments. I use Ansible for configuration.")
        self.assertEqual(result["fact_ids"], ["terraform", "ansible"])
        self.assertEqual(result["source"], "Generated from approved profile facts")
        self.assertEqual(result["answer_confidence"], {
            "tier": "GENERATED_FACTUAL", "score": 0.85,
            "reason": "VERBATIM_APPROVED_FACTS"})

    def test_producer_uses_explicit_citations_and_skips_unapproved_facts(self):
        policy = validate_answer_confidence_policy({
            "minimum_saved_answer_confidence": 80,
            "minimum_question_match_confidence": 0.75,
        })
        explicit = propose_generated_factual_answer(
            QUESTION, FACTS, policy, fact_ids=["ansible"])
        self.assertTrue(explicit["generated"])
        self.assertEqual(explicit["text"], "I use Ansible for configuration.")
        self.assertEqual(explicit["fact_ids"], ["ansible"])

        rows = [fact("terraform", "I use Terraform for deployments",
                     verified=False)]
        denied = propose_generated_factual_answer(
            QUESTION, rows, policy, fact_ids=["terraform"])
        self.assertFalse(denied["generated"])
        self.assertIsNone(denied["text"])
        self.assertEqual(denied["fact_ids"], [])
        self.assertEqual(denied["answer_confidence"], {
            "tier": "UNKNOWN", "score": 0.30,
            "reason": "EVIDENCE_NOT_APPROVED"})

    def test_producer_returns_unknown_reasons_when_no_safe_proposal_exists(self):
        policy = validate_answer_confidence_policy({
            "minimum_saved_answer_confidence": 80,
            "minimum_question_match_confidence": 0.75,
        })
        not_allowlisted = propose_generated_factual_answer(
            "What is your favorite color?", FACTS, policy)
        self.assertEqual(not_allowlisted["answer_confidence"]["reason"],
                         "QUESTION_TYPE_NOT_ALLOWLISTED")
        self.assertFalse(not_allowlisted["generated"])
        self.assertIsNone(not_allowlisted["text"])
        irrelevant = propose_generated_factual_answer(
            "Which programming languages have you used?", FACTS, policy)
        self.assertEqual(irrelevant["answer_confidence"]["reason"],
                         "NO_MATCHING_APPROVED_FACTS")
        self.assertFalse(irrelevant["generated"])
        self.assertIsNone(irrelevant["text"])

        sensitive = propose_generated_factual_answer(
            "What is your ethnicity?", FACTS, policy)
        self.assertEqual(sensitive["answer_confidence"]["reason"],
                         "SENSITIVE_QUESTION")
        for question in (
            "What salary are you looking for?",
            "What are your pay expectations?",
            "What is your required salary?",
            "Are you 18 or older?",
            "Are you a licensed attorney?",
            "Do you hold a CPA license?",
            "What is your desired salary?",
            "Do you hold a professional license?",
        ):
            with self.subTest(question=question):
                proposal = propose_generated_factual_answer(question, FACTS, policy)
                self.assertFalse(proposal["generated"])
                self.assertIsNone(proposal["text"])
                self.assertEqual(proposal["answer_confidence"], {
                    "tier": "UNKNOWN", "score": 0.30,
                    "reason": "SENSITIVE_QUESTION"})

        blocked_policy = validate_answer_confidence_policy({
            "minimum_saved_answer_confidence": 80,
            "minimum_question_match_confidence": 0.75,
            "tier_thresholds": {
                **DEFAULT_TIER_THRESHOLDS, "GENERATED_FACTUAL": 0.90},
        })
        blocked = propose_generated_factual_answer(QUESTION, FACTS, blocked_policy)
        self.assertEqual(blocked["answer_confidence"], {
            "tier": "UNKNOWN", "score": 0.30,
            "reason": "CONFIGURED_TIER_THRESHOLD_NOT_MET"})
        self.assertFalse(blocked["generated"])
        self.assertIsNone(blocked["text"])

    def test_generated_factual_allowlist_is_explicit_and_narrow(self):
        for question in (
            "Which tools do you use for deployments?",
            "Which tool do you use for deployments?",
            "What tools do you use?",
            "Which programming languages have you used?",
            "What tech stack have you worked with?",
            "What CRM systems have you used?",
            "Do you have experience with software license management?",
            "How have you used salary trend analysis?",
            "Describe your experience with pay equity audits.",
            "What is your experience with pay equity audits?",
            "Have you worked with trade show licensing?",
            "How many years of Python experience do you have?",
            "Do you have a license for the software?",
        ):
            with self.subTest(allowed=question):
                self.assertTrue(is_generated_factual_question_allowed(question))
        for question in (
            "What salary are you looking for?",
            "What are your pay expectations?",
            "What is your required salary?",
            "Are you 18 or older?",
            "Are you a licensed attorney?",
            "Do you hold a CPA license?",
            "What is your favorite color?",
            "Where do you live?",
            "Why do you want to work here?",
        ):
            with self.subTest(denied=question):
                self.assertFalse(is_generated_factual_question_allowed(question))


if __name__ == "__main__":
    unittest.main()
