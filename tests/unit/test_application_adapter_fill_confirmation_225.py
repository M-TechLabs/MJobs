"""Field fill and confirmation for Greenhouse, Lever and Ashby (MJ-REQ-224 / #225).

The form HTML comes from the in-process mock ATS server. Fill, validation and
document selection run through the production ``prepare_reviewed_fixture`` path
against a DOM stand-in parsed from that HTML. No browser starts, so these tests
do not exercise the browser DOM scripts, and nothing reaches a real ATS.

Greenhouse and Lever post the filled values to the mock server and read its real
receipt. The Ashby fixture rejects submission, so its receipt page is synthetic.
"""
import base64
import hashlib
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from fixtures.mock_server import create_mock_app
from services.applications.owned_ats_fixture import (
    OwnedATSFixtureError,
    freeze_fixture,
    prepare_reviewed_fixture,
)
from services.applications.provider_registry import get_provider
from services.applications.upload_integrity import snapshot_bytes
from tests.unit.test_application_adapter_contract import CANONICAL_ROUTES

ORIGIN = "http://127.0.0.1:18792"
PROVIDERS = ("greenhouse", "lever", "ashby")
ANSWERS = {
    "name": ("Name", "Alex Fixture"),
    "email": ("Email", "alex@example.test"),
    "country": ("Country", "United States"),
    "remote": ("Remote role", "yes"),
    "fixture_question": ("Approved fixture answer", "Controlled fictional test application."),
}


class _Dom(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.controls, self.receipts = [], []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"input", "select", "textarea"}:
            self.controls.append((tag, attrs))
        if "data-confirmation" in attrs:
            self.receipts.append(attrs)


class _Locator:
    """Only the selectors these flows use; any other selector fails the test."""

    def __init__(self, page, selector, index=0):
        self.page, self.selector, self.index = page, selector, index
        self.first = self

    def locator(self, selector):
        return _Locator(self.page, f"{self.selector} {selector}")

    def nth(self, index):
        return _Locator(self.page, self.selector, index)

    def _matches(self):
        dom = self.page.dom
        if self.selector == "form":
            return [None]
        if self.selector == "[data-confirmation]":
            return dom.receipts
        if self.selector == 'form input[type="file"]':
            return [attrs for _, attrs in dom.controls if attrs.get("type") == "file"]
        for _, attrs in dom.controls:
            if self.selector == f'form [name="{attrs["name"]}"]':
                return [attrs]
        raise AssertionError(f"unexpected selector: {self.selector}")

    def _name(self):
        return self._matches()[self.index]["name"]

    def count(self):
        return len(self._matches())

    def fill(self, value, **_):
        self.page.values[self._name()] = self.page.accept(value)

    def input_value(self, **_):
        return self.page.values.get(self._name(), "")

    def set_input_files(self, files, **_):
        self.page.files[self._name()] = files

    def is_visible(self):
        return "hidden" not in self._matches()[self.index]

    def get_attribute(self, name):
        return self._matches()[self.index].get(name)

    def _valid(self, attrs):
        name = attrs["name"]
        value = self.page.files.get(name) or self.page.values.get(name)
        if not value:
            return "required" not in attrs
        return attrs.get("type") != "email" or "@" in value

    def evaluate(self, script, **_):
        controls = self.page.dom.controls
        if "input.files" in script:
            return [{"name": item["name"], "size": len(item["buffer"]), "type": item["mimeType"],
                     "content": base64.b64encode(item["buffer"]).decode()}
                    for item in self.page.files[self._name()]]
        if "willValidate" in script:
            return [{"validates": True, "valid": self._valid(attrs)}
                    for _, attrs in controls if attrs.get("type") != "file"]
        if "checkValidity" in script:
            return all(self._valid(attrs) for _, attrs in controls)
        return [{"tag": tag, "labels": [], "name": attrs["name"], "id": attrs.get("id"),
                 "aria_label": attrs.get("aria-label"),
                 "input_type": attrs.get("type", "text") if tag == "input" else None}
                for tag, attrs in controls]


class _Page:
    def __init__(self, url, html, accept=lambda value: value):
        self.url, self.html, self.accept = url, html, accept
        self.dom = _Dom(html)
        self.values, self.files = {}, {}
        self.main_frame = object()
        self.frames = [self.main_frame]
        self.context = type("Context", (), {})()
        self.context.pages = [self]

    def locator(self, selector):
        return _Locator(self, selector)

    def evaluate(self, _script):
        return self.html


def _reviewed_inputs(provider, page):
    documents = []
    for kind in ("resume", "cover-letter"):
        content = b"%PDF-1.4\nsynthetic " + kind.encode()
        documents.append(snapshot_bytes(kind, kind + "-1", kind + ".pdf", "application/pdf",
                                        content, hashlib.sha256(content).hexdigest()))
    return {
        "workspace_mode": "FIXTURE", "application_id": "application-225", "provider": provider,
        "route": {"provider": provider, "url": CANONICAL_ROUTES[provider]},
        "origin": ORIGIN, "page_url": page.url, "template": page.html,
        "analysis": get_provider(provider).analyze_page(page),
        "profile": {"id": "profile-225", "version": 1, "answers": [
            {"id": key, "question": question, "text": text, "verified": True, "user_approved": True}
            for key, (question, text) in ANSWERS.items()]},
        "document_version": 1, "documents": documents,
        "reviewed_fields": [{"field_key": key, "answer_id": key} for key in ANSWERS],
    }


