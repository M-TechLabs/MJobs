"""Offline synthetic source-image OCR provenance and fail-closed witnesses (#132).

The guarded accessibility/DOM collector runs through the normal collection,
normalization, SQLite persistence and public job readback paths with a
synthetic in-process browser port and a deterministic OCR stub. No live OCR
engine, browser process, provider or private data is used.
"""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.agents.acceptance import CollectionContract
from services.discovery.sources.accessibility_dom import (
    AccessibilityDomCollection,
)
from services.discovery.sources.browser_bounds import BrowserBudget
from services.discovery.sources.browser_runtime import (
    CONTENT_SCRIPT, SCRIPTS_SCRIPT,
)
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.errors import SourceError
from tests.integration.test_spine import PROFILE
from tests.unit.test_browser_semantic_fallback import (
    _Browser, _Context, _Playwright, _Route,
)


ORIGIN = "https://employer.example"
TENANT = "fixture"
IMAGE_HTML = (
    "<article><h2>Synthetic OCR Role</h2><dl>"
    "<dt>Employer</dt><dd>Example Co</dd>"
    "<dt>Description</dt><dd><img src='/description.png' alt=''></dd>"
    "<dt>Location</dt><dd>Remote</dd>"
    "<dt>Identifier</dt><dd>ocr-17</dd>"
    "</dl><a href='/jobs/ocr-17'>View role</a></article>"
)
ACCESSIBLE_HTML = (
    "<article><h2>Structured Role</h2><dl>"
    "<dt>Employer</dt><dd>Example Co</dd>"
    "<dt>Description</dt><dd>Structured accessible description</dd>"
    "<dt>Location</dt><dd>Remote</dd>"
    "<dt>Identifier</dt><dd>alt-17</dd>"
    "</dl><a href='/jobs/alt-17'>View role</a></article>"
)
OCR_DIGEST = "a" * 64
OCR_RESULT = {
    "status": "REVIEW_REQUIRED",
    "reason": "OCR_TEXT_REVIEW_REQUIRED",
    "invoked": True,
    "source_precedence": "OCR_FALLBACK_ELIGIBLE",
    "engine": "tesseract",
    "language": "eng",
    "page_segmentation": 6,
    "input_sha256": OCR_DIGEST,
    "image_width": 720,
    "image_height": 180,
    "line_count": 1,
    "word_count": 3,
    "confidence_min": 92,
    "confidence_mean": 92,
    "truncated": False,
    "redacted": False,
    "lines": [{"text": "Synthetic recognized role", "confidence": 92}],
}
EXPECTED_PROVENANCE = {
    "engine": "tesseract",
    "input_sha256": OCR_DIGEST,
    "confidence_min": 92,
    "confidence_mean": 92,
    "line_count": 1,
}


class _Check:
    def __init__(self):
        self.pages = 0

    def __call__(self):
        pass

    def consume_page(self):
        self.pages += 1

    def remaining_seconds(self):
        return 30


class _ScriptLocator:
    def all_text_contents(self):
        return []


class _NextLocator:
    def count(self):
        return 0


class _ImageLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    def count(self):
        return 1

    def nth(self, index):
        assert index == 0
        return self

    def locator(self, selector):
        assert selector == "dd img, [role~='definition' i] img"
        return _ImageLocator(self.page, selector)

    def evaluate(self, _script, content):
        return self.page.content_text == content

    def screenshot(self, **_kwargs):
        self.page.screenshots.append("description-image")
        return b"synthetic-description-png"


class _OcrPage:
    def __init__(self, content):
        self.content_text = content
        self.url = None
        self.context = None
        self.screenshots = []

    def on(self, _event, _handler):
        pass

    def set_default_timeout(self, _timeout):
        pass

    def set_default_navigation_timeout(self, _timeout):
        pass

    def goto(self, url, **_kwargs):
        self.url = url
        self.context.seen.append(url)
        route = _Route(url)
        self.context.route_handler(route)
        self.context.route_results.append(route)
        return SimpleNamespace(status=200)

    def content(self):
        return self.content_text

    def locator(self, selector):
        if selector == 'script[type="application/ld+json"]':
            return _ScriptLocator()
        if selector == 'a[rel="next"]':
            return _NextLocator()
        if selector in {
            "article, [role~='article' i]",
            "dd img, [role~='definition' i] img",
        }:
            return _ImageLocator(self, selector)
        raise AssertionError(f"Unexpected locator selector: {selector}")


