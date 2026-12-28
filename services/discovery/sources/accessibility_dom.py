"""Bounded accessibility/DOM interpretation stage (MJ-REQ-018 rung 7).

This stage reuses the existing guarded, headless browser collection envelope
(origin allowlist, one-use document permit, page/time/byte bounds, item limits
and same-origin URL checks). It only interprets explicit accessible semantic
structure: native ``article``/ARIA ``article`` cards, a single heading, an
explicitly labelled description list (``dt``/``dd`` or ARIA
``term``/``definition``) naming employer and description, and one named
same-origin link. Hidden/``aria-hidden`` content is excluded. Anything
ambiguous or missing required labelled semantics fails closed; it never
guesses jobs from raw navigation or prose. One explicitly labelled
description containing exactly one image may use bounded local OCR when its
DOM/accessibility text is empty; all other cases fail closed.
"""
from __future__ import annotations

import hashlib
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from services.discovery.sources.browser import (
    BrowserCollection, MAX_DOCUMENT_BYTES, _MAX_ITEMS_PER_PAGE, _join_url,
    _origin_from_url,
)
from services.discovery.sources.contract import (
    CollectionStrategy, SourceCapabilities, SourceCapability,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.structured_text import structured_text


class OcrFallbackRequired(Exception):
    """One labelled image-only description needs the final OCR rung."""

    def __init__(self, card_index, card_count):
        self.card_index = card_index
        self.card_count = card_count
        super().__init__("OCR_FALLBACK_REQUIRED")


_HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)"
    r"\s*(?:!\s*important\s*)?(?:;|$)",
    re.I,
)
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_EMPLOYER_LABELS = frozenset({
    "employer", "company", "organization", "organisation",
    "hiring organization", "hiring organisation",
})
_DESCRIPTION_LABELS = frozenset({
    "description", "job description", "summary", "role description",
    "role summary",
})
_IDENTIFIER_LABELS = frozenset({
    "identifier", "job id", "job identifier", "requisition",
    "requisition id", "reference", "reference id",
})
_LOCATION_LABELS = frozenset({
    "location", "job location", "work location",
})
_OCR_PROVENANCE_KEYS = frozenset({
    "engine", "input_sha256", "confidence_min", "confidence_mean", "line_count",
})
_OCR_ENGINE = "tesseract"
_OCR_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_OCR_MIN_CONFIDENCE = 70
_OCR_MAX_LINES = 80


def _validated_ocr_provenance(value):
    """Validate and copy value-free local OCR provenance before exposing it."""
    if type(value) is not dict or set(value) != _OCR_PROVENANCE_KEYS:
        raise SourceError("SOURCE_PAYLOAD_INVALID")
    engine = value["engine"]
    digest = value["input_sha256"]
    confidence_min = value["confidence_min"]
    confidence_mean = value["confidence_mean"]
    line_count = value["line_count"]
    if (engine != _OCR_ENGINE or type(digest) is not str
            or not _OCR_SHA256.fullmatch(digest)):
        raise SourceError("SOURCE_PAYLOAD_INVALID")
    if (type(confidence_min) is not int or type(confidence_mean) is not int
            or not 0 <= confidence_min <= 100
            or not 0 <= confidence_mean <= 100
            or confidence_min < _OCR_MIN_CONFIDENCE
            or confidence_mean < confidence_min):
        raise SourceError("SOURCE_PAYLOAD_INVALID")
    if (type(line_count) is not int
            or not 1 <= line_count <= _OCR_MAX_LINES):
        raise SourceError("SOURCE_PAYLOAD_INVALID")
    return {
        "engine": engine,
        "input_sha256": digest,
        "confidence_min": confidence_min,
        "confidence_mean": confidence_mean,
        "line_count": line_count,
    }


def _roles(node) -> frozenset[str]:
    return frozenset(str(node.get("role", "")).casefold().split())


def _is_card(node) -> bool:
    return node.name == "article" or "article" in _roles(node)


