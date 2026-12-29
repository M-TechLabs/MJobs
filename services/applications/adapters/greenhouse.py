"""Review-first capability boundary for Greenhouse application routes.

This adapter identifies normalized public job routes and extracts only the
existing form analyzer's allowlisted DOM metadata. Document selection and receipt
recognition are limited to synthetic loopback fixtures; public ATS forms are never
interacted with or submitted.
"""
from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from urllib.parse import urlsplit

from services.applications.form_analysis import (
    analyze_form_page, call_bounded_browser_operation, count_page_selector,
)
from services.applications.semantic_fields import map_semantic_field, semantic_contract_version
from services.applications.upload_integrity import (
    UploadSnapshot, attach_verified_files, snapshot_bytes,
)
from workers.operations import (
    OperationCancelled, OperationControlUnavailable, OperationTimedOut,
)


_GREENHOUSE_HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io"}
_TENANT = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}\Z", re.I | re.ASCII)
_REQUISITION = re.compile(r"[0-9]{1,20}\Z")
_DOCUMENT_UPLOAD_FIELD_IDS = ("resume_upload", "cover_letter_upload")
_NATIVE_FIXTURE_PROVIDERS = frozenset({"greenhouse", "lever", "ashby"})
_RECEIPT_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)


def _loopback_http_url(page):
    """Return the parsed page URL only for a credential-free loopback HTTP page."""
    try:
        parsed = urlsplit(page.url)
        host = parsed.hostname
        is_loopback = isinstance(host, str) and host.casefold() == "localhost"
        if host:
            try:
                is_loopback = is_loopback or ipaddress.ip_address(host).is_loopback
            except ValueError:
                pass
    except (AttributeError, ValueError):
        return None
    if (parsed.scheme.casefold() != "http" or not is_loopback
            or parsed.username is not None or parsed.password is not None):
        return None
    return parsed


# File controls are never classified as text-interactive by the browser probes, so the
# document gate requires only visibility and editability; "interactive" is not applicable.
_FIXTURE_CONTROL_STATE_KEYS = ("visible", "editable", "user_visible", "user_editable")


def is_file_input(field) -> bool:
    """Return True for an analyzer file-input record."""
    return (isinstance(field, Mapping) and field.get("tag") == "input"
            and field.get("input_type") == "file")


