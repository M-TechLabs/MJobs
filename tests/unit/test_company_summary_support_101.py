"""MJ-REQ-100: generated employer claims must quote whole, visible source words."""
import unittest

from services.ai.structured_output import CompanySummaryResult
from services.company_discovery import company_context_refresh as refresh


def _supported(source, claim, *, truncated=False, statement=None):
    result = CompanySummaryResult(
        company_name="Acme", industry=claim, summary=claim, key_signals=[claim],
    )
    snapshot = {
        "text_excerpt": source,
        "text_length": len(source) + (1 if truncated else 0),
    }
    if statement is not None:
        snapshot["employer_statement"] = {"statement": statement}
    return refresh._summary_has_source_support(result, snapshot)


class CompanySummarySupportTests(unittest.TestCase):
    def test_claim_cannot_start_or_end_inside_a_source_token(self):
        for source, claim in (
            ("Acme runs a pharmacy.", "arm"),
            ("Acme runs a pharmacy.", "pharm"),
            ("Acme ends confusion.", "fusion"),
            ("Acme is a non-profit.", "profit"),
            ("Acme is a non\u2011profit.", "profit"),
            ("Acme is a non\u00adprofit.", "profit"),
            ("Acme doesn't ship.", "Acme doesn"),
            ("Acme raised 2.5 million.", "5 million"),
            ("Acme serves 1,000 customers.", "000 customers"),
        ):
            with self.subTest(source=source, claim=claim):
                self.assertFalse(_supported(source, claim))

    def test_whole_word_quotes_still_pass(self):
        for source, claim in (
            ("Acme builds regional infrastructure.", "Regional infrastructure"),
            ("Acme builds regional infrastructure.", "Acme builds regional infrastructure."),
            ("Acme ships C++, .NET and Python.", "C++"),
            ("Acme ships C++, .NET and Python.", ".NET"),
            ("Armory first, then an arm.", "arm"),
            ("<p><b>Acme</b> builds\n  regional\n  infrastructure.</p>",
             "Acme builds regional infrastructure."),
            ("R&amp;D for regional grids", "R&D"),
            ("Acme serves a < b customers", "Acme serves"),
        ):
            with self.subTest(source=source, claim=claim):
                self.assertTrue(_supported(source, claim))

    def test_markup_and_hidden_text_are_not_source_evidence(self):
        for source in (
            "<script>var x = 'Antarctic fusion';</script><p>Acme</p>",
            '<script type="application/ld+json">{"name":"Other",'
            '"description":"Antarctic fusion"}</script><p>Acme</p>',
            "<style>.x::after{content:'Antarctic fusion'}</style><p>Acme</p>",
            "<noscript>Antarctic fusion</noscript><p>Acme</p>",
            "<template><p>Antarctic fusion</p></template><p>Acme</p>",
            "<!-- Antarctic fusion --><p>Acme</p>",
            "<!DOCTYPE Antarctic fusion><p>Acme</p>",
            '<meta name="description" content="Antarctic fusion"><p>Acme</p>',
            '<p data-note="Antarctic fusion">Acme</p>',
            "<p hidden>Antarctic fusion</p><p>Acme</p>",
            '<div aria-hidden="true"><p>Antarctic fusion</p></div><p>Acme</p>',
            '<p style="display: none">Antarctic fusion</p><p>Acme</p>',
        ):
            with self.subTest(source=source):
                self.assertFalse(_supported(source, "Antarctic fusion"))
        self.assertFalse(_supported("<div class='x'>Acme</div>", "div"))

    def test_unterminated_markup_does_not_become_evidence(self):
        for tail in (
            "<script>var x = 'Antarctic fusion';",
            "<!-- Antarctic fusion and more",
            "<!-- old > Antarctic fusion <b>and</b> more",
            '<div data-note="x > Antarctic fusion',
            "<![CDATA[Antarctic fusion",
        ):
            for truncated in (False, True):
                with self.subTest(tail=tail, truncated=truncated):
                    self.assertFalse(_supported(
                        "<p>Acme</p>" + tail, "Antarctic fusion", truncated=truncated,
                    ))

    def test_truncated_excerpt_does_not_complete_a_cut_off_word(self):
        self.assertFalse(_supported("Acme runs a pharm", "pharm", truncated=True))
        self.assertTrue(_supported("Acme runs a pharm", "pharm"))
        self.assertTrue(_supported("Acme runs a pharm", "Acme runs", truncated=True))

    def test_claim_cannot_be_joined_across_page_blocks(self):
        for source in (
            "<h2>Acme never sells</h2><p>weapons</p>",
            "<ul><li>Acme never sells</li> <li>weapons</li></ul>",
            "<p>Acme never sells<br>weapons</p>",
            "<table><tr><td>Acme never sells</td> <td>weapons</td></tr></table>",
        ):
            with self.subTest(source=source):
                self.assertFalse(_supported(source, "sells weapons"))

    def test_attributed_statement_remains_evidence(self):
        self.assertTrue(_supported(
            "<p>Acme</p>", "regional infrastructure",
            statement="Acme builds regional infrastructure.",
        ))
        self.assertFalse(_supported(
            "<p>Acme</p>", "infra",
            statement="Acme builds regional infrastructure.",
        ))

    def test_punctuation_only_claim_is_unsupported(self):
        self.assertFalse(_supported("Acme - regional grids.", "-"))


if __name__ == "__main__":
    unittest.main()
