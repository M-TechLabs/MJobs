"""Synthetic coverage for the MJ-REQ-018 accessibility/DOM interpretation stage."""
from __future__ import annotations

import hashlib
from unittest.mock import patch

import pytest

from services.discovery.sources.accessibility_dom import (
    AccessibilityDomCollection, _accessibility_dom_postings,
)
from services.discovery.sources.contract import (
    CollectionStrategy, REQUIREMENT_COLLECTION_PRECEDENCE, SourceCapability,
    collection_precedence_order, collection_precedence_tier,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import source_adapter
from tests.unit.test_browser_semantic_fallback import (
    ORIGIN, PAGE_URL, _Browser, _Check, _Context, _Page, _Playwright,
    _playwright_fixture,
)


def _card(
    *, card_open="<article>", card_close="</article>",
    heading="<h2>Data Engineer</h2>",
    fields=(
        "<dt>Employer</dt><dd>Example Co</dd>"
        "<dt>Description</dt><dd>Build reliable systems.</dd>"
        "<dt>Location</dt><dd>Remote</dd>"
        "<dt>Identifier</dt><dd>dom-17</dd>"
    ),
    href="/jobs/dom-17", link_text="View role", extra="",
):
    return (
        f"{card_open}{heading}<dl>{fields}</dl>"
        f'<a href="{href}">{link_text}</a>{extra}{card_close}'
    )


def _search(html, json_ld=()):
    page = _Page(html, list(json_ld))
    context = _Context(page)
    browser = _Browser(context)
    playwright = _Playwright(browser)
    check = _Check()
    with patch("services.discovery.sources.browser_runtime.bounded_playwright",
               return_value=_playwright_fixture(playwright)), \
         patch.object(AccessibilityDomCollection, "_fetch_document",
                      return_value=(html.encode("utf-8"), "text/html")) as fetch:
        source = AccessibilityDomCollection("fixture", check=check,
                                            trusted_origin=ORIGIN)
        try:
            batch = source.search()
        except SourceError as failure:
            return failure, source, check, page, context, browser, playwright, fetch
    return batch, source, check, page, context, browser, playwright, fetch


def test_contract_ladder_maps_accessibility_dom_and_runs_ocr_as_final_fallback():
    assert collection_precedence_tier(CollectionStrategy.ACCESSIBILITY) == "ACCESSIBILITY_DOM"
    assert collection_precedence_order("ACCESSIBILITY_DOM") == 7
    assert collection_precedence_order("OCR_FALLBACK") == 8
    mapped = {
        collection_precedence_tier(strategy) for strategy in CollectionStrategy
    } - {None}
    assert "OCR_FALLBACK" not in mapped
    assert mapped == {
        "DOCUMENTED_OFFICIAL_API", "RSS_ATOM", "PUBLIC_STRUCTURED_JSON",
        "STRUCTURED_HTML", "BROWSER_RENDERING", "ACCESSIBILITY_DOM",
    }
    assert collection_precedence_tier(CollectionStrategy.ASSISTED) is None
    assert collection_precedence_tier(CollectionStrategy.MANUAL) is None
    assert collection_precedence_tier(CollectionStrategy.DISABLED) is None
    assert REQUIREMENT_COLLECTION_PRECEDENCE[6] == "ACCESSIBILITY_DOM"
    assert REQUIREMENT_COLLECTION_PRECEDENCE[7] == "OCR_FALLBACK"


class _ImagePage:
    def __init__(self, content):
        self.content = content

    def locator(self, selector):
        assert selector in {"article, [role~='article' i]", "dd img, [role~='definition' i] img"}
        return self

    def count(self):
        return 1

    def nth(self, index):
        assert index == 0
        return self

    def evaluate(self, _script, content):
        return content == self.content

    def screenshot(self, **_kwargs):
        return b"bounded-description-png"


@pytest.mark.parametrize("attributes", [
    'aria-label="Accessible" alt="Other"',
    'alt="Accessible" title="Other"',
    'title="Accessible"',
])
def test_image_names_take_precedence_over_ocr(attributes):
    html = _card(fields=(
        "<dt>Employer</dt><dd>Example Co</dd>"
        f"<dt>Description</dt><dd><img {attributes}></dd>"
    ))
    postings = _accessibility_dom_postings(html, PAGE_URL, ORIGIN)
    assert postings[0]["description"] == "Accessible"
    assert "_ocr_provenance" not in postings[0]


@pytest.mark.parametrize("attributes", ['aria-labelledby="elsewhere"', 'alt=""'])
def test_unresolved_name_or_changed_render_cannot_authorize_ocr(attributes):
    html = _card(fields=(
        "<dt>Employer</dt><dd>Example Co</dd>"
        f"<dt>Description</dt><dd><img {attributes}></dd>"
    ))
    source = AccessibilityDomCollection("fixture", check=_Check(), trusted_origin=ORIGIN)
    page = _ImagePage(html if "aria-labelledby" in attributes else "changed")
    with patch("services.applications.form_ocr.recognize_source_image") as recognize:
        with pytest.raises(SourceError) as raised:
            source._page_postings(
                html, [], PAGE_URL, page=page,
                page_call=lambda target, method, *args, **kwargs:
                    getattr(target, method)(*args, **kwargs),
            )
    assert raised.value.code == "SOURCE_PAYLOAD_INVALID"
    recognize.assert_not_called()


def test_image_description_uses_ocr_only_after_accessibility_text_is_empty():
    image_card = _card(fields=(
        "<dt>Employer</dt><dd>Example Co</dd>"
        '<dt>Description</dt><dd><img src="/description.png" alt=""></dd>'
        "<dt>Location</dt><dd>Remote</dd><dt>Identifier</dt><dd>dom-17</dd>"
    ))
    source = AccessibilityDomCollection("fixture", check=_Check(), trusted_origin=ORIGIN)

    accepted_ocr = {
        "status": "REVIEW_REQUIRED",
        "reason": "OCR_TEXT_REVIEW_REQUIRED", "invoked": True,
        "source_precedence": "OCR_FALLBACK_ELIGIBLE",
        "engine": "tesseract", "language": "eng", "page_segmentation": 6,
        "image_width": 320, "image_height": 180,
        "confidence_min": 86, "confidence_mean": 91,
        "truncated": False, "redacted": False,
        "lines": [{"text": "Build resilient systems.", "confidence": 86}],
        "word_count": 3, "line_count": 1,
        "input_sha256": hashlib.sha256(
            b"bounded-description-png",
        ).hexdigest(),
    }
    with patch("services.applications.form_ocr.recognize_source_image",
               return_value=accepted_ocr) as recognize:
        postings = source._page_postings(
            image_card, [], PAGE_URL, page=_ImagePage(image_card),
            page_call=lambda target, method, *args, **kwargs:
                getattr(target, method)(*args, **kwargs),
        )
    recognize.assert_called_once()
    assert recognize.call_args.args == (b"bounded-description-png",)
    assert postings[0]["description"] == "Build resilient systems."
    assert postings[0]["_ocr_provenance"]["engine"] == "tesseract"


def test_accessible_description_skips_ocr_and_uncertain_ocr_fails_closed():
    source = AccessibilityDomCollection("fixture", check=_Check(), trusted_origin=ORIGIN)
    with patch("services.applications.form_ocr.recognize_source_image") as recognize:
        postings = source._page_postings(_card(), [], PAGE_URL)
    recognize.assert_not_called()
    assert postings[0]["description"] == "Build reliable systems."

    image_card = _card(fields=(
        "<dt>Employer</dt><dd>Example Co</dd>"
        '<dt>Description</dt><dd><img src="/description.png" alt=""></dd>'
        "<dt>Location</dt><dd>Remote</dd>"
    ))

    with patch("services.applications.form_ocr.recognize_source_image", return_value={
            "reason": "OCR_TEXT_UNCERTAIN", "invoked": True,
            "confidence_min": 32, "truncated": False, "redacted": False,
    }):
        with pytest.raises(SourceError) as raised:
            source._page_postings(
                image_card, [], PAGE_URL, page=_ImagePage(image_card),
                page_call=lambda target, method, *args, **kwargs:
                    getattr(target, method)(*args, **kwargs),
            )
    assert raised.value.code == "SOURCE_PAYLOAD_INVALID"


def test_source_image_ocr_attests_absent_dom_sources_before_using_local_backend():
    from services.applications import form_ocr

    expected = {"reason": "OCR_TEXT_REVIEW_REQUIRED", "invoked": True}
    with patch.object(form_ocr, "local_form_ocr_capability", return_value=True), \
         patch.object(form_ocr, "execute_form_ocr", return_value=expected) as execute:
        result = form_ocr.recognize_source_image(
            b"synthetic-png", source_id="fixture", page_url=PAGE_URL,
            card_index=2, check=lambda: None,
        )
    assert result == expected
    kwargs = execute.call_args.kwargs
    assert kwargs["dom_available"] == "ABSENT"
    assert kwargs["accessibility_available"] == "ABSENT"
    assert kwargs["trusted_server_ocr_capability"] is True
    assert kwargs["analysis"]["fields"] == []


def test_native_article_semantic_description_list_extracts_exact_posting():
    postings = _accessibility_dom_postings(_card(), ORIGIN + "/careers", ORIGIN)
    assert len(postings) == 1
    posting = postings[0]
    assert posting["title"] == "Data Engineer"
    assert posting["hiringOrganization"]["name"] == "Example Co"
    assert posting["description"] == "Build reliable systems."
    assert posting["identifier"] == "dom-17"
    assert posting["url"] == ORIGIN + "/jobs/dom-17"
    assert posting["jobLocation"] == "Remote"
    assert posting["datePosted"] == ""


def test_aria_roles_and_accessible_names_are_interpreted():
    html = (
        '<div role="article">'
        '<div role="heading" aria-level="2" aria-label="Platform Engineer">Role</div>'
        '<div>'
        '<span role="term">Company</span><span role="definition">Example Co</span>'
        '<span role="term">Summary</span><span role="definition">Build systems.</span>'
        '<span role="term">Requisition</span><span role="definition">aria-21</span>'
        "</div>"
        '<a href="/jobs/aria-21" aria-label="Open Platform Engineer">View</a>'
        "</div>"
    )
    postings = _accessibility_dom_postings(html, PAGE_URL, ORIGIN)
    assert len(postings) == 1
    assert postings[0]["title"] == "Platform Engineer"
    assert postings[0]["hiringOrganization"]["name"] == "Example Co"
    assert postings[0]["description"] == "Build systems."
    assert postings[0]["identifier"] == "aria-21"
    assert postings[0]["url"] == ORIGIN + "/jobs/aria-21"


def test_identifier_defaults_to_unique_same_origin_link_and_unknown_labels_ignored():
    html = _card(
        fields=(
            "<dt>Employer</dt><dd>Example Co</dd>"
            "<dt>Description</dt><dd>Build reliable systems.</dd>"
            "<dt>Team</dt><dd>Platform</dd>"
        ),
    )
    postings = _accessibility_dom_postings(html, PAGE_URL, ORIGIN)
    assert len(postings) == 1
    assert postings[0]["identifier"] == ORIGIN + "/jobs/dom-17"
    assert postings[0]["jobLocation"] == "Unknown"


@pytest.mark.parametrize("hidden_markup", [
    '<article hidden>',
    '<article aria-hidden="true">',
    '<article style="display: none">',
    '<article style="visibility:hidden">',
])
def test_hidden_or_aria_hidden_cards_are_excluded(hidden_markup):
    assert _accessibility_dom_postings(
        _card(card_open=hidden_markup), PAGE_URL, ORIGIN,
    ) == []
    visible_and_hidden = _card() + _card(
        card_open=hidden_markup, href="/jobs/hidden", fields=(
            "<dt>Employer</dt><dd>Example Co</dd>"
            "<dt>Description</dt><dd>Hidden.</dd>"
        ),
    )
    postings = _accessibility_dom_postings(visible_and_hidden, PAGE_URL, ORIGIN)
    assert [posting["identifier"] for posting in postings] == ["dom-17"]


def test_plain_links_or_script_only_documents_do_not_invent_jobs():
    assert _accessibility_dom_postings(
        "<main><h1>Open roles</h1><a href='/jobs/1'>Engineer</a></main>",
        PAGE_URL, ORIGIN,
    ) == []
    assert _accessibility_dom_postings(
        '<main id="jobs"></main><script>renderJobs()</script>', PAGE_URL, ORIGIN,
    ) == []
    json_ld = (
        '<script type="application/ld+json">'
        '{"@type":"JobPosting","identifier":"json-2","title":"JSON role",'
        '"hiringOrganization":{"name":"JSON Co"},"description":"Structured.",'
        '"url":"' + ORIGIN + '/jobs/json-2"}</script>'
    )
    assert _accessibility_dom_postings(json_ld, PAGE_URL, ORIGIN) == []


@pytest.mark.parametrize("html", [
    _card(fields="<dt>Employer</dt><dd>Example Co</dd>"),
    _card(fields="<dt>Description</dt><dd>Build reliable systems.</dd>"),
    _card(fields="<dt>Employer</dt><dd> </dd><dt>Description</dt><dd>Build.</dd>"),
    _card(fields="<dt>Employer</dt><dd>Example Co</dd><dt>Description</dt><dd> </dd>"),
    _card(fields=(
        "<dt>Employer</dt><dd>Example Co</dd><dt>Company</dt><dd>Other Co</dd>"
        "<dt>Description</dt><dd>Build.</dd>"
    )),
    _card(heading=""),
    _card(heading="<h2>One</h2><h3>Two</h3>"),
    _card(fields=(
        "<dt>Employer</dt><dt>Description</dt><dd>Build.</dd>"
    )),
    _card(fields=(
        "<dt>Employer</dt><dd>Example Co</dd><dt>Description</dt>"
    )),
    _card(fields=(
        "<dt>Employer</dt><dd>Example Co</dd><dt>Description</dt><dd>Build.</dd>"
        "<dd>Orphan</dd>"
    )),
    _card(href="/jobs/dom-17", link_text=""),
    _card(href="https://other.example/jobs/dom-17"),
    _card(href="/"),
    _card(href="/jobs/dom-17#fragment"),
    _card(href="https://user:secret@employer.example/jobs/dom-17"),
    _card(href=" /jobs/dom-17"),
    _card() + _card(href="/jobs/dom-18", fields=(
        "<dt>Employer</dt><dd>Example Co</dd><dt>Description</dt><dd>Second.</dd>"
        "<dt>Identifier</dt><dd>dom-17</dd>"
    )),
    _card() + _card(href="/jobs/dom-17", fields=(
        "<dt>Employer</dt><dd>Example Co</dd><dt>Description</dt><dd>Second.</dd>"
        "<dt>Identifier</dt><dd>dom-18</dd>"
    )),
    _card() + _card(fields=(
        "<dt>Employer</dt><dd>Example Co</dd><dt>Description</dt><dd>Second.</dd>"
        "<dt>Identifier</dt><dd>dom-18</dd>"
    )),
    _card(card_open="<article>", card_close="",
          extra="<article><h2>Nested</h2><dl><dt>Employer</dt><dd>Example Co</dd>"
                "<dt>Description</dt><dd>Nested.</dd></dl>"
                "<a href='/jobs/nested'>View</a></article></article>"),
])
def test_malformed_or_ambiguous_accessibility_markup_fails_closed(html):
    with pytest.raises(SourceError) as raised:
        _accessibility_dom_postings(html, PAGE_URL, ORIGIN)
    assert raised.value.code == "SOURCE_PAYLOAD_INVALID"


def test_search_uses_shared_headless_browser_guards_and_semantic_dom():
    batch, source, check, page, context, browser, playwright, fetch = _search(
        _card(),
    )
    assert not isinstance(batch, SourceError)
    assert batch.endpoint == ORIGIN + "/"
    assert len(batch.items) == 1
    assert batch.complete_inventory is True
    assert check.pages == 1
    assert context.seen == [ORIGIN + "/"]
    assert [route.action for route in context.route_results] == ["fulfill"]
    assert fetch.call_args.args == (ORIGIN + "/",)
    assert context.options == {
        "service_workers": "block", "java_script_enabled": True,
    }
    assert playwright.launch_kwargs["headless"] is True
    assert (context.close_count, browser.close_count) == (1, 1)
    assert source.health() == "HEALTHY"
    assert source.capabilities().strategy is CollectionStrategy.ACCESSIBILITY
    assert source.capabilities().features == frozenset({SourceCapability.DISCOVERY})
    item = batch.items[0]
    assert item.raw["id"] == "dom-17"
    assert item.raw["url"] == ORIGIN + "/jobs/dom-17"
    assert item.company.domain == ORIGIN
    normalized = source.normalize(item.raw)
    assert normalized["application_url"] == ORIGIN + "/jobs/dom-17"
    assert normalized["attributes"]["provider"] == "accessibility"
    assert normalized["attributes"]["tenant"] == "fixture"
    assert normalized["attributes"]["native_posting_id"] == "dom-17"
    assert normalized["attributes"]["company_name"] == "Example Co"


def test_uninterpretable_page_fails_closed_and_cleans_up_browser():
    failure, source, check, _page, context, browser, _playwright, _fetch = _search(
        "<main><h1>Open roles</h1><a href='/jobs/1'>Engineer</a></main>",
    )
    assert isinstance(failure, SourceError)
    assert failure.code == "SOURCE_PAYLOAD_INVALID"
    assert source.health() == "SOURCE_PAYLOAD_INVALID"
    assert check.pages == 1
    assert (context.close_count, browser.close_count) == (1, 1)


def test_accessibility_stage_does_not_claim_json_ld_structured_pages():
    json_ld = (
        '{"@type":"JobPosting","identifier":"json-2","title":"JSON role",'
        '"hiringOrganization":{"name":"JSON Co"},"description":"Structured.",'
        '"url":"' + ORIGIN + '/jobs/json-2"}'
    )
    failure, source, *_ = _search("<main></main>", [json_ld])
    assert isinstance(failure, SourceError)
    assert failure.code == "SOURCE_PAYLOAD_INVALID"
    assert source.health() == "SOURCE_PAYLOAD_INVALID"


def test_registry_factory_declares_accessibility_stage_and_refuses_transport():
    with patch.dict("os.environ", {
        "MJOBS_BROWSER_COLLECTION_ORIGINS": '{"fixture":"' + ORIGIN + '"}',
    }):
        adapter = source_adapter({"provider": "accessibility", "tenant": "fixture"})
    assert isinstance(adapter, AccessibilityDomCollection)
    assert adapter.capabilities().as_dict() == {
        "strategy": "ACCESSIBILITY",
        "capabilities": ["DISCOVERY"],
        "discovery": True,
        "job_detail": False,
        "salary": False,
        "remote_metadata": False,
        "application_redirect": False,
        "direct_application": False,
        "application_status": False,
    }
    with pytest.raises(SourceError) as raised:
        source_adapter(
            {"provider": "accessibility", "tenant": "fixture"},
            transport=object(),
        )
    assert raised.value.code == "SOURCE_TRANSPORT_UNSUPPORTED"