def file_controls_browser_visible(page, analysis) -> bool:
    """Probe every analyzed file control in the live page; absent evidence fails closed.

    The shared analyzer does not report visibility for file controls, so the
    browser is asked directly: each analyzed control must be visible and enabled,
    and the live file-control count must match the analysis. Upload still
    requires exactly the expected document controls, so DOM controls the
    analyzer omitted are rejected there.
    """
    if not isinstance(analysis, Mapping) or not isinstance(analysis.get("fields"), list):
        return False
    documents = [field for field in analysis["fields"] if is_file_input(field)]
    if not documents:
        return True
    try:
        if count_page_selector(page, 'input[type="file"]', scope_selector="form") != len(documents):
            return False
        for index in range(len(documents)):
            control = page.locator('form input[type="file"]').nth(index)
            if call_bounded_browser_operation(page, control, "is_visible") is not True:
                return False
            if call_bounded_browser_operation(page, control, "is_enabled") is not True:
                return False
    except (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
        raise
    except Exception:  # noqa: BLE001 - any probe failure fails closed.
        return False
    return True


def fixture_receipt_path(page) -> bool:
    """True only for an owned loopback fixture receipt at a ``/confirmation`` path."""
    parsed = _loopback_http_url(page)
    return parsed is not None and parsed.path.endswith("/confirmation")


def owned_fixture_review_required(adapter, analysis) -> bool:
    """Review gate used only after an owned loopback fixture page is verified.

    Resume and cover-letter file controls are accepted only when they match the
    sensitive document contract and report visible, editable and interactive
    state. Every other field goes through the adapter's strict public gate.
    Public pages never reach this function.
    """
    if (not isinstance(analysis, Mapping) or analysis.get("status") != "PASS"
            or not isinstance(analysis.get("fields"), list) or not analysis["fields"]):
        return True
    fields = analysis["fields"]
    if any(not isinstance(field, Mapping) for field in fields):
        return True
    documents = [field for field in fields if is_file_input(field)]
    others = [field for field in fields if not is_file_input(field)]
    if not documents:
        return adapter.requires_human_review(analysis)
    if not others:
        return True
    seen = set()
    for field in documents:
        semantic = map_semantic_field(field)
        semantic_id = semantic["id"] if semantic else None
        if (semantic_id not in _DOCUMENT_UPLOAD_FIELD_IDS or semantic_id in seen
                or type(field.get("semantic_contract_version")) is not int
                or field["semantic_contract_version"] != semantic_contract_version()
                or field.get("semantic_field_id") != semantic_id
                or field.get("semantic_classification") != "sensitive"
                or semantic["classification"] != "sensitive"
                or field.get("sensitivity") != "SENSITIVE"
                or type(field.get("offline_eligible")) is not bool
                or field["offline_eligible"] is not False
                or any(key in field and field[key] is not True
                       for key in _FIXTURE_CONTROL_STATE_KEYS)):
            return True
        seen.add(semantic_id)
    return adapter.requires_human_review({**analysis, "fields": others})


class GreenhouseApplicationAdapter:
    """Recognize Greenhouse job routes and inspect forms without acting on them."""

    provider = "greenhouse"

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
        """Normalize a public Greenhouse job URL; reject every other origin/shape."""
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
            port = parsed.port
        except ValueError:
            return None
        if not parsed.netloc.isascii():
            return None
        host = parsed.hostname or ""
        if not host.isascii():
            return None
        if (parsed.scheme.casefold() != "https"
                or host.casefold() not in _GREENHOUSE_HOSTS
                or parsed.username is not None or parsed.password is not None
                or port not in (None, 443)):
            return None
        parts = parsed.path.split("/")
        if len(parts) != 4 or parts[0] != "" or parts[2] != "jobs":
            return None
        tenant, requisition = parts[1], parts[3]
        if not _TENANT.fullmatch(tenant) or not _REQUISITION.fullmatch(requisition):
            return None
        tenant = tenant.casefold()
        supplied_tenant = route.get("tenant")
        supplied_requisition = route.get("requisition")
        if supplied_tenant is not None and (
                not isinstance(supplied_tenant, str)
                or not _TENANT.fullmatch(supplied_tenant)
                or supplied_tenant.casefold() != tenant):
            return None
        if supplied_requisition is not None and str(supplied_requisition) != requisition:
            return None
        return {
            "provider": self.provider,
            "tenant": tenant,
            "requisition": requisition,
            "url": f"https://boards.greenhouse.io/{tenant}/jobs/{requisition}",
        }

    def analyze_page(self, page, *, check=None) -> dict:
        """Read one loaded form using the shared value-free DOM analyzer."""
        if check is not None:
            return analyze_form_page(page, check=check)
        return analyze_form_page(page)

    def validate_page(self, page, analysis=None, *, check=None) -> dict:
        """Check native form validity without reading or returning applicant values."""
        if check is not None:
            check()
        current = self.analyze_page(page, check=check)
        if analysis is not None and current != analysis:
            return {"status": "UNKNOWN", "reason": "FORM_CHANGED"}
        if self._review_required_for_page(page, current):
            return {"status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW"}
        if check is not None:
            check()
        try:
            validity = call_bounded_browser_operation(
                page, page.locator("form"), "evaluate",
                'form => Array.from(form.querySelectorAll('
                '\'input:not([type="file"]), select, textarea\')).map(node => ({'
                "validates: Boolean(node.willValidate), "
                "valid: Boolean(node.validity && node.validity.valid)"
                "}))", check=check,
            )
        except (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
            # Control failures must reach the worker instead of becoming form errors.
            raise
        except Exception:
            if check is not None:
                check()
            # Browser failures can include page data; return only a fixed reason.
            return {"status": "UNKNOWN", "reason": "FORM_VALIDATION_UNAVAILABLE"}
        if check is not None:
            check()
        non_file_fields = [field for field in current["fields"]
                           if (field.get("input_type") or "").casefold() != "file"]
        if not isinstance(validity, list) or len(validity) != len(non_file_fields):
            return {"status": "UNKNOWN", "reason": "FORM_CONTROL_COUNT_CHANGED"}
        if any(not isinstance(item, Mapping)
               or set(item.keys()) != {"validates", "valid"}
               or type(item.get("validates")) is not bool
               or type(item.get("valid")) is not bool
               or (item["validates"] and not item["valid"])
               for item in validity):
            return {"status": "REVIEW_REQUIRED", "reason": "FORM_FIELDS_INVALID"}
        return {"status": "PASS", "reason": None}

    def _review_required_for_page(self, page, analysis) -> bool:
        """Strict public review gate; owned-fixture subclasses may relax document fields."""
        return self.requires_human_review(analysis)

    def upload_mock_fixture_documents(self, page, analysis, snapshots, *, check=None):
        """Select verified resume and letter bytes only on a loopback fixture page.

        This helper never uploads to a public ATS. It rejects uncertain forms,
        unsupported file controls, changed DOMs, and documents outside the
        prepared resume/cover-letter contract. Selection is verified by reading
        the browser File objects back and hashing their exact bytes.
        """
        if check is not None:
            check()
        if _loopback_http_url(page) is None:
            raise ValueError("GREENHOUSE_FIXTURE_ORIGIN_REQUIRED")

        current = self.analyze_page(page, check=check)
        if current != analysis or self._review_required_for_page(page, current):
            raise ValueError("GREENHOUSE_FORM_REQUIRES_HUMAN_REVIEW")
        validation = self.validate_page(page, current, check=check)
        if validation["status"] != "PASS":
            raise ValueError("GREENHOUSE_REQUIRED_FIELDS_INVALID")
        if not isinstance(snapshots, (list, tuple)) or len(snapshots) != 2:
            raise ValueError("GREENHOUSE_FIXTURE_DOCUMENT_SET_INVALID")

        by_kind = {}
        for item in snapshots:
            if not isinstance(item, UploadSnapshot) or item.kind not in {"resume", "cover-letter"}:
                raise ValueError("GREENHOUSE_FIXTURE_DOCUMENT_SET_INVALID")
            if item.kind in by_kind:
                raise ValueError("GREENHOUSE_FIXTURE_DOCUMENT_SET_INVALID")
            try:
                verified = snapshot_bytes(item.kind, item.document_id, item.filename,
                                          item.media_type, item.content, item.sha256)
            except ValueError:
                raise ValueError("GREENHOUSE_FIXTURE_DOCUMENT_INVALID") from None
            by_kind[item.kind] = verified
        if set(by_kind) != {"resume", "cover-letter"}:
            raise ValueError("GREENHOUSE_FIXTURE_DOCUMENT_SET_INVALID")

        if check is not None:
            check()
        fields = current["fields"]
        file_fields = [field for field in fields
                       if (field.get("input_type") or "").casefold() == "file"]
        locator = page.locator('form input[type="file"]')
        file_count = count_page_selector(
            page, 'input[type="file"]', check=check, scope_selector="form"
        )
        if len(file_fields) != 2 or file_count != len(file_fields):
            raise ValueError("GREENHOUSE_FILE_FIELDS_UNSUPPORTED")

        targets = {}
        for file_index, field in enumerate(file_fields):
            identity = " ".join(str(field.get(key) or "") for key in
                                 ("name", "id", "aria_label", "placeholder")).casefold()
            compact = re.sub(r"[^a-z0-9]+", " ", identity).strip()
            if re.search(r"\b(resume|cv)\b", compact):
                kind = "resume"
            elif re.search(r"\bcover\s*letter\b", compact):
                kind = "cover-letter"
            else:
                raise ValueError("GREENHOUSE_FILE_FIELD_UNRECOGNIZED")
            if kind in targets:
                raise ValueError("GREENHOUSE_FILE_FIELD_AMBIGUOUS")
            targets[kind] = file_index
        if set(targets) != set(by_kind):
            raise ValueError("GREENHOUSE_FILE_FIELDS_UNSUPPORTED")

        manifest = []
        for kind in ("resume", "cover-letter"):
            if check is not None:
                check()
            manifest.extend(attach_verified_files(
                locator.nth(targets[kind]), [by_kind[kind]], check=check or (lambda: None),
            ))
        if check is not None:
            check()
        return manifest

    def detect_mock_fixture_confirmation(self, page, *, check=None):
        """Recognize one visible synthetic receipt on an owned native fixture page.

        Read-only, and not submission evidence: the worker still matches the
        server receipt before it records a confirmation.
        """
        if check is not None:
            check()
        parsed = _loopback_http_url(page)
        if (self.provider not in _NATIVE_FIXTURE_PROVIDERS or parsed is None
                or parsed.query or parsed.fragment
                or not re.fullmatch(rf"/ats/native/{self.provider}/[AB]/submit", parsed.path)):
            raise ValueError(f"{self.provider.upper()}_OWNED_FIXTURE_REQUIRED")
        selector = "[data-confirmation]"
        if count_page_selector(page, selector, check=check) != 1:
            return {"status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_UNAVAILABLE"}
        marker = page.locator(selector)
        visible = call_bounded_browser_operation(page, marker, "is_visible", check=check)
        reference = call_bounded_browser_operation(
            page, marker, "get_attribute", "data-confirmation", check=check,
        )
        if (visible is not True or not isinstance(reference, str)
                or not _RECEIPT_REFERENCE.fullmatch(reference)):
            return {"status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_INVALID"}
        return {"status": "CONFIRMED_FIXTURE", "reference": reference}

    @staticmethod
    def requires_human_review(analysis) -> bool:
        """Fail closed for unknown, malformed, ambiguous, or sensitive fields."""
        if not isinstance(analysis, Mapping) or analysis.get("status") != "PASS":
            return True
        fields = analysis.get("fields")
        if not isinstance(fields, list) or not fields:
            return True
        document_uploads = set()
        for field in fields:
            if not isinstance(field, Mapping):
                return True
            if field.get("ambiguous") is not False:
                return True
            if field.get("sensitivity") == "STANDARD":
                continue
            semantic = map_semantic_field(field)
            semantic_id = semantic["id"] if semantic else None
            if (field.get("tag") != "input" or field.get("input_type") != "file"
                    or semantic_id not in _DOCUMENT_UPLOAD_FIELD_IDS
                    or semantic_id in document_uploads
                    or type(field.get("semantic_contract_version")) is not int
                    or field["semantic_contract_version"] != semantic_contract_version()
                    or field.get("semantic_field_id") != semantic_id
                    or field.get("semantic_classification") != "sensitive"
                    or semantic["classification"] != "sensitive"
                    or field.get("sensitivity") != "SENSITIVE"
                    or type(field.get("offline_eligible")) is not bool
                    or field["offline_eligible"] is not False):
                return True
            document_uploads.add(semantic_id)
        return False
