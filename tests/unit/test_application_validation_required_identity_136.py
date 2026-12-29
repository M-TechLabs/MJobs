"""Issue #136 / MJ-REQ-135 bounded synthetic required-field and identity witnesses.

These pure unit witnesses exercise the existing preflight and mock-adapter
validation paths with synthetic in-memory data only.  They prove that missing
required profile/document/answer/context mappings fail closed, that review and
confirmation payloads require every expected field, and that the pre-click
identity/contact readback accepts only the exact prepared snapshot.  No browser,
database, network, provider, or real submission path is exercised.
"""
from __future__ import annotations

import hashlib
import re
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode

from services.applications import mock_adapter
from services.applications.preflight import build_preflight_result
from tests.answer_review_fixtures import build_preflight_reviews


APPLICATION_ID = "synthetic-application-136"
ROUTE = {
    "id": "synthetic-route-136",
    "provider": "mock-ats",
    "tenant": "example",
    "requisition": "B",
    "url": "http://127.0.0.1:1/ats/apply/B",
}
PROFILE = {
    "id": "fixture",
    "version": 7,
    "name": "Synthetic Applicant",
    "email": "synthetic@example.invalid",
    "facts": [],
    "answers": [
        {
            "id": "country",
            "question": "Country",
            "text": "United States",
            "source": "Synthetic fixture",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        },
        {
            "id": "fixture_question",
            "question": "Approved fixture answer",
            "text": "Controlled synthetic answer.",
            "source": "Synthetic fixture",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        },
    ],
}
QUESTIONNAIRE = {
    "provider": "mock-ats",
    "tenant": "example",
    "requisition": "B",
    "revision": 1,
    "questions": [
        {
            "id": "name",
            "label": "Name",
            "required": True,
            "requirements": {"profile_paths": ["name"]},
        },
        {
            "id": "email",
            "label": "Email",
            "required": True,
            "requirements": {"profile_paths": ["email"]},
        },
        {
            "id": "resume",
            "label": "Resume",
            "required": True,
            "requirements": {"document_kinds": ["resume"]},
        },
        {
            "id": "cover-letter",
            "label": "Cover letter",
            "required": True,
            "requirements": {"document_kinds": ["cover-letter"]},
        },
        {
            "id": "country",
            "label": "Country",
            "required": True,
            "requirements": {"answer_ids": ["country"]},
        },
        {
            "id": "fixture_question",
            "label": "Approved fixture answer",
            "required": True,
            "requirements": {"answer_ids": ["fixture_question"]},
        },
        {
            "id": "application-id",
            "label": "Application ID",
            "required": True,
            "requirements": {"application_context": ["application_id"]},
        },
        {
            "id": "optional-note",
            "label": "Optional note",
            "required": False,
            "requirements": {"answer_ids": ["not-saved"]},
        },
    ],
}
REQUIRED_ANSWERS = {"country", "fixture_question"}


def _preflight(profile, questionnaire, *, document_kinds, application_id=APPLICATION_ID):
    reviewed = build_preflight_reviews(
        profile,
        application_id or "synthetic-application-136",
        ROUTE,
        questionnaire,
        question_ids=REQUIRED_ANSWERS,
    )
    return build_preflight_result(
        profile,
        ROUTE,
        questionnaire,
        document_kinds,
        application_id=application_id,
        reviewed_answers=reviewed,
    )


def _multipart_body(parts, boundary="synthetic-136-boundary"):
    chunks = []
    for name, value in parts:
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        if isinstance(value, tuple):
            filename, content = value
            chunks.append(
                f'Content-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\n'.encode("ascii")
            )
            chunks.append(b"Content-Type: application/pdf\r\n\r\n")
            chunks.append(content + b"\r\n")
        else:
            chunks.append(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(
                    "ascii"
                )
            )
            chunks.append(value.encode("utf-8") + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks)


def _multipart_request(fields):
    body = _multipart_body(fields)
    return SimpleNamespace(
        headers={
            "content-type": "multipart/form-data; boundary=synthetic-136-boundary"
        },
        post_data_buffer=body,
    )


