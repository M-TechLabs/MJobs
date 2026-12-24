"""Deterministic offline regressions from the Recruitee live read (#351).

The bounded public posting read observed Recruitee's posting markup: labels
carry a trailing required-marker asterisk, standard contact fields use
"Your email address" and "Your phone number" placeholders, ``/c/new`` is the
application route alias, and the full posting HTML exceeds the bounded static
markup cap. These tests pin the resulting parser behavior without network,
browser, form interaction, document upload, or submission.
"""
from __future__ import annotations

import json
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.lever_markup import (
    MAX_MARKUP_LENGTH,
    analyze_lever_markup,
)
from services.applications.adapters.recruitee import RecruiteeApplicationAdapter
from services.applications.form_review_providers import (
    analyze_application_form,
    normalize_application_route,
)


ROUTE = "https://example.recruitee.com/o/software-engineer"
ALIAS = ROUTE + "/c/new"
STANDARD_CONTACT_HTML = """<form>
  <label for="candidate-name">Full name *</label>
  <input id="candidate-name" name="candidate.name" type="text"
         placeholder="Full name" required>
  <label for="candidate-email">Email address *</label>
  <input id="candidate-email" name="candidate.email" type="email"
         placeholder="Your email address" required>
  <label for="candidate-phone">Phone number *</label>
  <input id="candidate-phone" name="candidate.phone" type="tel"
         placeholder="Your phone number" required>
</form>"""


def offline_sentinels():
    return (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    )


class RecruiteeLiveReadParserRegressionTests(unittest.TestCase):
    def setUp(self):
        self.adapter = RecruiteeApplicationAdapter()

    def test_c_new_application_alias_normalizes_to_canonical_posting(self):
        expected = {
            "provider": "recruitee",
            "tenant": "example",
            "requisition": "software-engineer",
            "url": ROUTE,
        }
        self.assertEqual(self.adapter.normalize_route({
            "provider": "recruitee", "url": ALIAS,
        }), expected)
        self.assertEqual(self.adapter.normalize_route({
            "provider": "Recruitee",
            "url": "https://Example.recruitee.com:443/o/Software-Engineer/c/new?utm_source=fixture",
            "tenant": "Example",
            "requisition": "Software-Engineer",
        }), expected)
        self.assertEqual(normalize_application_route("recruitee", ALIAS), expected)
        self.assertEqual(self.adapter.normalize_route({
            "provider": "recruitee",
            "url": ROUTE,
        }), expected)
        invalid = (
            ROUTE + "/apply",
            ROUTE + "/c/old",
            ROUTE + "/c",
            ALIAS + "/extra",
            ALIAS + "/",
            ROUTE + "/C/NEW",
            ALIAS + "#apply",
            "http://example.recruitee.com/o/software-engineer/c/new",
            "https://user@example.recruitee.com/o/software-engineer/c/new",
            "https://example.recruitee.com:8443/o/software-engineer/c/new",
            "https://example.recruitee.com/c/new",
            "https://a.b.recruitee.com/o/software-engineer/c/new",
        )
        for url in invalid:
            with self.subTest(url=url):
                self.assertIsNone(self.adapter.normalize_route({
                    "provider": "recruitee", "url": url,
                }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "recruitee", "url": ALIAS, "tenant": "other",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "recruitee", "url": ALIAS, "requisition": "other-job",
        }))

    def test_application_alias_dispatches_to_same_value_free_analysis(self):
        first, second, browser = offline_sentinels()
        with first, second, browser:
            canonical = analyze_application_form(
                "recruitee", STANDARD_CONTACT_HTML, route_url=ROUTE,
            )
            alias = analyze_application_form(
                "recruitee", STANDARD_CONTACT_HTML, route_url=ALIAS,
            )
            alias_bytes = analyze_application_form(
                "recruitee", STANDARD_CONTACT_HTML.encode("utf-8"), route_url=ALIAS,
            )
        self.assertEqual(alias, canonical)
        self.assertEqual(alias_bytes, canonical)
        self.assertEqual(canonical["status"], "ANALYZED")
        self.assertIsNone(canonical["reason"])
        self.assertEqual(
            [field["name"] for field in canonical["fields"]],
            ["candidate.name", "candidate.email", "candidate.phone"],
        )
        self.assertEqual(
            [field["type"] for field in canonical["fields"]],
            ["text", "email", "tel"],
        )
        self.assertTrue(all(field["required"] is True for field in canonical["fields"]))
        self.assertTrue(all(field["review_reason"] is None for field in canonical["fields"]))
        serialized = json.dumps([canonical, alias])
        self.assertNotIn("PRIVATE_", serialized)
        self.assertNotIn("submission", serialized)

    def test_live_observed_standard_prompts_pass_while_custom_prompts_require_review(self):
        standard = {
            "tag": "input", "id": "candidate-email", "name": "candidate.email",
            "input_type": "email", "labels": ["Email address *"],
            "placeholder": "Your email address", "aria_label": None,
            "sensitivity": "STANDARD", "ambiguous": False,
        }
        self.assertFalse(self.adapter.requires_human_review({
            "status": "PASS", "fields": [standard],
        }))
        phone = {
            **standard, "id": "candidate-phone", "name": "candidate.phone",
            "input_type": "tel", "labels": ["Phone number *"],
            "placeholder": "Your phone number",
        }
        self.assertFalse(self.adapter.requires_human_review({
            "status": "PASS", "fields": [phone],
        }))
        for field in (
            {**standard, "placeholder": "Why do you want to work here?"},
            {**standard, "labels": ["Why do you want to work here?"]},
            {**standard, "placeholder": "Your email address\u00a0"},
            {**standard, "placeholder": "Your email address is required for what?"},
        ):
            with self.subTest(field=field):
                self.assertTrue(self.adapter.requires_human_review({
                    "status": "PASS", "fields": [field],
                }))

    def test_oversized_saved_page_fails_closed_at_markup_limit(self):
        standard = analyze_lever_markup(STANDARD_CONTACT_HTML)
        self.assertEqual(standard["status"], "PASS")
        oversized = (
            "<!doctype html><html><head>" + "x" * (MAX_MARKUP_LENGTH + 1)
            + "</head><body>" + STANDARD_CONTACT_HTML + "</body></html>"
        )
        self.assertEqual(analyze_lever_markup(oversized), {
            "status": "UNKNOWN", "reason": "MARKUP_LIMIT_EXCEEDED", "fields": [],
        })
        for route_url in (ROUTE, ALIAS):
            with self.subTest(route_url=route_url):
                self.assertEqual(analyze_application_form(
                    "recruitee", oversized, route_url=route_url,
                ), {
                    "status": "REVIEW_REQUIRED",
                    "reason": "MARKUP_LIMIT_EXCEEDED",
                    "fields": [],
                })

    def test_empty_recruitee_captcha_token_placeholder_stays_challenge_protected(self):
        markup = STANDARD_CONTACT_HTML.replace(
            "</form>",
            '<div id="input-captchaToken-radix-:R47l9r6l:"></div>'
            '<div role="alert" id="input-captchaToken-radix-:R47l9r6l:-error" '
            'class="error"></div></form>',
        )
        self.assertEqual(analyze_lever_markup(markup), {
            "status": "UNKNOWN", "reason": "CHALLENGE_PROTECTED", "fields": [],
        })
        self.assertEqual(analyze_application_form("recruitee", markup, route_url=ALIAS), {
            "status": "REVIEW_REQUIRED",
            "reason": "CHALLENGE_PROTECTED",
            "fields": [],
        })


if __name__ == "__main__":
    unittest.main()
