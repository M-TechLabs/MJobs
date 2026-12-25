"""Review-first route and form metadata support for Recruitee postings.

This adapter recognizes tenant-hosted public job routes (including the
``/c/new`` application alias) and delegates form inspection to the shared
value-free analyzer. Field fill and confirmation inspection are limited to
explicitly owned synthetic fixtures; it cannot interact with public forms,
upload documents, or submit applications.
"""
from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from urllib.parse import urlsplit

from services.applications.adapters.greenhouse import (
    GreenhouseApplicationAdapter, file_controls_browser_visible,
    fixture_receipt_path, owned_fixture_review_required,
)
from services.applications.form_analysis import (
    call_bounded_browser_operation,
    count_page_selector,
)
from workers.operations import (
    OperationCancelled,
    OperationControlUnavailable,
    OperationTimedOut,
)

_TENANT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z", re.I)
_JOB_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,118}[a-z0-9])?\Z", re.I)
_KNOWN_FIELDS = {
    "address", "city", "country", "cover letter", "cv", "email", "email address",
    "family name", "first name", "full name", "github", "github profile", "given name",
    "last name", "linkedin", "linkedin profile", "linkedin url", "location", "mobile",
    "mobile phone", "name", "personal website", "phone", "phone number", "portfolio",
    "postal code", "preferred name", "resume", "state", "surname", "website", "zip code",
    "your email address", "your phone number",
}
_CHALLENGE = re.compile(r"\b(captcha|recaptcha|hcaptcha|turnstile|challenge|verification)\b", re.I)
_PROMPT_KEYS = ("labels", "aria_label", "placeholder")


def _normalized_metadata(value) -> str:
    """Normalize analyzer metadata without reading DOM control values."""
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip() if isinstance(value, str) else ""


def _prompt_signals(field: Mapping) -> list:
    """Collect every non-empty accessible prompt signal for one field."""
    signals = []
    for key in _PROMPT_KEYS:
        value = field.get(key)
        if isinstance(value, str):
            values = [value]
        elif isinstance(value, list):
            values = value
        elif value is None:
            values = ()
        else:
            values = [value]
        for item in values:
            if isinstance(item, str):
                if item.strip():
                    signals.append(item)
            elif item is not None:
                signals.append(item)
    return signals