def _form_request(fields):
    return SimpleNamespace(
        headers={"content-type": "application/x-www-form-urlencoded"},
        post_data_buffer=urlencode(fields).encode("utf-8"),
    )


def _snapshot(content, kind):
    return SimpleNamespace(
        content=content,
        sha256=hashlib.sha256(content).hexdigest(),
    )


class _SyntheticLocator:
    def __init__(self, field_name, values, fail_field):
        self._field_name = field_name
        self._values = values
        self._fail_field = fail_field

    def count(self):
        return 1 if self._field_name is not None else 0

    def evaluate(self, _script):
        if self._field_name is None:
            return None
        return {
            "tag": "input",
            "input_type": "email" if self._field_name == "email" else "text",
            "name": self._field_name,
            "id": None,
            "visible": True,
        }

    def input_value(self):
        if self._field_name == self._fail_field:
            raise RuntimeError("synthetic readback failure")
        return self._values.get(self._field_name)


class _SyntheticPage:
    def __init__(self, values, *, fail_field=None):
        self._values = values
        self._fail_field = fail_field

    def locator(self, selector):
        match = re.fullmatch(r'form \[name="([a-z-]+)"\]', selector)
        return _SyntheticLocator(
            match.group(1) if match else None,
            self._values,
            self._fail_field,
        )


MATCHED_CONTROLS = {
    "name": {
        "control_id": "name-control",
        "tag": "input",
        "input_type": "text",
        "name": "name",
        "control_index": 0,
    },
    "email": {
        "control_id": "email-control",
        "tag": "input",
        "input_type": "email",
        "name": "email",
        "control_index": 1,
    },
}


