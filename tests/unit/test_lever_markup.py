import json
import unittest

from services.applications.adapters.lever_markup import analyze_lever_markup


class LeverMarkupTests(unittest.TestCase):
    def test_control_summaries_discard_values_and_classify_sensitive_fields(self):
        result = analyze_lever_markup([
            {"tag": "input", "id": "candidate-email", "name": "email",
             "labels": ["Email address"], "input_type": "email",
             "value": "PRIVATE_CURRENT_VALUE", "answer": "PRIVATE_ANSWER"},
            {"tag": "input", "id": "birth-date", "labels": ["Date of birth"],
             "value": "PRIVATE_BIRTH_DATE"},
        ])

        self.assertEqual(result["status"], "PASS")
        self.assertEqual([field["sensitivity"] for field in result["fields"]],
                         ["STANDARD", "SENSITIVE"])
        serialized = json.dumps(result)
        for secret in ("PRIVATE_CURRENT_VALUE", "PRIVATE_ANSWER", "PRIVATE_BIRTH_DATE"):
            self.assertNotIn(secret, serialized)
        self.assertTrue(all("value" not in field and "answer" not in field
                            for field in result["fields"]))

    def test_static_markup_extracts_only_control_metadata_and_label_text(self):
        markup = '''<form><label for="full-name">Full name</label>
          <input id="full-name" name="name" value="PRIVATE_VALUE">
          <label for="country">Country</label><select id="country" name="country">
            <option value="us">United States</option><option value="ca">Canada</option>
          </select><textarea name="cover_note">PRIVATE_ANSWER</textarea></form>'''

        result = analyze_lever_markup(markup)

        self.assertEqual(result["status"], "PASS")
        self.assertEqual([field["labels"] for field in result["fields"]],
                         [["Full name"], ["Country"], []])
        self.assertEqual(result["fields"][1]["options"], ["United States", "Canada"])
        serialized = json.dumps(result)
        self.assertNotIn("PRIVATE_VALUE", serialized)
        self.assertNotIn("PRIVATE_ANSWER", serialized)
        self.assertNotIn('"value"', serialized)

    def test_raw_text_textarea_content_never_leaks_into_metadata_or_labels(self):
        markup = (
            '<form><textarea name="cover">PRIVATE <input id="PRIVATE_ID" '
            'name="PRIVATE_NAME" value="PRIVATE_VALUE"></textarea>'
            '<input name="email"></form>'
        )

        result = analyze_lever_markup(markup)

        self.assertEqual(result["status"], "PASS")
        self.assertEqual([field["name"] for field in result["fields"]],
                         ["cover", "email"])
        serialized = json.dumps(result)
        for secret in ("PRIVATE", "PRIVATE_ID", "PRIVATE_NAME", "PRIVATE_VALUE"):
            self.assertNotIn(secret, serialized)

        wrapped = analyze_lever_markup(
            '<form><label>Cover letter <textarea name="cover">PRIVATE_ANSWER'
            '</textarea></label><input name="email"></form>'
        )
        self.assertEqual(wrapped["status"], "PASS")
        self.assertEqual(wrapped["fields"][0]["labels"], ["Cover letter"])
        self.assertNotIn("PRIVATE_ANSWER", json.dumps(wrapped))

    def test_self_closing_textarea_is_treated_as_open_raw_text(self):
        unclosed = analyze_lever_markup(
            '<form><textarea name="cover"/><input id="PRIVATE_ID" '
            'name="PRIVATE_NAME"><input name="email"></form>'
        )
        self.assertEqual(unclosed["status"], "UNKNOWN")
        self.assertEqual(unclosed["reason"], "MARKUP_PARSE_FAILED")
        self.assertEqual(unclosed["fields"], [])
        self.assertNotIn("PRIVATE", json.dumps(unclosed))

        closed = analyze_lever_markup(
            '<form><textarea name="cover"/>PRIVATE <input id="PRIVATE_ID" '
            'name="PRIVATE_NAME"></textarea><input name="email"></form>'
        )
        self.assertEqual(closed["status"], "PASS")
        self.assertEqual([field["name"] for field in closed["fields"]],
                         ["cover", "email"])
        self.assertNotIn("PRIVATE", json.dumps(closed))

    def test_raw_text_title_xmp_and_iframe_contents_are_ignored(self):
        for tag in ("title", "xmp", "iframe"):
            with self.subTest(tag=tag):
                markup = (
                    f'<form><{tag}><input id="PRIVATE_ID" name="PRIVATE_NAME">'
                    f'</{tag}><input name="email"></form>'
                )
                result = analyze_lever_markup(markup)
                self.assertEqual(result["status"], "PASS")
                self.assertEqual([field["name"] for field in result["fields"]],
                                 ["email"])
                self.assertNotIn("PRIVATE", json.dumps(result))

    def test_self_closing_style_is_raw_text_and_fails_closed_when_unclosed(self):
        unclosed = analyze_lever_markup(
            '<form><style/><input id="PRIVATE_ID" name="PRIVATE_NAME">'
            '<input name="email"></form>'
        )
        self.assertEqual(unclosed["status"], "UNKNOWN")
        self.assertEqual(unclosed["reason"], "MARKUP_PARSE_FAILED")
        self.assertEqual(unclosed["fields"], [])
        self.assertNotIn("PRIVATE", json.dumps(unclosed))

        closed = analyze_lever_markup(
            '<form><style/><input id="PRIVATE_ID" name="PRIVATE_NAME"></style>'
            '<input name="email"></form>'
        )
        self.assertEqual(closed["status"], "PASS")
        self.assertEqual([field["name"] for field in closed["fields"]], ["email"])
        self.assertNotIn("PRIVATE", json.dumps(closed))

    def test_malformed_raw_text_end_tags_never_leak_applicant_values(self):
        raw_tags = (
            "textarea", "title", "xmp", "iframe", "noembed", "noframes",
            "style", "script", "noscript", "template",
        )
        malformed = (
            ("space", "</ {tag}>"),
            ("vt", "</{tag}\x0b>"),
            ("nul", "</{tag}\x00>"),
            ("attr", '</{tag} attr=">">'),
        )
        for tag in raw_tags:
            for variant, template in malformed:
                markup = (
                    f'<form><{tag} name="cover">PRIVATE_ANSWER '
                    f'{template.format(tag=tag)}'
                    f'<input id="PRIVATE_ID" name="PRIVATE_NAME"></{tag}>'
                    '<input id="email" name="email" type="email"></form>'
                )
                with self.subTest(tag=tag, variant=variant):
                    result = analyze_lever_markup(markup)
                    serialized = json.dumps(result)
                    for secret in (
                        "PRIVATE_ANSWER", "PRIVATE_ID", "PRIVATE_NAME",
                    ):
                        self.assertNotIn(secret, serialized)
                    if tag in {"noscript", "template"} or variant == "attr":
                        self.assertEqual(result["status"], "UNKNOWN")
                        self.assertEqual(result["reason"], "MARKUP_PARSE_FAILED")
                        self.assertEqual(result["fields"], [])
                    elif tag == "textarea":
                        self.assertEqual(result["status"], "PASS")
                        self.assertEqual(
                            [field["name"] for field in result["fields"]],
                            ["cover", "email"],
                        )
                    else:
                        self.assertEqual(result["status"], "PASS")
                        self.assertEqual(
                            [field["name"] for field in result["fields"]],
                            ["email"],
                        )

    def test_malformed_comments_and_nested_ignored_elements_fail_closed(self):
        cases = (
            '<form><!-- -- ><input id="PRIVATE_ID" name="PRIVATE_NAME">-->'
            '<input id="email" name="email" type="email"></form>',
            '<form><!-- unclosed <input id="PRIVATE_ID" name="PRIVATE_NAME">',
            '<form><template><template></template><input id="PRIVATE_ID" '
            'name="PRIVATE_NAME"></template>'
            '<input id="email" name="email" type="email"></form>',
            '<form><noscript><noscript></noscript><input id="PRIVATE_ID" '
            'name="PRIVATE_NAME"></noscript>'
            '<input id="email" name="email" type="email"></form>',
            '<form><script><!-- escaped <input id="PRIVATE_ID" '
            'name="PRIVATE_NAME"> --></script>'
            '<input id="email" name="email" type="email"></form>',
        )
        for markup in cases:
            with self.subTest(markup=markup[:40]):
                result = analyze_lever_markup(markup)
                self.assertEqual(result["status"], "UNKNOWN")
                self.assertEqual(result["reason"], "MARKUP_PARSE_FAILED")
                self.assertEqual(result["fields"], [])
                self.assertNotIn("PRIVATE", json.dumps(result))

        simple = analyze_lever_markup(
            '<form><!-- simple note --><input id="email" name="email" '
            'type="email"></form>'
        )
        self.assertEqual(simple["status"], "PASS")
        self.assertEqual([field["name"] for field in simple["fields"]], ["email"])

    def test_markup_sensitive_labels_are_classified_without_answer_text(self):
        result = analyze_lever_markup(
            '<form><label for="ssn">Social Security number</label>'
            '<input id="ssn" value="PRIVATE_SSN"></form>'
        )

        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["fields"][0]["sensitivity"], "SENSITIVE")
        self.assertNotIn("PRIVATE_SSN", json.dumps(result))

    def test_invalid_or_over_limit_sources_fail_closed(self):
        from services.applications.adapters.lever_markup import MAX_MARKUP_LENGTH

        self.assertEqual(analyze_lever_markup(object())["status"], "UNKNOWN")
        over_limit = analyze_lever_markup("x" * (MAX_MARKUP_LENGTH + 1))
        self.assertEqual(over_limit["status"], "UNKNOWN")
        self.assertEqual(over_limit["fields"], [])
        too_many_controls = analyze_lever_markup([
            {"tag": "input", "name": f"field-{index}"} for index in range(101)
        ])
        self.assertEqual(too_many_controls["status"], "UNKNOWN")
        self.assertEqual(too_many_controls["fields"], [])

    def test_challenge_or_unrepresented_interactive_controls_fail_closed(self):
        challenge = analyze_lever_markup(
            '<form><div class="cf-turnstile">PRIVATE_CHALLENGE</div>'
            '<input id="email" name="email"></form>'
        )
        widget = analyze_lever_markup(
            '<form><input id="email" name="email">'
            '<div role="combobox" aria-label="Private preference"></div></form>'
        )
        editable = analyze_lever_markup(
            '<form><input id="email" name="email">'
            '<div contenteditable aria-label="Private response"></div></form>'
        )
        duplicate_attribute = analyze_lever_markup(
            '<form><input id="email" id="other" name="email"></form>'
        )

        self.assertEqual(challenge["status"], "UNKNOWN")
        self.assertEqual(challenge["reason"], "CHALLENGE_PROTECTED")
        self.assertEqual(widget["status"], "UNKNOWN")
        self.assertEqual(widget["reason"], "UNSUPPORTED_INTERACTIVE_CONTROL")
        self.assertEqual(editable["reason"], "UNSUPPORTED_INTERACTIVE_CONTROL")
        self.assertEqual(duplicate_attribute["status"], "UNKNOWN")
        self.assertNotIn("PRIVATE_CHALLENGE", json.dumps(challenge))
        self.assertNotIn("Private preference", json.dumps(widget))

    def test_markup_requires_exactly_one_form(self):
        self.assertEqual(analyze_lever_markup(
            '<input id="email" name="email">',
        )["reason"], "NO_FORM")
        multiple = analyze_lever_markup(
            '<form><input id="email" name="email"></form>'
            '<form><input id="newsletter" name="email"></form>',
        )
        self.assertEqual(multiple["status"], "UNKNOWN")
        self.assertEqual(multiple["reason"], "AMBIGUOUS_FORM")
        self.assertEqual(multiple["fields"], [])
        outside = analyze_lever_markup(
            '<form><input id="email" name="email"></form>'
            '<input id="newsletter" name="newsletter_email">',
        )
        self.assertEqual(outside["status"], "UNKNOWN")
        self.assertEqual(outside["reason"], "AMBIGUOUS_FORM")


if __name__ == "__main__":
    unittest.main()
