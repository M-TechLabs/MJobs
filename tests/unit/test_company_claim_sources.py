"""Every company claim is shown with its whole source sentence (MJ-REQ-100)."""
import json
import unittest

from services.documents.company_claim_sources import (
    company_claim_sources, saved_letter_claim_sources,
)


def context(excerpt, summary, *, industry="Rail", signals=(), statement=None, length=None):
    snapshot = {"text_excerpt": excerpt,
                "text_length": len(excerpt) if length is None else length}
    if statement is not None:
        snapshot["employer_statement"] = {"statement": statement}
    return {
        "content_origin": "GENERATED", "source_snapshot": snapshot,
        "content": json.dumps({"company_name": "Acme", "industry": industry,
                               "summary": summary, "key_signals": list(signals)}),
    }


def sources(excerpt, summary, **kwargs):
    return company_claim_sources(context(excerpt, summary, **kwargs))[0]["sources"]


def sentences(excerpt, summary, **kwargs):
    return [source["sentence"] for source in sources(excerpt, summary, **kwargs)]


class CompanyClaimSourcesTests(unittest.TestCase):
    def test_full_sentence_keeps_the_negation_and_qualifier_a_quote_drops(self):
        page = "<p>We sell tickets. Acme does not build rail signals except in tests. Join us.</p>"
        self.assertEqual(sentences(page, "BUILD RAIL SIGNALS"),
                         ["Acme does not build rail signals except in tests."])

    def test_every_sentence_that_quotes_the_claim_is_listed(self):
        page = "<p>Acme builds rail signals.</p><p>Acme no longer builds rail signals.</p>"
        self.assertEqual(sentences(page, "builds rail signals"),
                         ["Acme builds rail signals.", "Acme no longer builds rail signals."])

    def test_doubtful_boundaries_are_not_split(self):
        for sentence in (
            "Acme Inc. Europe does not build rail signals.",
            "We do not, e.g. Acme Labs, build rail signals.",
            "Outside the U.K. We never build rail signals.",
            "Under plan No. Seven we may build rail signals.",
            "Since approx. 2001 and not before, we build rail signals.",
        ):
            with self.subTest(sentence=sentence):
                self.assertEqual(sentences(f"<p>{sentence}</p>", "build rail signals"),
                                 [sentence])

    def test_list_lead_in_and_previous_text_accompany_a_list_item(self):
        page = "<p>We do not:</p><ul><li>sell data</li><li>build rail signals</li></ul>"
        self.assertEqual(sources(page, "build rail signals")[0]["preceding"],
                         ["We do not:", "sell data"])

    def test_quote_spanning_sentences_shows_all_of_them(self):
        page = "<p>Myth: we build rail. We sell signals. That is false.</p>"
        self.assertEqual(sentences(page, "build rail. We sell"),
                         ["Myth: we build rail. We sell signals."])

    def test_only_whole_words_count_and_entities_are_decoded(self):
        page = "<p>Scars are bad.</p><p>Research &amp; development of cars.</p>"
        self.assertEqual(sentences(page, "cars"), ["Research & development of cars."])

    def test_truncated_capture_marks_its_last_sentence(self):
        page = "<p>Acme builds rail signals only when"
        self.assertTrue(sources(page, "builds rail signals", length=9000)[0]["cut_off"])
        self.assertFalse(sources(page, "builds rail signals")[0]["cut_off"])

    def test_industry_signals_and_employer_statement_have_sources(self):
        claims = company_claim_sources(context(
            "<p>Rail is our past.</p>", "not a bank", signals=["signals"],
            statement="Acme is not a bank.\nWe make signals."))
        self.assertEqual([claim["field"] for claim in claims],
                         ["summary", "industry", "key_signal"])
        self.assertEqual(claims[0]["sources"][0]["origin"], "EMPLOYER_STATEMENT")
        self.assertEqual(claims[0]["sources"][0]["sentence"], "Acme is not a bank.")
        self.assertEqual(claims[1]["sources"][0]["sentence"], "Rail is our past.")
        self.assertEqual(claims[2]["sources"][0]["sentence"], "We make signals.")

    def test_typed_text_has_no_captured_sentence(self):
        self.assertEqual(
            company_claim_sources({"content_origin": "USER_PROVIDED", "content": " Typed. "}),
            [{"field": "user_provided", "text": "Typed.", "sources": []}])

    def test_saved_letter_without_usable_snapshot_is_unavailable_not_empty(self):
        self.assertEqual(saved_letter_claim_sources({"generation_context": {}}), [])
        self.assertIsNone(saved_letter_claim_sources(
            {"generation_context": {"company_context": {"content_origin": "GENERATED"}}}))


if __name__ == "__main__":
    unittest.main()