class ApplicationValidationRequiredIdentity136Tests(unittest.TestCase):
    def test_synthetic_required_field_preflight_passes_and_each_missing_gate_fails(self):
        baseline = _preflight(
            PROFILE,
            QUESTIONNAIRE,
            document_kinds={"resume", "cover-letter"},
        )
        self.assertEqual(baseline["result"], "PASS")
        self.assertEqual(baseline["missing"], [])
        self.assertEqual(
            {row["question_id"] for row in baseline["mappings"]},
            {
                "name",
                "email",
                "resume",
                "cover-letter",
                "country",
                "fixture_question",
                "application-id",
                "optional-note",
            },
        )
        self.assertNotIn("Controlled synthetic answer.", str(baseline))

        profile_without_name = {
            key: value for key, value in PROFILE.items() if key != "name"
        }
        blank_email_profile = dict(PROFILE, email="   ")
        question_without_mapping = {
            **QUESTIONNAIRE,
            "questions": [
                *QUESTIONNAIRE["questions"],
                {
                    "id": "unmapped-required",
                    "label": "Unmapped required question",
                    "required": True,
                    "requirements": {},
                },
            ],
        }
        profile_without_country = dict(
            PROFILE,
            answers=[
                answer for answer in PROFILE["answers"]
                if answer["id"] != "country"
            ],
        )
        cases = {
            "missing_profile_name": (
                _preflight(
                    profile_without_name,
                    QUESTIONNAIRE,
                    document_kinds={"resume", "cover-letter"},
                ),
                "FAIL",
                "name",
                {"profile_paths": ["name"]},
            ),
            "blank_profile_email": (
                _preflight(
                    blank_email_profile,
                    QUESTIONNAIRE,
                    document_kinds={"resume", "cover-letter"},
                ),
                "FAIL",
                "email",
                {"profile_paths": ["email"]},
            ),
            "missing_resume_document": (
                _preflight(
                    PROFILE,
                    QUESTIONNAIRE,
                    document_kinds={"cover-letter"},
                ),
                "FAIL",
                "resume",
                {"document_kinds": ["resume"]},
            ),
            "missing_cover_letter_document": (
                _preflight(
                    PROFILE,
                    QUESTIONNAIRE,
                    document_kinds={"resume"},
                ),
                "FAIL",
                "cover-letter",
                {"document_kinds": ["cover-letter"]},
            ),
            "missing_approved_answer": (
                _preflight(
                    profile_without_country,
                    QUESTIONNAIRE,
                    document_kinds={"resume", "cover-letter"},
                ),
                "FAIL",
                "country",
                {"answer_ids": ["country"]},
            ),
            "missing_application_id": (
                _preflight(
                    PROFILE,
                    QUESTIONNAIRE,
                    document_kinds={"resume", "cover-letter"},
                    application_id=None,
                ),
                "FAIL",
                "application-id",
                {"application_context": ["application_id"]},
            ),
            "missing_required_question_mapping": (
                _preflight(
                    PROFILE,
                    question_without_mapping,
                    document_kinds={"resume", "cover-letter"},
                ),
                "UNKNOWN",
                None,
                {},
            ),
        }
        for name, (result, expected_result, expected_missing_id, expected_detail) in cases.items():
            with self.subTest(name=name):
                self.assertEqual(result["result"], expected_result, result)
                self.assertNotIn("Controlled synthetic answer.", str(result))
                if expected_missing_id is not None:
                    self.assertTrue(result["missing"], result)
                    entry = result["missing"][0]
                    self.assertEqual(entry["question_id"], expected_missing_id)
                    for key, value in expected_detail.items():
                        self.assertEqual(entry[key], value)
                elif expected_result == "UNKNOWN":
                    self.assertEqual(result["reason"], "UNMAPPED_REQUIRED_QUESTION")
                    self.assertEqual(result["missing"], [])

    def test_synthetic_review_and_submit_payloads_require_every_expected_field(self):
        resume_content = b"%PDF-1.4\n% synthetic resume 136\n"
        cover_content = b"%PDF-1.4\n% synthetic cover letter 136\n"
        snapshots = {
            "resume": _snapshot(resume_content, "resume"),
            "cover-letter": _snapshot(cover_content, "cover-letter"),
        }
        answer = {
            "country": "United States",
            "remote": "yes",
            "fixture_question": "Controlled synthetic answer.",
        }
        complete_review = [
            ("name", PROFILE["name"]),
            ("email", PROFILE["email"]),
            ("country", answer["country"]),
            ("remote", answer["remote"]),
            ("reviewed", "on"),
            ("resume", ("resume.pdf", resume_content)),
            ("cover", ("cover-letter.pdf", cover_content)),
        ]
        self.assertTrue(
            mock_adapter._review_payload_matches(
                _multipart_request(complete_review),
                PROFILE,
                answer,
                snapshots,
            )
        )
        for index, (field_name, _value) in enumerate(complete_review):
            with self.subTest(review_missing=field_name):
                mutated = complete_review[:index] + complete_review[index + 1:]
                self.assertFalse(
                    mock_adapter._review_payload_matches(
                        _multipart_request(mutated),
                        PROFILE,
                        answer,
                        snapshots,
                    )
                )
        review_mutations = {
            "identity_name": [
                (name, "Other Applicant" if name == "name" else value)
                for name, value in complete_review
            ],
            "contact_email": [
                (name, "other@example.invalid" if name == "email" else value)
                for name, value in complete_review
            ],
            "answer_country": [
                (name, "Canada" if name == "country" else value)
                for name, value in complete_review
            ],
            "answer_remote": [
                (name, "no" if name == "remote" else value)
                for name, value in complete_review
            ],
            "reviewed_empty": [
                (name, "" if name == "reviewed" else value)
                for name, value in complete_review
            ],
            "tampered_resume": [
                (
                    name,
                    ("resume.pdf", resume_content + b"tampered")
                    if name == "resume" else value,
                )
                for name, value in complete_review
            ],
            "tampered_cover_letter": [
                (
                    name,
                    ("cover-letter.pdf", cover_content + b"tampered")
                    if name == "cover" else value,
                )
                for name, value in complete_review
            ],
            "duplicate_name": [
                *complete_review,
                ("name", "Other Applicant"),
            ],
        }
        for name, fields in review_mutations.items():
            with self.subTest(review_mutation=name):
                self.assertFalse(
                    mock_adapter._review_payload_matches(
                        _multipart_request(fields), PROFILE, answer, snapshots
                    )
                )
        self.assertFalse(
            mock_adapter._review_payload_matches(
                SimpleNamespace(
                    headers={"content-type": "application/json"},
                    post_data_buffer=b"{}",
                ),
                PROFILE,
                answer,
                snapshots,
            )
        )

        complete_submit = {
            "application_id": APPLICATION_ID,
            "answer": answer["fixture_question"],
            "confirmed": "on",
        }
        self.assertTrue(
            mock_adapter._submit_payload_matches(
                _form_request(complete_submit), APPLICATION_ID, answer
            )
        )
        for field_name in ("application_id", "answer", "confirmed"):
            with self.subTest(submit_missing=field_name):
                mutated = {
                    key: value for key, value in complete_submit.items()
                    if key != field_name
                }
                self.assertFalse(
                    mock_adapter._submit_payload_matches(
                        _form_request(mutated), APPLICATION_ID, answer
                    )
                )
        submit_mutations = {
            "application_id": {**complete_submit, "application_id": "other-app-136"},
            "answer": {**complete_submit, "answer": "Tampered answer"},
            "confirmed_empty": {**complete_submit, "confirmed": ""},
            "unexpected_field": {**complete_submit, "extra": "value"},
        }
        for name, fields in submit_mutations.items():
            with self.subTest(submit_mutation=name):
                self.assertFalse(
                    mock_adapter._submit_payload_matches(
                        _form_request(fields), APPLICATION_ID, answer
                    )
                )
        self.assertFalse(
            mock_adapter._submit_payload_matches(
                _form_request([("application_id", APPLICATION_ID),
                               ("application_id", APPLICATION_ID),
                               ("answer", answer["fixture_question"]),
                               ("confirmed", "on")]),
                APPLICATION_ID,
                answer,
            )
        )
        self.assertFalse(
            mock_adapter._submit_payload_matches(
                SimpleNamespace(
                    headers={"content-type": "text/plain"},
                    post_data_buffer=b"application_id=x",
                ),
                APPLICATION_ID,
                answer,
            )
        )

    def test_synthetic_identity_readback_requires_exact_prepared_snapshot(self):
        exact = {
            "name": PROFILE["name"],
            "email": PROFILE["email"],
        }
        self.assertTrue(
            mock_adapter._prepared_identity_matches(
                _SyntheticPage(exact), PROFILE, MATCHED_CONTROLS
            )
        )
        mutated_values = {
            "name_changed": {"name": "Other Applicant", "email": PROFILE["email"]},
            "email_changed": {"name": PROFILE["name"], "email": "other@example.invalid"},
            "case_changed": {
                "name": PROFILE["name"].upper(),
                "email": PROFILE["email"],
            },
            "missing_rendered_name": {"email": PROFILE["email"]},
        }
        for name, values in mutated_values.items():
            with self.subTest(readback_mutation=name):
                self.assertFalse(
                    mock_adapter._prepared_identity_matches(
                        _SyntheticPage(values), PROFILE, MATCHED_CONTROLS
                    )
                )
        for name, profile in {
            "missing_name": {key: value for key, value in PROFILE.items()
                             if key != "name"},
            "missing_email": {key: value for key, value in PROFILE.items()
                              if key != "email"},
            "non_string_name": {**PROFILE, "name": None},
        }.items():
            with self.subTest(profile_mutation=name):
                self.assertFalse(
                    mock_adapter._prepared_identity_matches(
                        _SyntheticPage(exact), profile, MATCHED_CONTROLS
                    )
                )
        self.assertFalse(
            mock_adapter._prepared_identity_matches(
                _SyntheticPage(exact, fail_field="name"),
                PROFILE,
                MATCHED_CONTROLS,
            )
        )
        self.assertFalse(
            mock_adapter._prepared_identity_matches(
                _SyntheticPage(exact),
                PROFILE,
                {"name": MATCHED_CONTROLS["name"]},
            )
        )


if __name__ == "__main__":
    unittest.main()
