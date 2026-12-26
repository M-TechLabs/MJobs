import hashlib
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode

import httpx

from services.applications.mock_adapter import _review_payload_matches, _submit_payload_matches
from services.applications.upload_integrity import snapshot_bytes

from services.applications.mock_answer_bindings import (
    bind_mock_answer_slots,
    preflight_profile_answers,
)


def answer(answer_id, question="Country", **overrides):
    return {
        "id": answer_id,
        "question": question,
        "text": "United States",
        "source": "Reviewed local fixture",
        "verified": True,
        "user_approved": True,
        "confidence": 90,
        **overrides,
    }


class MockAnswerBindingTests(unittest.TestCase):
    def test_random_id_cannot_bind_even_one_exact_known_question(self):
        result = bind_mock_answer_slots([answer("ui-random-country-id")])

        self.assertEqual(result, {})

    def test_legacy_fixed_id_without_question_is_held(self):
        self.assertEqual(bind_mock_answer_slots([answer("country", question=None)]), {})

    def test_legacy_fixed_id_with_wrong_question_is_not_a_fallback(self):
        candidate = answer("country", question="What is your preferred shift?")
        result = bind_mock_answer_slots([candidate])

        self.assertNotIn("country", result)
        preflight = preflight_profile_answers({"answers": [candidate]}, result)
        self.assertEqual(preflight["answers"], [])

    def test_duplicate_exact_candidates_are_ambiguous(self):
        result = bind_mock_answer_slots([
            answer("country", question="Country"), answer("ui-country-2"),
        ])

        self.assertNotIn("country", result)

    def test_ids_reused_across_different_slots_are_rejected(self):
        result = bind_mock_answer_slots([
            answer("remote", question="Country"),
            answer("remote", question="Phone", text="2025550123"),
        ])

        self.assertEqual(result, {})

    def test_unapproved_unverified_missing_provenance_or_answer_is_rejected(self):
        cases = (
            {"user_approved": False},
            {"verified": False},
            {"source": ""},
            {"text": "  "},
        )
        for change in cases:
            with self.subTest(change=change):
                self.assertNotIn("country", bind_mock_answer_slots([answer("random", **change)]))

    def test_confidence_below_80_and_nonfinite_confidence_are_rejected(self):
        for confidence in (79, float("nan"), float("inf")):
            with self.subTest(confidence=confidence):
                self.assertNotIn("country", bind_mock_answer_slots([
                    answer("random", confidence=confidence),
                ]))

    def test_confidence_at_80_is_still_held(self):
        self.assertNotIn("country", bind_mock_answer_slots([
            answer("random", confidence=80),
        ]))

    def test_answer_id_must_fit_preflight_identifier_contract(self):
        self.assertNotIn("country", bind_mock_answer_slots([
            answer("bad answer id"),
        ]))

    def test_exact_and_near_matches_are_both_held(self):
        exact = bind_mock_answer_slots([answer("exact", question=" COUNTRY! ")])
        near = bind_mock_answer_slots([answer("near", question="Country preference")])

        self.assertNotIn("country", exact)
        self.assertNotIn("country", near)

    def test_sensitive_and_legal_questions_do_not_bind_to_any_mock_slot(self):
        for question in (
            "What is your gender?",
            "Are you eligible to work?",
            "Do you have a disability?",
        ):
            with self.subTest(question=question):
                self.assertEqual(bind_mock_answer_slots([
                    answer("random-sensitive", question=question),
                ]), {})


