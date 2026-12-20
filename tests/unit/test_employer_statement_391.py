"""Synthetic controls for bounded employer-attributed statement extraction."""
import hashlib
import json
import unittest

from services.company_discovery.employer_statement import (
    canonical_response_url,
    extract_employer_statement,
    is_valid_employer_statement_provenance,
    response_origin,
)


RESPONSE_URL = "https://careers.example.test/about"
APPROVED_ORIGIN = "https://careers.example.test"


def _response(*entries):
    graph = {"@graph": list(entries)}
    payload = json.dumps(graph, ensure_ascii=False, separators=(",", ":"))
    return (
        '<html><script type="application/ld+json">'
        + payload
        + "</script></html>"
    ).encode("utf-8")


def _organization(description, *, name="Example Systems", url=RESPONSE_URL,
                  entity_id=RESPONSE_URL + "#organization"):
    return {
        "@type": "https://schema.org/Organization",
        "@id": entity_id,
        "name": name,
        "url": url,
        "description": description,
    }


class EmployerStatementTests(unittest.TestCase):
    def _extract(self, body, **options):
        return extract_employer_statement(
            body,
            response_url=options.pop("response_url", RESPONSE_URL),
            approved_response_origin=options.pop("approved_response_origin", APPROVED_ORIGIN),
            company_name=options.pop("company_name", "Example Systems"),
            **options,
        )

    def test_matching_statement_is_normalized_and_returns_only_attributed_source_data(self):
        response = _response(_organization(
            "<p>Cafe\u0301   builds</p>\n dependable\t platforms."
        ))

        result = self._extract(response)

        self.assertEqual(result["statement"], "Café builds\ndependable platforms.")
        self.assertEqual(result["statement_kind"], "ORGANIZATION_DESCRIPTION")
        self.assertEqual(result["organization_name"], "Example Systems")
        self.assertEqual(result["attribution"], "EMPLOYER_STRUCTURED_PAGE_STATEMENT")
        self.assertEqual(result["canonical_url"], RESPONSE_URL)
        self.assertEqual(result["response_sha256"], hashlib.sha256(response).hexdigest())
        self.assertEqual(
            result["statement_sha256"],
            hashlib.sha256(result["statement"].encode("utf-8")).hexdigest(),
        )
        self.assertEqual(set(result), {
            "statement_kind", "statement", "organization_name", "attribution",
            "canonical_url", "response_sha256", "statement_sha256",
        })
        self.assertNotIn("verified", result)
        self.assertNotIn("user_approved", result)

    def test_multiline_excluded_markup_is_removed_while_surviving_lf_is_preserved(self):
        entry = _organization(
            "First line.\n"
            "<script>\nforged script text\n</script>\n"
            "<style>\nforged style text\n</style>\n"
            "<noscript>\nforged noscript text\n</noscript>\n"
            "Second line."
        )
        # Keep markup in the decoded JSON-LD description without placing a
        # literal closing script token in the containing HTML script element.
        payload = json.dumps(
            {"@graph": [entry]}, ensure_ascii=False, separators=(",", ":")
        ).replace("<", r"\u003c")
        body = (
            '<html><script type="application/ld+json">'
            + payload
            + "</script></html>"
        ).encode("utf-8")

        result = self._extract(body)

        self.assertEqual(result["statement"], "First line.\nSecond line.")
        self.assertNotIn("forged", result["statement"])

    def test_adjacent_block_elements_keep_a_line_boundary(self):
        result = self._extract(_response(_organization(
            "<p>First paragraph.</p><h2>Second heading.</h2>"
        )))

        self.assertEqual(result["statement"], "First paragraph.\nSecond heading.")

    def test_identical_duplicate_organization_entries_collapse_deterministically(self):
        entry = _organization("We build reliable systems.")

        result = self._extract(_response(entry, dict(entry)))

        self.assertEqual(result["statement"], "We build reliable systems.")

    def test_conflicting_matching_statements_are_omitted(self):
        result = self._extract(_response(
            _organization("We build reliable systems."),
            _organization("We provide financial services."),
        ))

        self.assertIsNone(result)

    def test_unmatched_organization_is_omitted_and_verified_alias_can_match(self):
        self.assertIsNone(self._extract(_response(
            _organization("Unrelated statement.", name="Other Employer")
        )))

        result = self._extract(
            _response(_organization("We build reliable systems.", name="Example Holdings")),
            verified_aliases=("Example Holdings",),
        )

        self.assertIsNotNone(result)
        self.assertEqual(result["statement"], "We build reliable systems.")
        self.assertEqual(result["organization_name"], "Example Holdings")

    def test_every_organization_url_and_id_must_match_the_approved_origin(self):
        for changed in (
            {"url": "https://attacker.example.test/about"},
            {"entity_id": "https://attacker.example.test/#organization"},
        ):
            with self.subTest(changed=changed):
                entry = _organization("We build reliable systems.", **changed)
                with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ORGANIZATION_ORIGIN_MISMATCH"):
                    self._extract(_response(entry))

        unrelated = _organization(
            "Unrelated.", name="Other Employer", url="https://outside.invalid/about"
        )
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ORGANIZATION_ORIGIN_MISMATCH"):
            self._extract(_response(unrelated))

        malformed_url = _organization("Statement.", entity_id="https://[invalid")
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ORGANIZATION_URL_INVALID"):
            self._extract(_response(malformed_url))

    def test_response_and_approved_origin_must_match_exactly(self):
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ORIGIN_MISMATCH"):
            self._extract(
                _response(_organization("We build reliable systems.")),
                approved_response_origin="https://example.test",
            )
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ORIGIN_INVALID"):
            self._extract(
                _response(_organization("We build reliable systems.")),
                response_url="https://user@careers.example.test/about",
            )

    def test_only_https_response_and_expected_origins_are_accepted(self):
        body = _response(_organization("We build reliable systems."))
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ORIGIN_INVALID"):
            self._extract(
                body,
                response_url="http://careers.example.test/about",
                approved_response_origin="http://careers.example.test",
            )

    def test_actual_final_response_origin_must_match_verified_expected_source(self):
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ORIGIN_MISMATCH"):
            self._extract(
                _response(_organization("We build reliable systems.")),
                response_url="https://redirected.example.test/final",
                approved_response_origin=APPROVED_ORIGIN,
            )

    def test_canonical_source_url_drops_query_and_fragment(self):
        result = self._extract(
            _response(_organization("We build reliable systems.")),
            response_url=RESPONSE_URL + "?session=private#details",
        )

        self.assertEqual(result["canonical_url"], RESPONSE_URL)

    def test_absent_structured_statement_is_omitted(self):
        self.assertIsNone(self._extract(b"<html><p>No structured employer statement.</p></html>"))
        self.assertIsNone(self._extract(_response({"@type": "Organization", "name": "Example Systems"})))

    def test_malformed_duplicate_keys_and_non_finite_values_are_rejected(self):
        for document in (
            b'<script type="application/ld+json">{broken</script>',
            b'<script type="application/ld+json">'
            b'{"@type":"Organization","name":"Example Systems",'
            b'"name":"Example Systems","description":"Claim."}</script>',
            b'<script type="application/ld+json">'
            b'{"@type":"Organization","name":"Example Systems",'
            b'"description":NaN}</script>',
            b'<script type="application/ld+json">'
            b'{"@type":"Organization","name":"Example Systems",'
            b'"description":"Claim.","numeric":1e9999}</script>',
        ):
            with self.subTest(document=document[:60]):
                with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_STRUCTURED_DATA_INVALID"):
                    self._extract(document)

    def test_response_raw_and_normalized_statement_bounds_are_enforced(self):
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_RESPONSE_SIZE_INVALID"):
            self._extract(b"x" * 2_000_001)

        response = _response(_organization("A statement longer than this configured bound."))
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_TEXT_LIMIT"):
            self._extract(response, max_statement_chars=20)

        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_STRUCTURED_DATA_LIMIT"):
            self._extract(_response(_organization("x" * 110_000)))

    def test_invalid_alias_and_non_utf8_inputs_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ALIAS_INVALID"):
            self._extract(_response(_organization("Claim.")), verified_aliases=("",))
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_RESPONSE_ENCODING_INVALID"):
            self._extract(b"\xff\xfe")

    def test_individual_current_identity_and_alias_limits_include_raw_and_normalized_names(self):
        body = _response(_organization("Claim."))
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_COMPANY_INVALID"):
            self._extract(body, company_name="x" * 501)
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_COMPANY_INVALID"):
            self._extract(body, company_name="x" * 201)
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_COMPANY_INVALID"):
            self._extract(body, company_name="Example Systems" + "\U0001f600" * 250)
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ALIAS_INVALID"):
            self._extract(body, verified_aliases=("x" * 501,))
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ALIAS_INVALID"):
            self._extract(body, verified_aliases=("x" * 201,))
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ALIAS_INVALID"):
            self._extract(body, verified_aliases=("\U0001f600" * 300,))
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ALIAS_INVALID"):
            self._extract(body, verified_aliases=("Example Holdings" + "\U0001f600" * 250,))

    def test_alias_count_aggregate_size_and_normalized_collisions_fail_closed(self):
        body = _response(_organization("Claim."))
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ALIAS_INVALID"):
            self._extract(body, verified_aliases=tuple(f"Alias {index}" for index in range(101)))

        large_aliases = tuple(f"Alias{index} " + "x" * 190 for index in range(21))
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_IDENTITY_LIMIT"):
            self._extract(body, verified_aliases=large_aliases)

        wide_aliases = tuple(f"Wide{index} " + "\U0001f600" * 200 for index in range(11))
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_IDENTITY_LIMIT"):
            self._extract(body, verified_aliases=wide_aliases)

        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ALIAS_AMBIGUOUS"):
            self._extract(body, verified_aliases=("Example Holdings", "example-holdings"))
        with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ALIAS_AMBIGUOUS"):
            self._extract(body, verified_aliases=("Example Systems Inc",))

    def test_public_provenance_helpers_canonicalize_https_origins_and_urls(self):
        self.assertEqual(
            canonical_response_url(
                "https://CAREERS.Example.Test:443/about?session=private#details"
            ),
            "https://careers.example.test/about",
        )
        self.assertEqual(
            response_origin("https://CAREERS.Example.Test:443/about?session=private"),
            "https://careers.example.test",
        )
        for invalid in (
            "http://careers.example.test/about",
            "https://user@careers.example.test/about",
            "https://careers.example.test:8443/about",
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, "EMPLOYER_STATEMENT_ORIGIN_INVALID"):
                    response_origin(invalid)

    def test_persisted_provenance_validation_accepts_extracted_record_and_rejects_tampering(self):
        response = _response(_organization(
            "We build reliable systems.\nSecond line."
        ))
        result = self._extract(response)
        self.assertTrue(is_valid_employer_statement_provenance(
            result,
            response_url=RESPONSE_URL,
            response_sha256=result["response_sha256"],
        ))
        self.assertTrue(is_valid_employer_statement_provenance(
            result,
            response_url=RESPONSE_URL + "?session=private#details",
            response_sha256=result["response_sha256"],
        ))

        def tampered(**changes):
            changed = dict(result)
            changed.update(changes)
            return changed

        invalid_records = (
            None,
            "not-a-record",
            tampered(statement="Forged claim."),
            tampered(statement_sha256="0" * 64),
            tampered(response_sha256="0" * 64),
            tampered(canonical_url="https://careers.example.test/other"),
            tampered(statement_kind="PAGE_PROSE"),
            tampered(attribution="USER_PROVIDED"),
            tampered(organization_name=""),
            tampered(organization_name="Example\x00Systems"),
            tampered(statement="line\r\nbreak"),
            tampered(statement="bad\x00text"),
            {**result, "unexpected": "field"},
            {key: value for key, value in result.items() if key != "canonical_url"},
        )
        for index, record in enumerate(invalid_records):
            with self.subTest(index=index):
                self.assertFalse(is_valid_employer_statement_provenance(
                    record,
                    response_url=RESPONSE_URL,
                    response_sha256=result["response_sha256"],
                ))
        self.assertFalse(is_valid_employer_statement_provenance(
            result,
            response_url="https://careers.example.test/other",
            response_sha256=result["response_sha256"],
        ))
        self.assertFalse(is_valid_employer_statement_provenance(
            result,
            response_url=RESPONSE_URL,
            response_sha256="f" * 64,
        ))
        self.assertFalse(is_valid_employer_statement_provenance(
            result,
            response_url=RESPONSE_URL,
            response_sha256="not-a-sha256",
        ))


if __name__ == "__main__":
    unittest.main()
