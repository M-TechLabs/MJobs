"""Deterministic contract tests for the Greenhouse adapter (MJ-REQ-122.A01 / #346).

These tests cover only local allowlisted route shapes, supplied synthetic
markup, an in-process synthetic DOM facade, and loopback fixture document
selection. No test launches a browser process, opens a network connection,
reads a public ATS page, fills a form, submits an application, or confirms one.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
from pathlib import Path
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter
from services.applications.form_review_providers import analyze_application_form
from services.applications.provider_registry import (
    capabilities,
    get_provider,
    normalize_route,
)
from services.applications.upload_integrity import snapshot_bytes
from services.ats_detection.detector import detect_ats
from workers.operations import OperationCancelled


FIXTURE_DIR = Path(__file__).parents[1] / "fixtures" / "adapter_346" / "greenhouse"
EXPECTED = json.loads(
    (FIXTURE_DIR / "expected_reports.json").read_text(encoding="utf-8")
)
ROUTE = EXPECTED["fixture_route"]
EXPECTED_CAPABILITIES = {
    "route_normalization": True,
    "form_metadata_extraction": True,
    "human_review_for_uncertainty": True,
    "mock_fixture_upload": True,
    "document_upload": False,
    "live_form_interaction": False,
    "submission": False,
}
PRIVATE_MARKERS = (
    "PRIVATE_EMAIL_MJ_REQ_122_A01",
    "PRIVATE_NAME_MJ_REQ_122_A01",
    "PRIVATE_PHONE_MJ_REQ_122_A01",
    "PRIVATE_ANSWER_MJ_REQ_122_A01",
    "PRIVATE_PASSWORD_MJ_REQ_122_A01",
    "PRIVATE_SSN_MJ_REQ_122_A01",
    "PRIVATE_SITEKEY_MJ_REQ_122_A01",
    "Why do you want to work here?",
)
RESUME_BYTES = b"%PDF-1.4\nsynthetic Greenhouse resume MJ-REQ-122.A01\n"
LETTER_BYTES = b"%PDF-1.4\nsynthetic Greenhouse cover letter MJ-REQ-122.A01\n"


def offline_sentinels():
    return (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    )


def control(name: str, input_type: str = "text", *, tag: str = "input",
            aria_label: str | None = None) -> dict:
    return {
        "tag": tag,
        "labels": [],
        "name": name,
        "id": name,
        "placeholder": None,
        "aria_label": aria_label,
        "input_type": input_type if tag == "input" else None,
        "nearby_text": None,
        "section_heading": None,
        "fieldset_legend": None,
        "unsafe_text_context": False,
        "options": [],
    }


def document_controls() -> list[dict]:
    return [
        control("email", "email", aria_label="Email"),
        control("resume", "file", aria_label="Resume"),
        control("cover_letter", "file", aria_label="Cover letter"),
    ]


class _FakeLocator:
    def __init__(self, page: "_FakePage", selector: str, *, file_index: int | None = None):
        self._page = page
        self._selector = selector
        self._file_index = file_index

    @property
    def first(self):
        return self

    def locator(self, selector: str) -> "_FakeLocator":
        return _FakeLocator(self._page, selector)

    def nth(self, index: int) -> "_FakeLocator":
        return _FakeLocator(self._page, 'input[type="file"]', file_index=index)

    def count(self) -> int:
        self._page.reads.append(("count", self._selector))
        if self._selector == "form":
            return self._page.form_count
        if self._selector == 'input[type="file"]':
            return len(self._page.file_input_indices())
        return 0

    def evaluate(self, script: str, *args, **kwargs):
        page = self._page
        if "willValidate" in script:
            page.reads.append(("evaluate", "validity"))
            return copy.deepcopy(page.validity)
        if "readAsDataURL" in script:
            page.reads.append(("evaluate", "file_readback"))
            return page.readback(self._file_index)
        page.reads.append(("evaluate", "metadata"))
        return copy.deepcopy(page.controls)

    def set_input_files(self, files, **kwargs):
        self._page.reads.append(("set_input_files", self._file_index))
        self._page.selected[self._file_index] = copy.deepcopy(files)

    def _forbidden(self, *args, **kwargs):
        raise AssertionError("adapter attempted a form interaction")

    fill = click = check = select_option = press = _forbidden


class _FakePage:
    """Minimal in-process page facade for deterministic DOM-stage contracts."""

    def __init__(self, controls, validity, *, url="http://127.0.0.1:8765/fixture",
                 form_count=1):
        self.url = url
        self.controls = list(controls)
        self.validity = list(validity)
        self.form_count = form_count
        self.reads = []
        self.selected = {}

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    def file_input_indices(self) -> list[int]:
        return [
            index for index, field in enumerate(self.controls)
            if field.get("tag") == "input"
            and (field.get("input_type") or "").casefold() == "file"
        ]

    def readback(self, file_index: int) -> list[dict]:
        rows = []
        for item in self.selected.get(file_index, []):
            content = item["buffer"]
            rows.append({
                "name": item["name"],
                "size": len(content),
                "type": item["mimeType"],
                "content": base64.b64encode(content).decode("ascii"),
            })
        return rows


def document_snapshots() -> list:
    return [
        snapshot_bytes(
            "resume", "resume-346", "resume.pdf", "application/pdf",
            RESUME_BYTES, hashlib.sha256(RESUME_BYTES).hexdigest(),
        ),
        snapshot_bytes(
            "cover-letter", "cover-346", "cover-letter.pdf", "application/pdf",
            LETTER_BYTES, hashlib.sha256(LETTER_BYTES).hexdigest(),
        ),
    ]


class GreenhouseAdapter346ContractTests(unittest.TestCase):
    def setUp(self):
        self.adapter = GreenhouseApplicationAdapter()

    def test_capabilities_are_exact_and_do_not_imply_unsupported_behavior(self):
        declared = self.adapter.capabilities()
        expected = dict(EXPECTED_CAPABILITIES)
        # PR #1838 (MJ-REQ-224) declares these two fixture-only additions on
        # its own branch. Keep the public contract exact while not blocking it.
        for optional in ("mock_fixture_field_fill", "mock_fixture_confirmation"):
            if optional in declared:
                expected[optional] = True
        self.assertEqual(declared, expected)
        self.assertEqual(capabilities("greenhouse"), expected)
        registered = get_provider("greenhouse")
        self.assertIsInstance(registered, GreenhouseApplicationAdapter)
        self.assertEqual(registered.capabilities(), expected)
        self.assertTrue(all(type(value) is bool for value in declared.values()))
        if declared.get("mock_fixture_confirmation"):
            self.assertTrue(callable(
                getattr(self.adapter, "detect_mock_fixture_confirmation", None),
            ))

        for name in ("fill", "set_input_files", "click", "submit", "confirm",
                     "confirmation", "autofill"):
            self.assertFalse(callable(getattr(self.adapter, name, None)), name)
        for name in ("normalize_route", "analyze_page", "validate_page",
                     "requires_human_review", "upload_mock_fixture_documents"):
            self.assertTrue(callable(getattr(self.adapter, name, None)), name)

    def test_route_normalization_is_canonical_and_fails_closed(self):
        normalized = self.adapter.normalize_route({
            "provider": "GREENHOUSE",
            "url": "https://job-boards.greenhouse.io/Example/jobs/1234?utm_source=fixture",
        })
        self.assertEqual(normalized, {
            "provider": "greenhouse",
            "tenant": "example",
            "requisition": "1234",
            "url": ROUTE,
        })
        self.assertEqual(self.adapter.normalize_route({
            "provider": "greenhouse",
            "url": "https://boards.greenhouse.io/example/jobs/1234",
            "tenant": "Example",
            "requisition": "1234",
        }), normalized)
        self.assertEqual(
            normalize_route("greenhouse", {
                "provider": "greenhouse", "url": ROUTE,
            }),
            normalized,
        )

        invalid_routes = (
            None,
            {"provider": "lever", "url": ROUTE},
            {"provider": "greenhouse", "url": "http://boards.greenhouse.io/example/jobs/1234"},
            {"provider": "greenhouse",
             "url": "https://boards.greenhouse.io.attacker.test/example/jobs/1234"},
            {"provider": "greenhouse", "url": "https://boards.greenhouse.io/example/jobs/1234/extra"},
            {"provider": "greenhouse", "url": "https://boards.greenhouse.io/example/jobs/not-a-requisition"},
            {"provider": "greenhouse", "url": "https://user@boards.greenhouse.io/example/jobs/1234"},
            {"provider": "greenhouse", "url": "https://boards.greenhouse.io:8443/example/jobs/1234"},
            {"provider": "greenhouse", "url": "https://boards.greenhouse.io/example/jobs/1234 "},
            {"provider": "greenhouse", "url": "https://boards.greenhouse.io/example/jobs/1234\n"},
            {"provider": "greenhouse", "url": "https://boards.greenhouse.io/example/jobs/1234\\evil"},
            {"provider": "greenhouse", "url": "https://boards.greenhouse.io/example/jobs/1234",
             "tenant": "other"},
            {"provider": "greenhouse", "url": "https://boards.greenhouse.io/example/jobs/1234",
             "requisition": "9999"},
            {"provider": "greenhouse", "url": "https://boards.greenhouse.io/example/jobs/1234",
             "tenant": 123},
            {"provider": "greenhouse", "url": "https://boards.greenhouse.io/example/jobs/1234",
             "requisition": ["1234"]},
            {"provider": "greenhouse", "url": "https://boards.greenhouse.io/example/jobs/"},
            {"provider": "greenhouse", "url": "https://boards.greenhouse.io//jobs/1234"},
            {"provider": "greenhouse", "url": "https://boards.greenhouse.io/example/jobs/1234?" + "a" * 2100},
            {"provider": "greenhouse", "url": None},
            {"provider": None, "url": ROUTE},
        )
        for route in invalid_routes:
            with self.subTest(route=route):
                self.assertIsNone(self.adapter.normalize_route(route))
        self.assertIsNone(normalize_route("lever", {"provider": "lever", "url": ROUTE}))

        network, sockets, browser = offline_sentinels()
        with network, sockets, browser:
            self.assertEqual(analyze_application_form(
                "greenhouse", "<form><input name='email'></form>",
                route_url="https://boards.greenhouse.io.attacker.test/example/jobs/1234",
            ), {
                "status": "REVIEW_REQUIRED",
                "reason": "ROUTE_UNSUPPORTED",
                "fields": [],
            })
            detected = detect_ats(ROUTE)
            self.assertEqual(detected.status, "MATCH")
            self.assertEqual(detected.provider, "greenhouse")
            self.assertFalse(detected.application_supported)
            lookalike = detect_ats("https://boards.greenhouse.io.attacker.test/example/jobs/1234")
            self.assertEqual(lookalike.status, "NO_MATCH")
            self.assertIsNone(lookalike.provider)

    def test_fixtures_are_deterministic_exact_and_value_free(self):
        expected = EXPECTED["reports"]
        fixtures = {path.name: path for path in FIXTURE_DIR.glob("*.html")}
        self.assertEqual(set(expected), set(fixtures))

        for name in sorted(fixtures):
            markup = fixtures[name].read_text(encoding="utf-8")
            first, second, browser = offline_sentinels()
            with first, second, browser:
                report = analyze_application_form("greenhouse", markup, route_url=ROUTE)
                repeat = analyze_application_form("greenhouse", markup, route_url=ROUTE)
                from_bytes = analyze_application_form(
                    "greenhouse", markup.encode("utf-8"), route_url=ROUTE,
                )
            with self.subTest(fixture=name):
                self.assertEqual(report, expected[name])
                self.assertEqual(repeat, expected[name])
                self.assertEqual(from_bytes, expected[name])
                self.assertEqual(set(report), {"status", "reason", "fields"})
                self.assertIn(report["status"], {"ANALYZED", "REVIEW_REQUIRED"})
                self.assertIsInstance(report["fields"], list)
                serialized = json.dumps(report, sort_keys=True)
                for marker in PRIVATE_MARKERS:
                    self.assertNotIn(marker, serialized)
                self.assertNotIn("submission", serialized)
                self.assertNotIn("confirmation", serialized)
                for field in report["fields"]:
                    self.assertEqual(set(field), {
                        "id", "name", "type", "required", "review_reason",
                    })
                    self.assertIs(type(field["required"]), bool)
                    self.assertIsInstance(field["type"], str)

    def test_dom_review_validation_and_change_detection_contract(self):
        page = _FakePage(
            [control("email", "email", aria_label="Email")],
            [{"validates": True, "valid": True}],
        )
        analysis = self.adapter.analyze_page(page)
        self.assertEqual(analysis["status"], "PASS")
        self.assertIsNone(analysis["reason"])
        self.assertEqual(
            [field["name"] for field in analysis["fields"]], ["email"],
        )
        self.assertFalse(self.adapter.requires_human_review(analysis))
        self.assertEqual(
            self.adapter.validate_page(page, analysis),
            {"status": "PASS", "reason": None},
        )
        self.assertEqual(
            {mode for mode, _ in page.reads}, {"count", "evaluate"},
        )

        invalid = _FakePage(
            [control("email", "email", aria_label="Email")],
            [{"validates": True, "valid": False}],
        )
        invalid_analysis = self.adapter.analyze_page(invalid)
        self.assertEqual(
            self.adapter.validate_page(invalid, invalid_analysis),
            {"status": "REVIEW_REQUIRED", "reason": "FORM_FIELDS_INVALID"},
        )

        changed = _FakePage(
            [control("email", "email", aria_label="Email")],
            [{"validates": True, "valid": True}],
        )
        previous = self.adapter.analyze_page(changed)
        changed.controls.append(control("full_name", "text", aria_label="Full name"))
        self.assertEqual(
            self.adapter.validate_page(changed, previous),
            {"status": "UNKNOWN", "reason": "FORM_CHANGED"},
        )

        sensitive = _FakePage(
            [
                control("email", "email", aria_label="Email"),
                control("ssn", "text", aria_label="Social security number"),
            ],
            [{"validates": True, "valid": True}, {"validates": True, "valid": True}],
        )
        sensitive_analysis = self.adapter.analyze_page(sensitive)
        self.assertEqual(sensitive_analysis["status"], "PASS")
        self.assertEqual(sensitive_analysis["fields"][1]["sensitivity"], "SENSITIVE")
        self.assertTrue(self.adapter.requires_human_review(sensitive_analysis))
        self.assertEqual(
            self.adapter.validate_page(sensitive, sensitive_analysis),
            {"status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW"},
        )

        self.assertTrue(self.adapter.requires_human_review(None))
        self.assertTrue(self.adapter.requires_human_review(
            {"status": "UNKNOWN", "fields": []},
        ))
        self.assertEqual(
            self.adapter.analyze_page(_FakePage([], [], form_count=0)),
            {"status": "UNKNOWN", "reason": "NO_FORM", "fields": []},
        )

    def test_loopback_upload_selects_exact_bytes_and_never_submits(self):
        for origin in (
            "http://127.0.0.1:8765/fixture",
            "http://localhost:8765/fixture",
            "http://[::1]:8765/fixture",
        ):
            with self.subTest(origin=origin):
                page = _FakePage(
                    document_controls(),
                    [{"validates": True, "valid": True}],
                    url=origin,
                )
                analysis = self.adapter.analyze_page(page)
                self.assertEqual(analysis["status"], "PASS")
                self.assertFalse(self.adapter.requires_human_review(analysis))
                manifest = self.adapter.upload_mock_fixture_documents(
                    page, analysis, document_snapshots(), check=lambda: None,
                )
                self.assertEqual(manifest, [
                    {
                        "kind": "resume",
                        "document_id": "resume-346",
                        "size_bytes": len(RESUME_BYTES),
                        "sha256": hashlib.sha256(RESUME_BYTES).hexdigest(),
                    },
                    {
                        "kind": "cover-letter",
                        "document_id": "cover-346",
                        "size_bytes": len(LETTER_BYTES),
                        "sha256": hashlib.sha256(LETTER_BYTES).hexdigest(),
                    },
                ])
                self.assertEqual(set(page.selected), {0, 1})
                self.assertEqual(page.selected[0][0]["buffer"], RESUME_BYTES)
                self.assertEqual(page.selected[1][0]["buffer"], LETTER_BYTES)
                self.assertEqual(
                    [mode for mode, _ in page.reads].count("set_input_files"), 2,
                )
                self.assertEqual(
                    {mode for mode, _ in page.reads} - {"count", "evaluate", "set_input_files"},
                    set(),
                )

        outside = _FakePage(
            document_controls(), [{"validates": True, "valid": True}],
            url="https://boards.greenhouse.io/example/jobs/1234",
        )
        with self.assertRaisesRegex(ValueError, "^GREENHOUSE_FIXTURE_ORIGIN_REQUIRED$"):
            self.adapter.upload_mock_fixture_documents(
                outside, {"status": "PASS", "fields": []}, document_snapshots(),
                check=lambda: None,
            )
        self.assertEqual(outside.reads, [])

        for bad_origin in (
            "https://127.0.0.1:8765/fixture",
            "http://user@127.0.0.1:8765/fixture",
        ):
            page = _FakePage(
                document_controls(), [{"validates": True, "valid": True}],
                url=bad_origin,
            )
            with self.subTest(bad_origin=bad_origin), self.assertRaisesRegex(
                ValueError, "^GREENHOUSE_FIXTURE_ORIGIN_REQUIRED$",
            ):
                self.adapter.upload_mock_fixture_documents(
                    page, {"status": "PASS", "fields": []}, document_snapshots(),
                    check=lambda: None,
                )
            self.assertEqual(page.reads, [])

        uncertain = _FakePage(
            [
                control("email", "email", aria_label="Email"),
                control("ssn", "text", aria_label="Social security number"),
                control("resume", "file", aria_label="Resume"),
                control("cover_letter", "file", aria_label="Cover letter"),
            ],
            [{"validates": True, "valid": True}, {"validates": True, "valid": True}],
        )
        uncertain_analysis = self.adapter.analyze_page(uncertain)
        with self.assertRaisesRegex(ValueError, "^GREENHOUSE_FORM_REQUIRES_HUMAN_REVIEW$"):
            self.adapter.upload_mock_fixture_documents(
                uncertain, uncertain_analysis, document_snapshots(),
                check=lambda: None,
            )
        self.assertEqual(uncertain.selected, {})

        invalid = _FakePage(
            document_controls(), [{"validates": True, "valid": False}],
        )
        invalid_analysis = self.adapter.analyze_page(invalid)
        with self.assertRaisesRegex(ValueError, "^GREENHOUSE_REQUIRED_FIELDS_INVALID$"):
            self.adapter.upload_mock_fixture_documents(
                invalid, invalid_analysis, document_snapshots(),
                check=lambda: None,
            )
        self.assertEqual(invalid.selected, {})

        valid = _FakePage(
            document_controls(), [{"validates": True, "valid": True}],
        )
        valid_analysis = self.adapter.analyze_page(valid)
        snapshots = document_snapshots()
        for bad_set in ([snapshots[0]], [snapshots[0], snapshots[0]]):
            with self.subTest(bad_set=len(bad_set)), self.assertRaisesRegex(
                ValueError, "^GREENHOUSE_FIXTURE_DOCUMENT_SET_INVALID$",
            ):
                self.adapter.upload_mock_fixture_documents(
                    valid, valid_analysis, bad_set, check=lambda: None,
                )
        self.assertEqual(valid.selected, {})

        def cancelled():
            raise OperationCancelled("synthetic cancellation")

        cancelled_page = _FakePage([], [])
        with self.assertRaises(OperationCancelled):
            self.adapter.upload_mock_fixture_documents(
                cancelled_page, None, None, check=cancelled,
            )
        self.assertEqual(cancelled_page.reads, [])


if __name__ == "__main__":
    unittest.main()