@pytest.mark.parametrize("provider", PROVIDERS)
def test_reviewed_fields_are_filled_and_the_fixture_receipt_is_recognized(provider, tmp_path):
    path = f"/ats/native/{provider}/B"
    with TestClient(create_mock_app(tmp_path / "receipts.json",
                                    scenario=f"native-{provider}")) as server:
        page = _Page(ORIGIN + path, server.get(path).text)
        current = _reviewed_inputs(provider, page)
        result = prepare_reviewed_fixture(page, freeze_fixture(**current), current=current)

        assert page.values == {key: text for key, (_, text) in ANSWERS.items()}
        assert result["reviewed_field_count"] == len(ANSWERS)
        assert result["external_submission_enabled"] is False
        digests = {row["kind"]: row["sha256"] for row in result["documents"]}
        assert digests == {item.kind: item.sha256 for item in current["documents"]}

        if provider == "ashby":
            assert server.post(path + "/submit", data=page.values).status_code == 405
            html = '<h1 data-confirmation="fixture-ashby-B">Thank you for applying.</h1>'
            reference = "fixture-ashby-B"
        else:
            contract_sha256 = server.get(path + "/questions").json()["contract_sha256"]
            response = server.post(
                path + "/submit",
                data={**page.values, "application_id": "application-225",
                      "request_id": "request-225", "contract_sha256": contract_sha256,
                      "review_sha256": "a" * 64},
                files={name: (item["name"], item["buffer"], item["mimeType"])
                       for name, (item,) in page.files.items()},
            )
            assert response.status_code == 200, response.text
            receipt = server.get("/ats/receipts/application-225").json()
            assert receipt["resume_sha256"] == digests["resume"]
            assert receipt["cover_letter_sha256"] == digests["cover-letter"]
            html, reference = response.text, receipt["reference_number"]

        confirmation = _Page(ORIGIN + path + "/submit", html)
        assert get_provider(provider).detect_mock_fixture_confirmation(confirmation) == {
            "status": "CONFIRMED_FIXTURE", "reference": reference,
        }


@pytest.mark.parametrize("provider", PROVIDERS)
def test_fill_readback_mismatch_stops_before_document_selection(provider, tmp_path):
    path = f"/ats/native/{provider}/B"
    with TestClient(create_mock_app(tmp_path / "receipts.json",
                                    scenario=f"native-{provider}")) as server:
        page = _Page(ORIGIN + path, server.get(path).text, accept=lambda value: value[:-1])
    current = _reviewed_inputs(provider, page)
    with pytest.raises(OwnedATSFixtureError, match="OWNED_ATS_ANSWER_READBACK_MISMATCH"):
        prepare_reviewed_fixture(page, freeze_fixture(**current), current=current)
    assert page.files == {}


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("html,reason", [
    ("<form></form>", "FIXTURE_CONFIRMATION_UNAVAILABLE"),
    ('<p data-confirmation="one"></p><p data-confirmation="two"></p>',
     "FIXTURE_CONFIRMATION_UNAVAILABLE"),
    ('<p data-confirmation="one" hidden></p>', "FIXTURE_CONFIRMATION_INVALID"),
    ('<p data-confirmation=""></p>', "FIXTURE_CONFIRMATION_INVALID"),
    ('<p data-confirmation="not a reference"></p>', "FIXTURE_CONFIRMATION_INVALID"),
])
def test_absent_or_malformed_receipt_stays_unknown(provider, html, reason):
    page = _Page(f"{ORIGIN}/ats/native/{provider}/B/submit", html)
    assert get_provider(provider).detect_mock_fixture_confirmation(page) == {
        "status": "UNKNOWN", "reason": reason,
    }


@pytest.mark.parametrize("provider", [*PROVIDERS, "workday"])
def test_confirmation_refuses_pages_outside_the_provider_owned_fixture(provider):
    urls = [
        CANONICAL_ROUTES[provider],
        f"https://127.0.0.1/ats/native/{provider}/B/submit",
        f"http://example.com/ats/native/{provider}/B/submit",
        f"{ORIGIN}/ats/native/{provider}/B",
        f"{ORIGIN}/ats/native/{provider}/B/submit?query=1",
        f"{ORIGIN}/ats/native/other/B/submit",
    ]
    if provider == "workday":
        urls.append(f"{ORIGIN}/ats/native/workday/B/submit")
    for url in urls:
        with pytest.raises(ValueError, match=f"{provider.upper()}_OWNED_FIXTURE_REQUIRED"):
            get_provider(provider).detect_mock_fixture_confirmation(
                _Page(url, '<p data-confirmation="one"></p>'))
