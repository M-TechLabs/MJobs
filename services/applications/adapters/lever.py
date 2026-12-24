"""Review-first capability boundary for public Lever application routes.

Implemented surface: exact HTTPS job-route normalization on the allow-listed
``jobs.lever.co`` and ``jobs.eu.lever.co`` hosts (optional ``/apply`` alias,
tracking query stripped), bounded local static markup analysis, inherited
value-free loaded-DOM analysis and native validity checks, and loopback-only
fixture document selection. Capabilities declare route normalization, form
metadata extraction, human review for uncertainty, and mock fixture upload as
true.

Limitations: public autofill, public document upload, live form interaction,
submission, and confirmation are unsupported and declared false. Unknown,
custom, sensitive, credential, ambiguous, challenge-protected, malformed,
multi-form, or unsupported-control forms always stop for human review; no
applicant values or prompt copy are returned. This module performs no network
request, browser navigation, credential handling, or anti-bot/access-control
circumvention. Owned-fixture field fill and dry-run receipts live in the
separate fixture execution boundary and are limited to synthetic loopback
fixtures; external submission remains unsupported.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from urllib.parse import urlsplit

from services.applications.adapters.contact_prompts import prompt_signals_known
from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter


_LEVER_HOSTS = {"jobs.lever.co", "jobs.eu.lever.co"}
_TENANT = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}\Z", re.I | re.ASCII)
_REQUISITION = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z",
    re.I,
)
_KNOWN_CONTACT_FIELDS = {
    "address", "city", "country", "cover letter", "cv", "email", "email address",
    "family name", "first name", "full name", "github", "github profile", "given name",
    "last name", "linkedin", "linkedin profile", "linkedin url", "location", "mobile",
    "mobile phone", "name", "personal website", "phone", "phone number", "phone type",
    "portfolio", "postal code", "preferred name", "resume", "state", "surname", "website",
    "zip code",
}
_CONTACT_INPUT_TYPES = {
    "text", "email", "tel", "url", "number", "date", "datetime-local", "time",
    "month", "week", "search", "checkbox", "radio",
}


def _supported_contact_control(field) -> bool:
    """Reject free-form and non-contact controls for unattended review.

    The analyzer always supplies a tag; handwritten legacy predicate inputs
    without one keep name/id-only behavior. A visible label cannot make a
    textarea, file upload, hidden input, submit button, or unknown control type
    eligible for review-free handling.
    """
    if not isinstance(field, Mapping):
        return False
    tag = field.get("tag")
    if tag is None:
        return True
    if not isinstance(tag, str):
        return False
    normalized_tag = tag.casefold()
    if normalized_tag not in {"input", "select"}:
        return False
    input_type = field.get("input_type")
    if normalized_tag == "select":
        return input_type is None
    if input_type is None:
        return True
    return (isinstance(input_type, str)
            and input_type.casefold() in _CONTACT_INPUT_TYPES)


def _known_contact_field(field) -> bool:
    """Accept only recognizable contact/document prompts for unattended review.

    Non-empty accessible prompts (visible label, aria-label, or placeholder)
    are authoritative over familiar names and ids. Every non-empty prompt
    signal must be a known contact prompt, so a custom or non-ASCII prompt
    requires review even when another prompt or a name/id resembles a known
    contact token such as ``email``.
    """
    if not isinstance(field, Mapping):
        return False
    labels = field.get("labels")
    has_visible_label = (
        (isinstance(labels, str) and bool(labels.strip()))
        or (isinstance(labels, list) and any(
            isinstance(label, str) and label.strip() for label in labels))
    )
    if has_visible_label:
        # Visible labels cannot override custom aria-label or placeholder prompts.
        return prompt_signals_known(field, _KNOWN_CONTACT_FIELDS) is True
    tag = field.get("tag")
    if isinstance(tag, str) and tag.casefold() == "textarea":
        # Free-form fields are custom questions even when their id looks familiar.
        return False
    prompt_state = prompt_signals_known(
        field, _KNOWN_CONTACT_FIELDS, ("aria_label", "placeholder")
    )
    if prompt_state is not None:
        return prompt_state
    for key in ("name", "id"):
        values = field.get(key)
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list):
            continue
        if any(isinstance(value, str) and not value.isascii() for value in values):
            return False
        for value in values:
            if isinstance(value, str):
                normalized = re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
                if normalized in _KNOWN_CONTACT_FIELDS:
                    return True
    return False


class LeverApplicationAdapter(GreenhouseApplicationAdapter):
    """Recognize Lever job routes and reuse safe, review-first form inspection."""

    provider = "lever"

    # Owned-fixture actions this adapter claims; kept out of capabilities() so the
    # frozen seven-key confidence contract (adapter_confidence.py) stays unchanged.
    owned_fixture_actions = frozenset({"field_fill", "confirmation"})

    def capabilities(self) -> dict[str, bool]:
        """Return only behavior implemented and safe in this adapter slice."""
        return {
            "route_normalization": True,
            "form_metadata_extraction": True,
            "human_review_for_uncertainty": True,
            "mock_fixture_upload": True,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        }

    def normalize_route(self, route: Mapping) -> dict | None:
        """Normalize an allowlisted Lever job URL; reject all other URL shapes."""
        if not isinstance(route, Mapping):
            return None
        provider = route.get("provider")
        url = route.get("url")
        if not isinstance(provider, str) or provider.casefold() != self.provider:
            return None
        if (not isinstance(url, str) or not url or len(url) > 2048
                or url != url.strip() or "\\" in url
                or any(ord(char) < 32 for char in url)):
            return None
        try:
            parsed = urlsplit(url)
            # Accessing .port also rejects malformed port values. Lever routes
            # accept no explicit port, including an explicit default HTTPS port.
            port = parsed.port
        except ValueError:
            return None
        if not parsed.netloc.isascii():
            return None
        host = parsed.hostname or ""
        if not host.isascii():
            return None
        if (parsed.scheme.casefold() != "https"
                or host.casefold() not in _LEVER_HOSTS
                or parsed.username is not None or parsed.password is not None
                or port is not None or parsed.fragment):
            return None

        parts = parsed.path.split("/")
        if len(parts) not in (3, 4) or parts[0] != "" or (len(parts) == 4 and parts[3] != "apply"):
            return None
        tenant, requisition = parts[1], parts[2]
        if not _TENANT.fullmatch(tenant) or not _REQUISITION.fullmatch(requisition):
            return None
        tenant = tenant.casefold()
        requisition = requisition.casefold()
        # Lever's global and EU hosts identify separate instances. Preserve
        # the allowlisted origin in review fingerprints and worker fetches.
        host = host.casefold()
        supplied_tenant = route.get("tenant")
        supplied_requisition = route.get("requisition")
        regional_tenant = ('eu' if host == 'jobs.eu.lever.co' else 'global') + ':' + tenant
        if supplied_tenant is not None and (
                not isinstance(supplied_tenant, str)
                or not supplied_tenant.isascii()
                or supplied_tenant.casefold() not in {tenant, regional_tenant}):
            return None
        if supplied_requisition is not None and (
                not isinstance(supplied_requisition, str)
                or supplied_requisition.casefold() != requisition):
            return None
        return {
            "provider": self.provider,
            "tenant": regional_tenant if supplied_tenant and ':' in supplied_tenant else tenant,
            "requisition": requisition,
            "url": f"https://{host}/{tenant}/{requisition}",
        }

    @staticmethod
    def requires_human_review(analysis) -> bool:
        """Require review for custom prompts as well as sensitive or ambiguous fields."""
        if (not isinstance(analysis, Mapping) or analysis.get("status") != "PASS"
                or not isinstance(analysis.get("fields"), list)
                or not analysis["fields"]):
            return True
        for field in analysis["fields"]:
            if (not isinstance(field, Mapping)
                    or field.get("ambiguous") is not False
                    or field.get("sensitivity") != "STANDARD"
                    or not _known_contact_field(field)
                    or not _supported_contact_control(field)):
                return True
        return False