@contextmanager
def _fake_browser(html):
    page = _OcrPage(html)
    context = _Context(page)
    browser = _Browser(context)
    playwright = _Playwright(browser)

    def synthetic_call(self, target, method, *args, cleanup=False, **kwargs):
        if not cleanup:
            self.checkpoint()
        if method == "evaluate" and hasattr(target, "content"):
            if args and args[0] == CONTENT_SCRIPT:
                result = target.content()
            elif args and args[0] == SCRIPTS_SCRIPT:
                result = target.locator(
                    'script[type="application/ld+json"]'
                ).all_text_contents()
            else:
                result = target.evaluate(*args, **kwargs)
        else:
            result = getattr(target, method)(*args, **kwargs)
        if not cleanup:
            self.checkpoint()
        return result

    @contextmanager
    def runtime():
        with patch.object(BrowserBudget, "call", synthetic_call):
            yield playwright

    yield runtime(), page, context, browser


def _store(tmp_path, name):
    store = Store(f"sqlite:///{(tmp_path / name).as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile(dict(PROFILE))
    return store


def _contract(tail):
    return CollectionContract(
        items_key="items", count_key="count", expected_count=1,
        tail_key="id", expected_tail=tail,
        required_item_fields=("id", "position", "company"),
    )


def _collect(tmp_path, monkeypatch, *, name, html, tail, ocr):
    monkeypatch.setenv(
        "MJOBS_BROWSER_COLLECTION_ORIGINS",
        json.dumps({TENANT: ORIGIN}),
    )
    store = _store(tmp_path, name)
    source_id = configure_source(store, TENANT, provider="accessibility")
    check = _Check()
    with _fake_browser(html) as (runtime, page, context, browser), \
         patch(
             "services.discovery.sources.browser_runtime.bounded_playwright",
             return_value=runtime,
         ), \
         patch.object(
             AccessibilityDomCollection, "_fetch_document",
             return_value=(html.encode("utf-8"), "text/html"),
         ), \
         patch(
             "services.applications.form_ocr.recognize_source_image",
             **ocr,
         ) as recognize:
        result = collect_source(
            store, source_id, None, check=check,
            collection_contract=_contract(tail),
        )
    return store, result, check, page, context, browser, recognize


def test_ordinary_collection_persists_valid_ocr_provenance_through_readback(
        tmp_path, monkeypatch):
    store, result, check, page, context, browser, recognize = _collect(
        tmp_path, monkeypatch, name="ocr-provenance.db", html=IMAGE_HTML,
        tail="ocr-17", ocr={"return_value": dict(OCR_RESULT)},
    )
    try:
        assert (result["jobs_seen"], result["rejected"]) == (1, 0)
        assert result["strategy"] == "ACCESSIBILITY"
        recognize.assert_called_once()
        call = recognize.call_args
        assert call.args == (b"synthetic-description-png",)
        assert call.kwargs["source_id"] == TENANT
        assert call.kwargs["page_url"] == ORIGIN + "/"
        assert call.kwargs["card_index"] == 0
        assert check.pages == 1
        assert page.screenshots == ["description-image"]
        assert (context.close_count, browser.close_count) == (1, 1)
        assert store.count("canonical_jobs") == 1
        assert store.count("job_postings") == 1
        with store.engine.connect() as connection:
            job = connection.execute(
                select(m.jobs)
            ).mappings().one()
            posting = connection.execute(
                select(m.postings)
            ).mappings().one()
        assert job["attributes"]["ocr_provenance"] == EXPECTED_PROVENANCE
        assert set(job["attributes"]["ocr_provenance"]) == {
            "engine", "input_sha256", "confidence_min",
            "confidence_mean", "line_count",
        }
        assert posting["raw"]["ocr_provenance"] == EXPECTED_PROVENANCE
        readback = store.job(job["id"], PROFILE["id"])
        assert readback["attributes"]["ocr_provenance"] == EXPECTED_PROVENANCE
        assert "Synthetic recognized role" in readback["description"]
        client = TestClient(create_app(
            store, "http://127.0.0.1:1", tmp_path, operation_mode="FIXTURE",
        ))
        try:
            response = client.get(
                f"/jobs/{job['id']}", params={"profile_id": PROFILE["id"]},
            )
            assert response.status_code == 200, response.text
            assert response.json()["attributes"]["ocr_provenance"] == (
                EXPECTED_PROVENANCE
            )
        finally:
            client.close()
    finally:
        store.engine.dispose()


def test_accessible_description_skips_ocr_and_persists_no_provenance(
        tmp_path, monkeypatch):
    store, result, check, page, context, browser, recognize = _collect(
        tmp_path, monkeypatch, name="ocr-accessible.db", html=ACCESSIBLE_HTML,
        tail="alt-17", ocr={"side_effect": AssertionError("OCR must not run")},
    )
    try:
        assert (result["jobs_seen"], result["rejected"]) == (1, 0)
        recognize.assert_not_called()
        assert page.screenshots == []
        with store.engine.connect() as connection:
            job = connection.execute(
                select(m.jobs)
            ).mappings().one()
            posting = connection.execute(
                select(m.postings)
            ).mappings().one()
        assert "ocr_provenance" not in job["attributes"]
        assert "Structured accessible description" in job["description"]
        assert "ocr_provenance" not in posting["raw"]
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("failure", [
    {"reason": "OCR_BACKEND_UNAVAILABLE", "invoked": False,
     "confidence_min": None, "truncated": False, "redacted": False},
    {"reason": "OCR_TEXT_UNCERTAIN", "invoked": True,
     "confidence_min": 42, "truncated": False, "redacted": False},
    {"reason": "OCR_TEXT_REVIEW_REQUIRED", "invoked": True,
     "confidence_min": 95, "truncated": False, "redacted": True},
    {"reason": "OCR_TOOL_TIMEOUT", "invoked": True,
     "confidence_min": None, "truncated": False, "redacted": False},
])
def test_failed_or_uncertain_ocr_fails_closed_without_job_or_provenance(
        tmp_path, monkeypatch, failure):
    monkeypatch.setenv(
        "MJOBS_BROWSER_COLLECTION_ORIGINS",
        json.dumps({TENANT: ORIGIN}),
    )
    store = _store(tmp_path, f"ocr-failed-{failure['reason']}.db")
    try:
        source_id = configure_source(store, TENANT, provider="accessibility")
        with _fake_browser(IMAGE_HTML) as (runtime, _page, _context, _browser), \
             patch(
                 "services.discovery.sources.browser_runtime.bounded_playwright",
                 return_value=runtime,
             ), \
             patch.object(
                 AccessibilityDomCollection, "_fetch_document",
                 return_value=(IMAGE_HTML.encode("utf-8"), "text/html"),
             ), \
             patch(
                 "services.applications.form_ocr.recognize_source_image",
                 return_value=dict(failure),
             ) as recognize:
            with pytest.raises(SourceError) as raised:
                collect_source(
                    store, source_id, None, check=_Check(),
                    collection_contract=_contract("ocr-17"),
                )
        recognize.assert_called_once()
        assert raised.value.code == "SOURCE_PAYLOAD_INVALID"
        assert store.count("canonical_jobs") == 0
        assert store.count("job_postings") == 0
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("provenance", [
    {**EXPECTED_PROVENANCE, "engine": "remote"},
    {**EXPECTED_PROVENANCE, "input_sha256": "A" * 64},
    {**EXPECTED_PROVENANCE, "confidence_min": True},
    {**EXPECTED_PROVENANCE, "confidence_min": 69},
    {**EXPECTED_PROVENANCE, "confidence_mean": 91},
    {**EXPECTED_PROVENANCE, "line_count": 0},
    {**EXPECTED_PROVENANCE, "extra": "value"},
    {key: value for key, value in EXPECTED_PROVENANCE.items() if key != "engine"},
])
def test_normalize_rejects_malformed_ocr_provenance(provenance):
    source = AccessibilityDomCollection(
        TENANT, check=_Check(), trusted_origin=ORIGIN,
    )
    raw = {
        "id": "ocr-17", "position": "Synthetic OCR Role",
        "company": "Example Co", "description": "Synthetic recognized role",
        "location": "Remote", "url": ORIGIN + "/jobs/ocr-17",
        "ocr_provenance": provenance,
    }
    with pytest.raises(SourceError) as raised:
        source.normalize(raw)
    assert raised.value.code == "SOURCE_PAYLOAD_INVALID"


def test_normalize_copies_valid_provenance_and_leaves_other_jobs_clean():
    source = AccessibilityDomCollection(
        TENANT, check=_Check(), trusted_origin=ORIGIN,
    )
    provenance = dict(EXPECTED_PROVENANCE)
    raw = {
        "id": "ocr-17", "position": "Synthetic OCR Role",
        "company": "Example Co", "description": "Synthetic recognized role",
        "location": "Remote", "url": ORIGIN + "/jobs/ocr-17",
        "ocr_provenance": provenance,
    }
    normalized = source.normalize(raw)
    assert normalized["attributes"]["ocr_provenance"] == EXPECTED_PROVENANCE
    assert normalized["attributes"]["ocr_provenance"] is not provenance
    clean = source.normalize({
        "id": "alt-17", "position": "Structured Role",
        "company": "Example Co",
        "description": "Structured accessible description",
        "location": "Remote", "url": ORIGIN + "/jobs/alt-17",
    })
    assert "ocr_provenance" not in clean["attributes"]


def _collect_again(store, source_id, html, tail, ocr, monkeypatch):
    monkeypatch.setenv(
        "MJOBS_BROWSER_COLLECTION_ORIGINS",
        json.dumps({TENANT: ORIGIN}),
    )
    with store.engine.begin() as connection:
        connection.execute(update(m.job_sources).where(
            m.job_sources.c.id == source_id,
        ).values(last_attempt=None, backoff_until=None))
    check = _Check()
    with _fake_browser(html) as (runtime, page, context, browser), \
         patch(
             "services.discovery.sources.browser_runtime.bounded_playwright",
             return_value=runtime,
         ), \
         patch.object(
             AccessibilityDomCollection, "_fetch_document",
             return_value=(html.encode("utf-8"), "text/html"),
         ), \
         patch(
             "services.applications.form_ocr.recognize_source_image",
             **ocr,
         ) as recognize:
        result = collect_source(
            store, source_id, None, check=check,
            collection_contract=_contract(tail),
        )
    return result, check, page, context, browser, recognize


def _reopen_ocr_store(tmp_path, name):
    store = Store(f"sqlite:///{(tmp_path / name).as_posix()}")
    store.bind_workspace_mode("FIXTURE")
    return store


def _ocr_job_and_readback(store, tmp_path):
    with store.engine.connect() as connection:
        job = connection.execute(select(m.jobs)).mappings().one()
        source_id = connection.execute(select(m.job_sources.c.id).where(
            m.job_sources.c.provider == "accessibility",
        )).scalar_one()
    client = TestClient(create_app(
        store, "http://127.0.0.1:1", tmp_path, operation_mode="FIXTURE",
    ))
    try:
        response = client.get(
            f"/jobs/{job['id']}", params={"profile_id": PROFILE["id"]},
        )
        assert response.status_code == 200, response.text
        readback = response.json()
    finally:
        client.close()
    return job, readback, source_id


def test_reopened_collection_drops_stale_ocr_provenance_when_artifact_becomes_accessible(
        tmp_path, monkeypatch):
    store, result, *_ = _collect(
        tmp_path, monkeypatch, name="ocr-reopen-accessible.db", html=IMAGE_HTML,
        tail="ocr-17", ocr={"return_value": dict(OCR_RESULT)},
    )
    try:
        assert (result["jobs_seen"], result["rejected"]) == (1, 0)
        job, readback, source_id = _ocr_job_and_readback(store, tmp_path)
        assert job["attributes"]["ocr_provenance"] == EXPECTED_PROVENANCE
        assert readback["attributes"]["ocr_provenance"] == EXPECTED_PROVENANCE
    finally:
        store.engine.dispose()

    reopened = _reopen_ocr_store(tmp_path, "ocr-reopen-accessible.db")
    try:
        accessible_html = IMAGE_HTML.replace(
            "<dd><img src='/description.png' alt=''></dd>",
            "<dd>Updated accessible description</dd>",
        )
        second, check, page, context, browser, recognize = _collect_again(
            reopened, source_id, accessible_html, "ocr-17",
            {"side_effect": AssertionError("OCR must not run for accessible text")},
            monkeypatch,
        )
        assert (second["jobs_seen"], second["rejected"]) == (1, 0)
        recognize.assert_not_called()
        assert page.screenshots == []
        assert (context.close_count, browser.close_count) == (1, 1)
        job, readback, _ = _ocr_job_and_readback(reopened, tmp_path)
        assert "ocr_provenance" not in job["attributes"]
        assert "ocr_provenance" not in readback["attributes"]
        assert job["description"] == "Updated accessible description"
        assert readback["description"] == "Updated accessible description"
        serialized = json.dumps(readback)
        assert OCR_DIGEST not in serialized
        assert "ocr_provenance" not in serialized
        assert "Synthetic recognized role" not in json.dumps({
            "title": readback["title"],
            "description": readback["description"],
            "attributes": readback["attributes"],
        })
        # The previous OCR-derived description survives only as append-only
        # description history, never as current evidence or provenance.
        revisions = [row["description"] for row in readback["description_revisions"]]
        assert "Synthetic recognized role" in revisions
    finally:
        reopened.engine.dispose()


def test_reopened_collection_replaces_retained_provenance_when_artifact_ocr_differs(
        tmp_path, monkeypatch):
    store, result, *_ = _collect(
        tmp_path, monkeypatch, name="ocr-reopen-different.db", html=IMAGE_HTML,
        tail="ocr-17", ocr={"return_value": dict(OCR_RESULT)},
    )
    try:
        assert (result["jobs_seen"], result["rejected"]) == (1, 0)
        job, readback, source_id = _ocr_job_and_readback(store, tmp_path)
        assert job["attributes"]["ocr_provenance"] == EXPECTED_PROVENANCE
        assert readback["attributes"]["ocr_provenance"] == EXPECTED_PROVENANCE
    finally:
        store.engine.dispose()

    reopened = _reopen_ocr_store(tmp_path, "ocr-reopen-different.db")
    try:
        newer_result = {
            **OCR_RESULT,
            "input_sha256": "c" * 64,
            "confidence_min": 95,
            "confidence_mean": 95,
            "lines": [{"text": "Updated recognized role", "confidence": 95}],
        }
        second, check, page, context, browser, recognize = _collect_again(
            reopened, source_id, IMAGE_HTML, "ocr-17",
            {"return_value": newer_result}, monkeypatch,
        )
        assert (second["jobs_seen"], second["rejected"]) == (1, 0)
        recognize.assert_called_once()
        assert page.screenshots == ["description-image"]
        assert (context.close_count, browser.close_count) == (1, 1)
        job, readback, _ = _ocr_job_and_readback(reopened, tmp_path)
        expected = {
            "engine": "tesseract",
            "input_sha256": "c" * 64,
            "confidence_min": 95,
            "confidence_mean": 95,
            "line_count": 1,
        }
        assert job["attributes"]["ocr_provenance"] == expected
        assert readback["attributes"]["ocr_provenance"] == expected
        assert job["description"] == "Updated recognized role"
        assert readback["description"] == "Updated recognized role"
        serialized = json.dumps(readback)
        assert OCR_DIGEST not in serialized
        assert expected["input_sha256"] in serialized
        assert "Synthetic recognized role" not in json.dumps({
            "title": readback["title"],
            "description": readback["description"],
            "attributes": readback["attributes"],
        })
        revisions = [row["description"] for row in readback["description_revisions"]]
        assert "Synthetic recognized role" in revisions
    finally:
        reopened.engine.dispose()