class RecruiteeApplicationAdapter(GreenhouseApplicationAdapter):
    """Recognize Recruitee job routes and expose conservative form review."""

    provider = "recruitee"

    # Owned-fixture actions this adapter claims; kept out of capabilities() so the
    # frozen seven-key confidence contract (adapter_confidence.py) stays unchanged.
    owned_fixture_actions = frozenset({"field_fill", "confirmation"})

    def capabilities(self) -> dict[str, bool]:
        return {
            "route_normalization": True,
            "form_metadata_extraction": True,
            "human_review_for_uncertainty": True,
            "mock_fixture_upload": True,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        }

    @staticmethod
    def _require_owned_fixture_page(page):
        """Restrict fixture actions to the exact local Recruitee fixture path."""
        try:
            parsed = urlsplit(page.url)
            host = parsed.hostname
            loopback = host == "localhost"
            if host:
                try:
                    loopback = loopback or ipaddress.ip_address(host).is_loopback
                except ValueError:
                    pass
        except (AttributeError, ValueError):
            loopback = False
            parsed = None
        if (parsed is None or parsed.scheme != "http" or not loopback
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment
                or not re.fullmatch(r"/ats/native/recruitee/[A-Za-z0-9_-]{1,80}(?:/confirmation)?",
                                    parsed.path)):
            raise ValueError("RECRUITEE_OWNED_FIXTURE_REQUIRED")

    def _review_required_for_page(self, page, analysis) -> bool:
        """Strict public gate; owned Recruitee fixtures alone accept document fields."""
        try:
            self._require_owned_fixture_page(page)
        except ValueError:
            return self.requires_human_review(analysis)
        if not file_controls_browser_visible(page, analysis):
            return True
        return owned_fixture_review_required(self, analysis)

    def fill_mock_fixture_fields(self, page, analysis, approved_values, *, check=None):
        """Fill only explicitly supplied standard controls on an owned fixture.

        Public Recruitee pages remain read-only. The caller supplies the exact
        reviewed values; this method accepts no custom questions, file controls,
        ambiguous fields, or stale form analysis.
        """
        if check is not None:
            check()
        self._require_owned_fixture_page(page)
        current = self.analyze_page(page, check=check)
        if current != analysis or owned_fixture_review_required(self, current):
            raise ValueError("RECRUITEE_FORM_REQUIRES_HUMAN_REVIEW")
        fields = current.get("fields")
        if not isinstance(approved_values, dict) or not approved_values:
            raise ValueError("RECRUITEE_REVIEWED_VALUES_INVALID")
        allowed = {}
        for field in fields:
            if field.get("tag") == "input" and field.get("input_type") == "file":
                continue
            field_id = field.get("id")
            if (field.get("tag") != "input"
                    or field.get("input_type") not in {"text", "email", "tel"}
                    or not isinstance(field_id, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", field_id)
                    or field_id in allowed):
                raise ValueError("RECRUITEE_REVIEWED_CONTROL_UNSUPPORTED")
            allowed[field_id] = field
        if set(approved_values) != set(allowed) or any(
                not isinstance(value, str) or not value or len(value) > 2000
                for value in approved_values.values()):
            raise ValueError("RECRUITEE_REVIEWED_VALUES_INVALID")

        for field_id in sorted(allowed):
            if check is not None:
                check()
            control = page.locator(f'form input[id="{field_id}"]')
            if count_page_selector(page, f'input[id="{field_id}"]', check=check,
                                   scope_selector="form") != 1:
                raise ValueError("RECRUITEE_REVIEW_STALE")
            value = approved_values[field_id]
            call_bounded_browser_operation(page, control, "fill", value, check=check)
            actual = call_bounded_browser_operation(page, control, "input_value", check=check)
            if actual != value:
                raise ValueError("RECRUITEE_ANSWER_READBACK_MISMATCH")
        validation = self.validate_page(page, current, check=check)
        if validation.get("status") != "PASS":
            raise ValueError("RECRUITEE_REQUIRED_FIELDS_INVALID")
        return {"status": "FILLED", "field_count": len(allowed)}

    def detect_mock_fixture_confirmation(self, page, *, check=None):
        """Read an explicit synthetic receipt marker on an owned fixture page."""
        if check is not None:
            check()
        self._require_owned_fixture_page(page)
        if not fixture_receipt_path(page):
            return {"status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_NOT_RECEIPT_PATH"}
        selector = '[data-recruitee-fixture-confirmation="true"]'
        matches = count_page_selector(page, selector, check=check)
        if matches != 1:
            return {"status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_UNAVAILABLE"}
        marker = page.locator(selector)
        visible = call_bounded_browser_operation(page, marker, "is_visible", check=check)
        reference = call_bounded_browser_operation(
            page, marker, "get_attribute", "data-confirmation-reference", check=check,
        )
        if (visible is not True or not isinstance(reference, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", reference)):
            return {"status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_INVALID"}
        return {"status": "CONFIRMED_FIXTURE", "reference": reference}

    def analyze_page(self, page, *, check=None) -> dict:
        """Use shared safe extraction and fail closed when challenge widgets exist."""
        analysis = super().analyze_page(page, check=check)
        if check is not None:
            check()
        selector = (
            'iframe[src*="captcha" i], iframe[src*="challenge" i], '
            '[id*="captcha" i], [class*="captcha" i], [name*="captcha" i], '
            '[id*="challenge" i], [class*="challenge" i], [data-sitekey]'
        )
        try:
            if count_page_selector(page, selector, check=check):
                return {"status": "UNKNOWN", "reason": "CHALLENGE_PRESENT", "fields": []}
        except (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
            # Keep durable cancellation, deadline, and control failures distinct.
            raise
        except Exception:
            if check is not None:
                check()
            return {"status": "UNKNOWN", "reason": "CHALLENGE_CHECK_UNAVAILABLE", "fields": []}
        if check is not None:
            check()
        return analysis

    def normalize_route(self, route: Mapping) -> dict | None:
        """Normalize https://<tenant>.recruitee.com/o/<job-slug> routes.

        The optional ``/c/new`` application suffix is accepted as an alias and
        canonicalized back to the posting route; every other path is rejected.
        """
        if not isinstance(route, Mapping):
            return None
        provider, url = route.get("provider"), route.get("url")
        if not isinstance(provider, str) or provider.casefold() != self.provider:
            return None
        if (not isinstance(url, str) or not url or len(url) > 2048
                or url != url.strip() or "\\" in url
                or any(ord(char) < 32 for char in url)):
            return None
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return None
        if not parsed.netloc.isascii():
            return None
        raw_host = parsed.hostname
        if not raw_host or not raw_host.isascii():
            return None
        host = raw_host.casefold()
        suffix = ".recruitee.com"
        if (parsed.scheme.casefold() != "https" or not host.endswith(suffix)
                or parsed.username is not None or parsed.password is not None
                or port not in (None, 443) or parsed.fragment):
            return None
        tenant = host[:-len(suffix)]
        if not _TENANT.fullmatch(tenant):
            return None
        parts = parsed.path.split("/")
        if len(parts) == 5 and parts[3] == "c" and parts[4] == "new":
            parts = parts[:3]
        if (len(parts) != 3 or parts[0] != "" or parts[1] != "o"
                or not _JOB_SLUG.fullmatch(parts[2])):
            return None
        slug = parts[2].casefold()
        supplied_tenant, supplied_requisition = route.get("tenant"), route.get("requisition")
        if supplied_tenant is not None and (
                not isinstance(supplied_tenant, str) or supplied_tenant.casefold() != tenant):
            return None
        if supplied_requisition is not None and (
                not isinstance(supplied_requisition, str)
                or supplied_requisition.casefold() != slug):
            return None
        return {
            "provider": self.provider,
            "tenant": tenant,
            "requisition": slug,
            "url": f"https://{tenant}.recruitee.com/o/{slug}",
        }

    def upload_mock_fixture_documents(self, page, analysis, snapshots, *, check=None):
        """Select verified synthetic documents only on the owned Recruitee fixture.

        Cancellation is checked before any page, analysis or document input is
        read. Delegates to the shared verified-file selector, which rejects
        uncertain forms, unsupported file controls and changed DOMs, and whose
        error codes are re-labelled for Recruitee. Never uploads to a public page.
        """
        if check is not None:
            check()
        self._require_owned_fixture_page(page)
        try:
            return super().upload_mock_fixture_documents(page, analysis, snapshots, check=check)
        except ValueError as error:
            message = str(error)
            if message.startswith("GREENHOUSE_"):
                raise ValueError("RECRUITEE_" + message[len("GREENHOUSE_"):]) from None
            raise

    @staticmethod
    def requires_human_review(analysis) -> bool:
        """Require review for unknown, sensitive, ambiguous, custom or challenge fields.

        Every non-empty accessible prompt signal (visible label, aria-label or
        placeholder) is authoritative over familiar names and ids, so a custom
        prompt cannot be bypassed by a known field name.
        """
        if (not isinstance(analysis, Mapping) or analysis.get("status") != "PASS"
                or not isinstance(analysis.get("fields"), list) or not analysis["fields"]):
            return True
        for field in analysis["fields"]:
            if (not isinstance(field, Mapping) or field.get("ambiguous") is not False
                    or field.get("sensitivity") != "STANDARD"):
                return True
            metadata = [field.get(key) for key in
                        ("name", "id", "placeholder", "aria_label", "nearby_text",
                         "section_heading", "fieldset_legend", "labels", "options")]
            flattened = []
            for item in metadata:
                flattened.extend(item if isinstance(item, list) else [item])
            texts = [_normalized_metadata(value) for value in flattened]
            texts = [value for value in texts if value]
            if any(_CHALLENGE.search(value) for value in texts):
                return True
            signals = _prompt_signals(field)
            if signals:
                for signal in signals:
                    if (not isinstance(signal, str) or not signal.isascii()
                            or _normalized_metadata(signal) not in _KNOWN_FIELDS):
                        return True
            elif field.get("tag") == "textarea" or not any(
                    _normalized_metadata(field.get(key)) in _KNOWN_FIELDS
                    for key in ("name", "id")):
                return True
        return False