class OutgoingAnswerBindingTests(unittest.TestCase):
    def setUp(self):
        self.approved = {"name": "One Use", "email": "once@example.test", "remote": "2025550123",
                         "country": "United States", "fixture_question": "second@example.test"}
        self.text = [(key, (None, value)) for key, value in self.approved.items()
                     if key != "fixture_question"] + [("reviewed", (None, "on"))]
        self.snapshots = {kind: self.snapshot(kind, kind + ".pdf", b"%PDF-" + kind.encode())
                          for kind in ("resume", "cover-letter")}
        self.files = [("resume", self.file(self.snapshots["resume"])),
                      ("cover", self.file(self.snapshots["cover-letter"]))]

    @staticmethod
    def snapshot(kind, filename, content):
        return snapshot_bytes(kind, filename, filename, "application/pdf", content,
                              hashlib.sha256(content).hexdigest())

    @staticmethod
    def file(snapshot):
        return snapshot.filename, snapshot.content, snapshot.media_type

    def matches(self, parts, supporting=(), answer=None):
        encoded = httpx.Request("POST", "http://127.0.0.1/", files=parts)
        request = SimpleNamespace(headers=encoded.headers, post_data_buffer=encoded.read())
        return _review_payload_matches(request, self.approved if answer is None else answer,
                                       self.snapshots, supporting)

    def test_review_requires_exact_authorized_fields_once(self):
        parts = self.text + self.files
        self.assertTrue(self.matches(parts))
        for key, value in parts:
            with self.subTest(key=key):
                remaining = [part for part in parts if part[0] != key]
                self.assertFalse(self.matches(remaining))
                self.assertFalse(self.matches(parts + [(key, value)]))
                self.assertFalse(self.matches(remaining + [(key, (None, "changed"))]))
        for extra in ("sponsorship", "fixture_question", "confirmed", "optional", "Country"):
            with self.subTest(extra=extra):
                self.assertFalse(self.matches(parts + [(extra, (None, "yes"))]))
        reduced = {key: value for key, value in self.approved.items() if key != "country"}
        self.assertTrue(self.matches([part for part in parts if part[0] != "country"], answer=reduced))
        self.assertFalse(self.matches(parts, answer=reduced))

    def test_ambiguous_multipart_names_are_refused(self):
        encoded = httpx.Request("POST", "http://127.0.0.1/", files=self.text + self.files)
        original = encoded.read()
        for disposition in (b'name="name"; name="sponsorship"',
                            b'name="name"\r\nContent-Disposition: form-data; name="sponsorship"'):
            with self.subTest(disposition=disposition):
                body = original.replace(b'name="name"', disposition, 1)
                self.assertNotEqual(body, original)
                request = SimpleNamespace(headers=encoded.headers, post_data_buffer=body)
                self.assertFalse(_review_payload_matches(request, self.approved, self.snapshots))

    def test_review_uploads_match_only_current_file_snapshots(self):
        supporting = [self.snapshot("supporting-document", name + ".pdf", b"%PDF-" + name.encode())
                      for name in ("one", "two")]
        attachments = [("supporting", self.file(item)) for item in supporting]
        parts = self.text + self.files
        self.assertTrue(self.matches(parts + attachments, supporting))
        self.assertFalse(self.matches(parts + attachments))
        self.assertFalse(self.matches(parts + attachments[:1], supporting))
        self.assertFalse(self.matches(parts + attachments[::-1], supporting))
        self.assertFalse(self.matches(parts + attachments + attachments, supporting))
        for key, (filename, content, media_type) in self.files + attachments[:1]:
            for replacement in (("changed.pdf", content, media_type),
                                (filename, content, "text/plain"),
                                (filename, b"X" + content[1:], media_type)):
                with self.subTest(key=key, change=replacement[0]):
                    changed = [(field, replacement if field == key and value[0] == filename else value)
                               for field, value in parts + attachments]
                    self.assertFalse(self.matches(changed, supporting))

    def test_submit_requires_exact_current_confirmation_once(self):
        parts = [("application_id", "app"), ("answer", self.approved["fixture_question"]),
                 ("confirmed", "on")]

        def matches(fields):
            request = SimpleNamespace(
                headers={"content-type": "application/x-www-form-urlencoded"},
                post_data_buffer=urlencode(fields).encode(),
            )
            return _submit_payload_matches(request, "app", self.approved)

        self.assertTrue(matches(parts))
        self.assertFalse(matches(parts + [("sponsorship", "yes")]))
        for key, value in parts:
            with self.subTest(key=key):
                remaining = [part for part in parts if part[0] != key]
                self.assertFalse(matches(remaining))
                self.assertFalse(matches(parts + [(key, value)]))
                self.assertFalse(matches(remaining + [(key, "changed")]))


if __name__ == "__main__":
    unittest.main()
