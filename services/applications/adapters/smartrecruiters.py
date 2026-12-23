"""Review-first route and form metadata boundary for SmartRecruiters.

Only canonical public job routes are recognized. Form inspection returns the
shared value-free metadata contract; uncertain forms and challenge-protected
pages stop for manual review. Fill, document selection and receipt inspection
are limited to explicitly owned loopback fixtures; external submission is off.
"""
from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from urllib.parse import urlsplit

from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter
from services.applications.form_analysis import (
    analyze_form_page, call_bounded_browser_operation, count_page_selector,
)
from services.applications.semantic_fields import (
    map_semantic_field, semantic_contract_version,
)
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
_OWNED_FIXTURE_PATH = re.compile(
    r"/ats/native/smartrecruiters/[A-Za-z0-9_-]{1,80}(?:/confirmation)?\Z"
)


def _require_owned_fixture(page):
    """Accept actions only on credential-free loopback SmartRecruiters fixtures."""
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
        parsed, loopback = None, False
    if (parsed is None or parsed.scheme != "http" or not loopback
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
            or not _OWNED_FIXTURE_PATH.fullmatch(parsed.path)):
        raise ValueError("SMARTRECRUITERS_OWNED_FIXTURE_REQUIRED")


class SmartRecruitersApplicationAdapter:
    """Recognize SmartRecruiters job routes and inspect forms without acting."""

    provider = "smartrecruiters"

    def capabilities(self) -> dict[str, bool]:
        """Declare only route recognition and value-free review support."""
        return {
            "route_normalization": True,
            "form_metadata_extraction": True,
            "human_review_for_uncertainty": True,
            "mock_fixture_field_fill": True,
            "mock_fixture_confirmation": True,
            "mock_fixture_upload": True,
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
        if any(ord(character) <= 0x20 or ord(character) == 0x7f for character in url):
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
            parsed = urlsplit(page.url)
            port = parsed.port
        except (AttributeError, TypeError, ValueError):
            return self._unknown("UNTRUSTED_FORM_ORIGIN")
        owned_fixture = (
            parsed.scheme.casefold() == "http"
            and (parsed.hostname or "").casefold() in {"localhost", "127.0.0.1", "::1"}
            and parsed.username is None and parsed.password is None
            and parsed.query == "" and parsed.fragment == ""
            and _OWNED_FIXTURE_PATH.fullmatch(parsed.path) is not None
        )
        if not owned_fixture and (parsed.scheme.casefold() != "https"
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

    def validate_page(self, page, analysis=None, *, check=None) -> dict:
        """Validate the reviewed form without reading or returning field values."""
        if check is not None:
            check()
        current = self.analyze_page(page, check=check)
        if analysis is not None and current != analysis:
            return {"status": "UNKNOWN", "reason": "FORM_CHANGED"}
        if self.requires_human_review(current):
            return {"status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW"}
        try:
            valid = call_bounded_browser_operation(
                page, page.locator("form"), "evaluate",
                "form => Array.from(form.querySelectorAll('input:not([type=\"file\"]), select, textarea')).every(node => !node.willValidate || node.validity.valid)",
                check=check,
            )
        except (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
            raise
        except Exception:
            return {"status": "UNKNOWN", "reason": "FORM_VALIDATION_UNAVAILABLE"}
        return ({"status": "PASS", "reason": None} if valid is True else
                {"status": "REVIEW_REQUIRED", "reason": "FORM_FIELDS_INVALID"})

    def fill_mock_fixture_fields(self, page, analysis, approved_values, *, check=None):
        """Fill exact reviewed text/email/tel inputs on the owned fixture only."""
        if check is not None:
            check()
        _require_owned_fixture(page)
        current = self.analyze_page(page, check=check)
        if current != analysis or self.requires_human_review(current):
            raise ValueError("SMARTRECRUITERS_FORM_REQUIRES_HUMAN_REVIEW")
        if not isinstance(approved_values, dict) or not approved_values:
            raise ValueError("SMARTRECRUITERS_REVIEWED_VALUES_INVALID")
        allowed = {}
        for field in current.get("fields", []):
            if field.get("tag") == "input" and field.get("input_type") == "file":
                continue
            field_id = field.get("id")
            if (field.get("tag") != "input"
                    or field.get("input_type") not in {"text", "email", "tel"}
                    or not isinstance(field_id, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", field_id)
                    or field_id in allowed):
                raise ValueError("SMARTRECRUITERS_REVIEWED_CONTROL_UNSUPPORTED")
            allowed[field_id] = field
        if set(approved_values) != set(allowed) or any(
                not isinstance(value, str) or not value or len(value) > 2000
                for value in approved_values.values()):
            raise ValueError("SMARTRECRUITERS_REVIEWED_VALUES_INVALID")
        for field_id in sorted(allowed):
            if check is not None:
                check()
            selector = f'form input[id="{field_id}"]'
            control = page.locator(selector)
            if count_page_selector(page, f'input[id="{field_id}"]', check=check,
                                   scope_selector="form") != 1:
                raise ValueError("SMARTRECRUITERS_REVIEW_STALE")
            value = approved_values[field_id]
            call_bounded_browser_operation(page, control, "fill", value, check=check)
            if call_bounded_browser_operation(page, control, "input_value", check=check) != value:
                raise ValueError("SMARTRECRUITERS_ANSWER_READBACK_MISMATCH")
        if self.validate_page(page, current, check=check).get("status") != "PASS":
            raise ValueError("SMARTRECRUITERS_REQUIRED_FIELDS_INVALID")
        return {"status": "FILLED", "field_count": len(allowed)}

    def upload_mock_fixture_documents(self, page, analysis, snapshots, *, check=None):
        """Attach verified synthetic documents to an owned fixture form."""
        if check is not None:
            check()
        _require_owned_fixture(page)
        try:
            return GreenhouseApplicationAdapter.upload_mock_fixture_documents(
                self, page, analysis, snapshots, check=check,
            )
        except ValueError as error:
            message = str(error)
            if message.startswith("GREENHOUSE_"):
                raise ValueError("SMARTRECRUITERS_" + message[len("GREENHOUSE_"):]) from None
            raise

    def detect_mock_fixture_confirmation(self, page, *, check=None):
        """Detect only an explicit, visible fixture receipt marker."""
        if check is not None:
            check()
        _require_owned_fixture(page)
        selector = '[data-smartrecruiters-fixture-confirmation="true"]'
        if count_page_selector(page, selector, check=check) != 1:
            return {"status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_UNAVAILABLE"}
        marker = page.locator(selector)
        visible = call_bounded_browser_operation(page, marker, "is_visible", check=check)
        reference = call_bounded_browser_operation(
            page, marker, "get_attribute", "data-confirmation-reference", check=check,
        )
        if visible is not True or not isinstance(reference, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", reference):
            return {"status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_INVALID"}
        return {"status": "CONFIRMED_FIXTURE", "reference": reference}

    @staticmethod
    def requires_human_review(analysis) -> bool:
        """Fail closed for malformed, uncertain, ambiguous, or sensitive fields."""
        if (not isinstance(analysis, Mapping) or analysis.get("status") != "PASS"
                or not isinstance(analysis.get("fields"), list)
                or not analysis["fields"]):
            return True
        for field in analysis["fields"]:
            if (isinstance(field, Mapping) and field.get("tag") == "input"
                    and field.get("input_type") == "file"):
                semantic = map_semantic_field(field)
                semantic_id = semantic["id"] if semantic else None
                if (semantic_id not in {"resume_upload", "cover_letter_upload"}
                        or field.get("semantic_contract_version") != semantic_contract_version()
                        or field.get("semantic_field_id") != semantic_id
                        or field.get("sensitivity") != "SENSITIVE"
                        or field.get("offline_eligible") is not False):
                    return True
                continue
            if (not isinstance(field, Mapping) or field.get("ambiguous") is not False
                    or field.get("sensitivity") != "STANDARD"):
                return True
        return False
