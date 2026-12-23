"""Review-first route and form metadata boundary for SmartRecruiters.

Implemented surface: exact HTTPS job-route normalization on
jobs.smartrecruiters.com, allowlisted-origin loaded-DOM inspection through the
shared value-free form analyzer, fixed challenge-marker refusal, and a
human-review predicate that accepts only known standard contact controls.
Unknown, custom, sensitive, credential, ambiguous, malformed, or
challenge-protected forms always stop for human review; no control values or
applicant values are returned.

Limitations: static HTML analysis is deliberately unavailable
(DOM_INSPECTION_REQUIRED) because SmartRecruiters forms require computed DOM
context and challenge observations. Public autofill, document upload, fixture
upload, live form interaction, submission, and confirmation are unsupported and
declared false. This module performs no network request, browser navigation,
credential handling, or anti-bot/access-control circumvention.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from urllib.parse import urlsplit

from services.applications.form_analysis import analyze_form_page, count_page_selector
from workers.operations import (
    OperationCancelled, OperationControlUnavailable, OperationTimedOut,
)


_HOST = "jobs.smartrecruiters.com"
_TENANT = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}\Z", re.I | re.ASCII)
_JOB_PATH = re.compile(
    r"([0-9]{8,20})(?:-([a-z0-9][a-z0-9_-]{0,159}))?\Z", re.I | re.ASCII
)
_CHALLENGE_SELECTOR = (
    'iframe[src*="captcha" i], iframe[src*="challenges.cloudflare.com" i], '
    'iframe[src*="arkoselabs.com" i], iframe[src*="funcaptcha" i], '
    '[class*="captcha" i], [id*="captcha" i], [name*="captcha" i], [data-sitekey], '
    '[class*="hcaptcha" i], [id*="hcaptcha" i], '
    '[class*="turnstile" i], [id*="turnstile" i], '
    '[data-datadome], [class*="datadome" i], [id*="datadome" i], '
    '[id*="geetest" i], [class*="geetest" i], '
    '[id*="arkose-container" i], [class*="arkose-container" i], '
    '[id*="cf-chl-" i], [class*="cf-chl-" i], [data-cf-chl]'
)
_KNOWN_CONTACT_FIELDS = frozenset({
    "address", "city", "country", "cover letter", "cv", "email", "email address",
    "family name", "first name", "full name", "github", "github profile", "given name",
    "last name", "linkedin", "linkedin profile", "linkedin url", "location", "mobile",
    "mobile phone", "name", "personal website", "phone", "phone number", "phone type",
    "portfolio", "postal code", "preferred name", "resume", "state", "surname",
    "website", "zip code",
})
_SAFE_INPUT_TYPES = frozenset({
    "text", "email", "tel", "url", "number", "date", "datetime-local", "time",
    "month", "week", "search", "checkbox", "radio",
})


def _known_contact_field(field: Mapping) -> bool:
    """Accept only recognizable standard contact controls for unattended review."""
    tag = field.get("tag")
    if not isinstance(tag, str):
        return False
    normalized_tag = tag.casefold()
    input_type = field.get("input_type")
    if normalized_tag == "input":
        if (not isinstance(input_type, str)
                or input_type.casefold() not in _SAFE_INPUT_TYPES):
            return False
    elif normalized_tag == "select":
        if input_type is not None:
            return False
    else:
        # Free-form text areas and unknown controls always need a person.
        return False

    labels = field.get("labels")
    visible_labels = []
    if isinstance(labels, list):
        if any(isinstance(label, str) and not label.isascii() for label in labels):
            return False
        visible_labels = [
            re.sub(r"[^a-z0-9]+", " ", label.casefold()).strip()
            for label in labels if isinstance(label, str) and label.strip()
        ]
    if visible_labels:
        return all(label in _KNOWN_CONTACT_FIELDS for label in visible_labels)
    for key in ("name", "id", "placeholder"):
        values = field.get(key)
        if isinstance(values, str):
            values = [values]
        if isinstance(values, list) and any(
                isinstance(value, str) and not value.isascii() for value in values):
            return False
    aria_label = field.get("aria_label")
    if isinstance(aria_label, str) and aria_label.strip():
        if not aria_label.isascii():
            return False
        normalized_aria = re.sub(r"[^a-z0-9]+", " ", aria_label.casefold()).strip()
        return normalized_aria in _KNOWN_CONTACT_FIELDS
    if isinstance(aria_label, list):
        aria_labels = [
            item for item in aria_label if isinstance(item, str) and item.strip()
        ]
        if len(aria_labels) != len(aria_label) or any(
                not item.isascii() for item in aria_labels):
            return False
        if aria_labels:
            return all(
                re.sub(r"[^a-z0-9]+", " ", item.casefold()).strip()
                in _KNOWN_CONTACT_FIELDS
                for item in aria_labels
            )
    elif aria_label is not None and not isinstance(aria_label, str):
        return False
    for key in ("name", "id", "placeholder"):
        values = field.get(key)
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list):
            continue
        for value in values:
            if isinstance(value, str):
                if not value.isascii():
                    return False
                normalized = re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
                if normalized in _KNOWN_CONTACT_FIELDS:
                    return True
    return False


class SmartRecruitersApplicationAdapter:
    """Recognize SmartRecruiters job routes and inspect forms without acting."""

    provider = "smartrecruiters"

    def capabilities(self) -> dict[str, bool]:
        """Declare only route recognition and value-free review support."""
        return {
            "route_normalization": True,
            "form_metadata_extraction": True,
            "human_review_for_uncertainty": True,
            "mock_fixture_upload": False,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        }

    def normalize_route(self, route: Mapping) -> dict | None:
        """Normalize a canonical HTTPS SmartRecruiters job URL or reject it."""
        if not isinstance(route, Mapping):
            return None
        provider, url = route.get("provider"), route.get("url")
        if (not isinstance(provider, str) or not provider.isascii()
                or provider.casefold() != self.provider):
            return None
        if not isinstance(url, str) or not url or len(url) > 2048:
            return None
        if ("\\" in url
                or any(ord(character) <= 0x20 or ord(character) == 0x7f
                       for character in url)):
            return None
        try:
            parsed = urlsplit(url)
            if not parsed.netloc.isascii() or not parsed.path.isascii():
                return None
            port = parsed.port
        except ValueError:
            return None
        if (parsed.scheme.casefold() != "https"
                or (parsed.hostname or "").casefold() != _HOST
                or parsed.username is not None or parsed.password is not None
                or port not in (None, 443) or parsed.fragment):
            return None
        parts = parsed.path.split("/")
        if len(parts) != 3 or parts[0] != "":
            return None
        tenant, job_path = parts[1], parts[2]
        match = _JOB_PATH.fullmatch(job_path)
        if not _TENANT.fullmatch(tenant) or match is None:
            return None
        tenant = tenant.casefold()
        requisition, slug = match.groups()
        supplied_tenant = route.get("tenant")
        supplied_requisition = route.get("requisition")
        if supplied_tenant is not None and (
                not isinstance(supplied_tenant, str)
                or not supplied_tenant.isascii()
                or supplied_tenant.casefold() != tenant):
            return None
        if supplied_requisition is not None and (
                not isinstance(supplied_requisition, str)
                or not supplied_requisition.isascii()
                or supplied_requisition != requisition):
            return None
        canonical_path = requisition + (f"-{slug}" if slug else "")
        return {
            "provider": self.provider,
            "tenant": tenant,
            "requisition": requisition,
            "url": f"https://{_HOST}/{tenant}/{canonical_path}",
        }

    def analyze_page(self, page, *, check=None) -> dict:
        """Inspect one allowlisted-origin page without reading control values."""
        if check is not None:
            check()
        try:
            raw_url = page.url
        except AttributeError:
            return self._unknown("UNTRUSTED_FORM_ORIGIN")
        if (not isinstance(raw_url, str) or not raw_url or not raw_url.isascii()
                or "\\" in raw_url
                or any(ord(character) <= 0x20 or ord(character) == 0x7f
                       for character in raw_url)):
            return self._unknown("UNTRUSTED_FORM_ORIGIN")
        try:
            parsed = urlsplit(raw_url)
            port = parsed.port
        except (AttributeError, TypeError, ValueError):
            return self._unknown("UNTRUSTED_FORM_ORIGIN")
        if (parsed.scheme.casefold() != "https"
                or (parsed.hostname or "").casefold() != _HOST
                or parsed.username is not None or parsed.password is not None
                or port not in (None, 443)):
            return self._unknown("UNTRUSTED_FORM_ORIGIN")
        try:
            challenge_present = count_page_selector(
                page, _CHALLENGE_SELECTOR, check=check
            ) > 0
        except (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
            # Preserve durable stop/control failures instead of returning form metadata.
            raise
        except Exception:
            if check is not None:
                check()
            return self._unknown("CHALLENGE_CHECK_UNAVAILABLE")
        if check is not None:
            check()
        if challenge_present:
            return self._unknown("CHALLENGE_PROTECTED_FORM")
        if check is not None:
            return analyze_form_page(page, check=check)
        return analyze_form_page(page)

    @staticmethod
    def _unknown(reason: str) -> dict:
        return {"status": "UNKNOWN", "reason": reason, "fields": []}

    @staticmethod
    def requires_human_review(analysis) -> bool:
        """Fail closed for malformed, uncertain, ambiguous, sensitive, or custom fields."""
        if (not isinstance(analysis, Mapping) or analysis.get("status") != "PASS"
                or not isinstance(analysis.get("fields"), list)
                or not analysis["fields"]):
            return True
        return any(
            not isinstance(field, Mapping)
            or field.get("ambiguous") is not False
            or field.get("sensitivity") != "STANDARD"
            or not _known_contact_field(field)
            for field in analysis["fields"]
        )