def _strip_hidden(soup) -> None:
    """Match the accessibility tree by excluding content hidden from users."""
    for element in list(soup.find_all(True)):
        if getattr(element, "decomposed", False) or element.parent is None:
            continue
        aria_hidden = element.get("aria-hidden")
        style = element.get("style")
        if (element.has_attr("hidden")
                or element.name in {"script", "style", "noscript", "template"}
                or (isinstance(aria_hidden, str)
                    and aria_hidden.strip().casefold() == "true")
                or (isinstance(style, str) and _HIDDEN_STYLE.search(style))):
            element.decompose()


def _clean(value: object, limit: int) -> str:
    """Return bounded plain accessible text, preserving over-limit detection."""
    text = BeautifulSoup(str(value)[:2_000_000], "html.parser")
    text = " ".join(text.get_text(" ", strip=True).split())
    return text[:limit + 1]


def _accessible(value: object, limit: int) -> str:
    """Read an explicit aria-label or the element's rendered text."""
    if hasattr(value, "get"):
        label = value.get("aria-label")
        if isinstance(label, str) and label.strip():
            return _clean(label, limit)
    return _clean(value, limit)


def _normalize_label(node) -> str:
    return _accessible(node, 200).strip().rstrip(":").strip().casefold()


def _classify(label: str) -> str | None:
    if label in _EMPLOYER_LABELS:
        return "employer"
    if label in _DESCRIPTION_LABELS:
        return "description"
    if label in _IDENTIFIER_LABELS:
        return "identifier"
    if label in _LOCATION_LABELS:
        return "location"
    return None


def _field_pairs(card) -> list[tuple]:
    """Collect adjacent term/definition pairs inside one card.

    Native description-list terms/definitions and explicit ARIA term/definition
    roles use the same strict adjacent 1:1 pairing. Orphans, repeats and
    ambiguous ordering fail closed.
    """
    pairs = []
    seen = set()
    for container in (card, *card.find_all(True)):
        if id(container) in seen:
            continue
        seen.add(id(container))
        pending = None
        for child in container.children:
            if getattr(child, "name", None) is None:
                continue
            roles = _roles(child)
            is_term = child.name == "dt" or "term" in roles
            is_definition = child.name == "dd" or "definition" in roles
            if is_term:
                if pending is not None:
                    raise SourceError("SOURCE_PAYLOAD_INVALID")
                pending = child
            elif is_definition:
                if pending is None:
                    raise SourceError("SOURCE_PAYLOAD_INVALID")
                pairs.append((pending, child))
                pending = None
            elif pending is not None:
                raise SourceError("SOURCE_PAYLOAD_INVALID")
        if pending is not None:
            raise SourceError("SOURCE_PAYLOAD_INVALID")
    return pairs


def _required_text(value: str, limit: int, *, non_empty: bool = True) -> str:
    if (non_empty and not value) or len(value) > limit:
        raise SourceError("SOURCE_PAYLOAD_INVALID")
    return value


def _accessibility_dom_postings(content: str, page_url: str, origin: str,
                                *, ocr_text_by_card=None,
                                ocr_provenance_by_card=None) -> list[dict]:
    """Extract job postings from explicit accessible DOM semantics only.

    Returns an empty list when the page has no semantically explicit job card;
    callers treat that as an uninterpretable page rather than an empty
    complete inventory. Any present card that is malformed or ambiguous fails
    the whole page closed.
    """
    if not isinstance(content, str) or len(content.encode("utf-8")) > MAX_DOCUMENT_BYTES:
        raise SourceError("SOURCE_PAYLOAD_INVALID")
    soup = BeautifulSoup(content, "html.parser")
    _strip_hidden(soup)
    cards = [node for node in soup.find_all(True) if _is_card(node)]
    if not cards:
        return []
    if len(cards) > _MAX_ITEMS_PER_PAGE:
        raise SourceError("BROWSER_ITEM_LIMIT")
    card_ids = {id(card) for card in cards}
    for card in cards:
        parent = card.parent
        while parent is not None:
            if id(parent) in card_ids:
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            parent = parent.parent

    postings = []
    identities = set()
    urls = set()
    for card_index, card in enumerate(cards):
        headings = [
            node for node in card.find_all(True)
            if node.name in _HEADING_TAGS or "heading" in _roles(node)
        ]
        if len(headings) != 1:
            raise SourceError("SOURCE_PAYLOAD_INVALID")
        title = _required_text(_accessible(headings[0], 500), 500)

        fields = {}
        for term, definition in _field_pairs(card):
            category = _classify(_normalize_label(term))
            if category is None:
                continue
            if category in fields:
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            fields[category] = definition
        if "employer" not in fields or "description" not in fields:
            raise SourceError("SOURCE_PAYLOAD_INVALID")

        company = _required_text(
            _accessible(fields["employer"], 200), 200,
        )
        description_value = fields["description"]
        description_label = description_value.get("aria-label")
        if isinstance(description_label, str) and description_label.strip():
            description = structured_text(description_label)
        else:
            description = structured_text(str(description_value))
        ocr_provenance = None
        if not description:
            images = description_value.find_all("img")
            if len(images) != 1:
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            image = images[0]
            # A referenced name may live outside the card. Do not attest
            # absence when its accessible text cannot be isolated here.
            if (description_value.has_attr("aria-labelledby")
                    or description_value.has_attr("aria-describedby")
                    or description_value.select_one("[aria-labelledby], [aria-describedby]")):
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            if any(node is not image and node.get("aria-label", "").strip()
                   for node in description_value.find_all(True)):
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            for attr in ("aria-label", "alt", "title"):
                label = image.get(attr)
                if isinstance(label, str) and label.strip():
                    description = _required_text(structured_text(label), 50_000)
                    break
        if not description:
            ocr_text = (ocr_text_by_card or {}).get(card_index)
            if not isinstance(ocr_text, str) or not ocr_text.strip():
                raise OcrFallbackRequired(card_index, len(cards))
            description = structured_text(ocr_text)
            if not description:
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            ocr_provenance = (ocr_provenance_by_card or {}).get(card_index)
            if type(ocr_provenance) is not dict:
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            ocr_provenance = _validated_ocr_provenance(ocr_provenance)
        if not description or len(description) > 50_000:
            raise SourceError("SOURCE_PAYLOAD_INVALID")

        location = "Unknown"
        if "location" in fields:
            location = _required_text(
                _accessible(fields["location"], 1000), 1000,
            )

        anchors = card.find_all("a", href=True)
        if len(anchors) != 1:
            raise SourceError("SOURCE_PAYLOAD_INVALID")
        anchor = anchors[0]
        _required_text(_accessible(anchor, 2000), 2000)
        href = anchor.get("href")
        if (not isinstance(href, str) or not href or href != href.strip()
                or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in href)):
            raise SourceError("SOURCE_PAYLOAD_INVALID")
        job_url = _join_url(page_url, href)
        try:
            parsed = urlsplit(job_url)
        except ValueError:
            raise SourceError("SOURCE_PAYLOAD_INVALID") from None
        if (len(job_url) > 2048 or parsed.path in {"", "/"} or parsed.fragment
                or _origin_from_url(job_url) != origin
                or parsed.username is not None or parsed.password is not None):
            raise SourceError("SOURCE_PAYLOAD_INVALID")

        identifier = job_url
        if "identifier" in fields:
            identifier = _required_text(
                _accessible(fields["identifier"], 256), 256,
            )
        if identifier in identities or job_url in urls:
            raise SourceError("SOURCE_PAYLOAD_INVALID")
        identities.add(identifier)
        urls.add(job_url)
        posting = {
            "@type": "JobPosting", "title": title,
            "hiringOrganization": {"@type": "Organization", "name": company},
            "description": description, "identifier": identifier,
            "url": job_url, "jobLocation": location, "datePosted": "",
        }
        if ocr_provenance is not None:
            posting["_ocr_provenance"] = ocr_provenance
        postings.append(posting)
    return postings


class AccessibilityDomCollection(BrowserCollection):
    """Accessibility/DOM interpretation strategy inside the guarded browser."""

    _provider_name = "accessibility"

    def capabilities(self):
        return SourceCapabilities(CollectionStrategy.ACCESSIBILITY,
                                  frozenset({SourceCapability.DISCOVERY}))

    def _page_postings(self, content: str, script_values, page_url: str,
                       *, page=None, page_call=None) -> list[dict]:
        try:
            return _accessibility_dom_postings(content, page_url, self.origin)
        except OcrFallbackRequired as fallback:
            if page is None or not callable(page_call):
                raise SourceError("SOURCE_PAYLOAD_INVALID") from None
            self.check()
            selector = page.locator("article, [role~='article' i]")
            if page_call(selector, "count") != fallback.card_count:
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            card = page_call(selector, "nth", fallback.card_index)
            # Never import headings, links or another job's text into the
            # description. Reject ambiguous, unloaded or oversized images
            # before allocating a screenshot, and reject DOM changes.
            image = page_call(card, "locator", "dd img, [role~='definition' i] img")
            if page_call(image, "count") != 1:
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            verify_image = """(img, html) => {
                const {width, height} = img.getBoundingClientRect();
                return img.complete && img.naturalWidth > 0 && getComputedStyle(img).visibility === 'visible' &&
                    width >= 1 && height >= 1 && width <= 2400 && height <= 2400 &&
                    width * height <= 4000000 && document.documentElement.outerHTML === html;
            }"""
            if page_call(image, "evaluate", verify_image, content) is not True:
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            screenshot = page_call(image, "screenshot", type="png")
            if page_call(image, "evaluate", verify_image, content) is not True:
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            self.check()
            from services.applications.form_ocr import (
                recognize_source_image, validate_form_ocr_result,
            )
            result = recognize_source_image(
                screenshot,
                source_id=self.tenant,
                page_url=page_url,
                card_index=fallback.card_index,
                check=self.check,
            )
            try:
                result = validate_form_ocr_result(result)
            except ValueError:
                raise SourceError("SOURCE_PAYLOAD_INVALID") from None
            if (result["reason"] != "OCR_TEXT_REVIEW_REQUIRED"
                    or result["confidence_min"] is None
                    or result["confidence_min"] < 70
                    or result["truncated"] or result["redacted"]
                    or not result["invoked"]):
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            if (type(screenshot) is not bytes or not screenshot
                    or result["input_sha256"] != hashlib.sha256(
                        screenshot,
                    ).hexdigest()):
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            lines = result["lines"]
            if not lines:
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            recognized = "\n".join(
                line["text"] for line in lines)
            if not recognized.strip():
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            provenance = {
                "engine": result["engine"],
                "input_sha256": result["input_sha256"],
                "confidence_min": result["confidence_min"],
                "confidence_mean": result["confidence_mean"],
                "line_count": result["line_count"],
            }
            provenance = _validated_ocr_provenance(provenance)
            try:
                return _accessibility_dom_postings(
                    content,
                    page_url,
                    self.origin,
                    ocr_text_by_card={fallback.card_index: recognized},
                    ocr_provenance_by_card={fallback.card_index: provenance},
                )
            except OcrFallbackRequired:
                # One bounded OCR invocation per page; never cascade into a
                # second image or use the first card's text for another job.
                raise SourceError("SOURCE_PAYLOAD_INVALID") from None

    def normalize(self, raw: dict) -> dict:
        """Persist validated value-free OCR provenance with its normalized job."""
        normalized = super().normalize(raw)
        if type(raw) is dict and "ocr_provenance" in raw:
            normalized["attributes"]["ocr_provenance"] = _validated_ocr_provenance(
                raw["ocr_provenance"]
            )
        return normalized
