"""Review-first route and static form metadata support for SAP SuccessFactors.

Only public ``https://<label>.successfactors.<tld>/career?company=<company>``
routes are recognized (an optional ``career_job_req_id`` becomes the canonical
requisition).  Form analysis is limited to supplied static markup projected
through the shared value-free analyzer; uploads, live interaction, and
submission are unsupported and fail closed.  Custom prompts, challenge
markers, ambiguous identities, and required questions stay in human review.
"""
from __future__ import annotations

from collections.abc import Mapping
from html.parser import HTMLParser
import re
from urllib.parse import parse_qsl, urlsplit

from services.applications.adapters.contact_prompts import prompt_signals_known
from services.applications.adapters.lever_markup import analyze_lever_markup
from services.applications.form_review_providers import _contact_provider_report


_HOST = re.compile(
    r"(?P<label>[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
    r"\.successfactors\.(?P<tld>com|eu|de)\Z",
    re.ASCII | re.IGNORECASE,
)
_COMPANY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z", re.ASCII)
_REQUISITION = re.compile(r"[0-9]{1,32}\Z", re.ASCII)
_ROUTE_QUERY_KEYS = frozenset({
    "companyid", "id", "job", "jobid", "jobreq", "posting", "req", "reqid",
    "requisition", "requisitionid", "tenant", "url",
})
_UNSUPPORTED_RAW_TEXT_TAGS = frozenset({
    "title", "xmp", "iframe", "noembed", "noframes", "plaintext",
})
_CONTACT_INPUT_TYPES = {
    "text", "email", "tel", "url", "number", "date", "datetime-local", "time",
    "month", "week", "search", "checkbox", "radio",
}
_KNOWN_FIELDS = frozenset({
    "address", "city", "country", "cover letter", "cv", "email", "email address",
    "family name", "first name", "full name", "github", "github profile",
    "given name", "last name", "linkedin", "linkedin profile", "linkedin url",
    "location", "mobile", "mobile phone", "name", "personal website", "phone",
    "phone number", "portfolio", "postal code", "preferred name", "resume",
    "state", "surname", "website", "zip code",
})


class _UnsupportedRawTextGuard(HTMLParser):
    """Detect raw-text containers the shared static parser does not isolate."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.unsupported = False
        self.form_depth = 0
        self.title_depth = 0

    def _form_start(self, tag):
        if tag == "form":
            self.form_depth += 1
            return True
        return False

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        if self.title_depth:
            # Markup nested inside a document title would be parsed as live
            # controls or labels by the shared parser.
            self.unsupported = True
            return
        if self._form_start(tag):
            return
        if tag == "title":
            if self.form_depth:
                self.unsupported = True
            else:
                self.title_depth += 1
            return
        if tag in _UNSUPPORTED_RAW_TEXT_TAGS:
            self.unsupported = True

    def handle_startendtag(self, tag, attrs):
        tag = tag.casefold()
        if self.title_depth or tag in _UNSUPPORTED_RAW_TEXT_TAGS:
            self.unsupported = True
            return
        if tag == "form":
            # HTML ignores the self-closing slash on a non-void form element.
            self.form_depth += 1
            return

    def handle_endtag(self, tag):
        tag = tag.casefold()
        if tag == "form" and self.form_depth:
            self.form_depth -= 1
        elif tag == "title" and self.title_depth:
            self.title_depth -= 1


def _has_unsupported_raw_text(markup: str) -> bool:
    guard = _UnsupportedRawTextGuard()
    try:
        guard.feed(markup)
        guard.close()
    except Exception:
        return True
    return guard.unsupported


def _supported_contact_control(field) -> bool:
    """Reject free-form and non-contact controls for review-free handling."""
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


def _normalized_prompt(value) -> str:
    if not isinstance(value, str) or not value.isascii():
        return ""
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def _known_contact_field(field) -> bool:
    """Treat every non-empty accessible prompt as authoritative."""
    if not isinstance(field, Mapping):
        return False
    labels = field.get("labels")
    has_visible_label = (
        (isinstance(labels, str) and bool(labels.strip()))
        or (isinstance(labels, list) and any(
            isinstance(label, str) and label.strip() for label in labels))
    )
    if has_visible_label:
        return prompt_signals_known(field, _KNOWN_FIELDS) is True
    tag = field.get("tag")
    if isinstance(tag, str) and tag.casefold() == "textarea":
        return False
    prompt_state = prompt_signals_known(
        field, _KNOWN_FIELDS, ("aria_label", "placeholder")
    )
    if prompt_state is not None:
        return prompt_state
    for key in ("name", "id"):
        value = field.get(key)
        if isinstance(value, str) and _normalized_prompt(value) in _KNOWN_FIELDS:
            return True
    return False


class SuccessFactorsApplicationAdapter:
    """Recognize canonical SuccessFactors career routes and review static markup."""

    provider = "successfactors"

    def capabilities(self) -> dict[str, bool]:
        """Declare the narrow review-only boundary implemented in this adapter."""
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
        """Normalize https://<label>.successfactors.<tld>/career?company=<company>."""
        if not isinstance(route, Mapping):
            return None
        provider, url = route.get("provider"), route.get("url")
        if (not isinstance(provider, str) or not provider.isascii()
                or provider.casefold() != self.provider
                or not isinstance(url, str) or not url or len(url) > 2048
                or url != url.strip() or not url.isascii() or "\\" in url
                or "#" in url
                or any(ord(char) < 32 or ord(char) == 127 for char in url)):
            return None
        try:
            parsed = urlsplit(url)
            if not parsed.netloc.isascii() or parsed.port is not None:
                return None
        except ValueError:
            return None
        if (parsed.scheme.casefold() != "https"
                or parsed.username is not None or parsed.password is not None
                or parsed.fragment):
            return None
        host_match = _HOST.fullmatch(parsed.netloc)
        if host_match is None or host_match.group("label").casefold() == "www":
            return None
        if parsed.path != "/career":
            return None

        try:
            query = parse_qsl(
                parsed.query, keep_blank_values=True, strict_parsing=True,
                max_num_fields=32,
            )
        except ValueError:
            return None
        company = None
        requisition = None
        seen_keys = set()
        for key, value in query:
            normalized = key.casefold().replace("-", "_")
            if not normalized or not key.isascii() or not value.isascii():
                return None
            if normalized in seen_keys:
                return None
            seen_keys.add(normalized)
            if normalized == "company":
                if not _COMPANY.fullmatch(value):
                    return None
                company = value
            elif normalized == "career_job_req_id":
                if not _REQUISITION.fullmatch(value):
                    return None
                requisition = value
            elif normalized.replace("_", "") in _ROUTE_QUERY_KEYS:
                # Never guess precedence for route-bearing or conflicting keys.
                return None
        if company is None:
            return None

        canonical_host = parsed.netloc.casefold()
        canonical_url = f"https://{canonical_host}/career?company={company}"
        if requisition is not None:
            canonical_url += f"&career_job_req_id={requisition}"
        tenant = company.casefold()

        supplied_tenant = route.get("tenant")
        supplied_requisition = route.get("requisition")
        supplied_host = route.get("host")
        if supplied_tenant is not None and (
                not isinstance(supplied_tenant, str)
                or not supplied_tenant.isascii()
                or not _COMPANY.fullmatch(supplied_tenant)
                or supplied_tenant.casefold() != tenant):
            return None
        if supplied_requisition is not None and (
                not isinstance(supplied_requisition, str)
                or not _REQUISITION.fullmatch(supplied_requisition)
                or supplied_requisition != requisition):
            return None
        if supplied_host is not None and (
                not isinstance(supplied_host, str)
                or not supplied_host.isascii()
                or supplied_host.casefold() != canonical_host):
            return None

        normalized_route = {
            "provider": self.provider,
            "tenant": tenant,
            "host": canonical_host,
            "url": canonical_url,
        }
        if requisition is not None:
            normalized_route["requisition"] = requisition
        return normalized_route

    @staticmethod
    def requires_human_review(analysis) -> bool:
        """Require review for unknown, custom, sensitive, ambiguous, or unsupported fields."""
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

    def analyze_form(self, markup, *, route_url) -> dict:
        """Project bounded supplied HTML to value-free metadata; never fetch or act."""
        if self.normalize_route({"provider": self.provider, "url": route_url}) is None:
            return {"status": "REVIEW_REQUIRED", "reason": "ROUTE_UNSUPPORTED", "fields": []}
        if isinstance(markup, bytes):
            if len(markup) > 100_000:
                return {"status": "REVIEW_REQUIRED", "reason": "HTML_TOO_LARGE", "fields": []}
            try:
                markup = markup.decode("utf-8")
            except UnicodeDecodeError:
                return {"status": "REVIEW_REQUIRED", "reason": "ANALYSIS_FAILED", "fields": []}
        elif isinstance(markup, str):
            if len(markup.encode("utf-8", errors="replace")) > 100_000:
                return {"status": "REVIEW_REQUIRED", "reason": "HTML_TOO_LARGE", "fields": []}
        else:
            return {"status": "REVIEW_REQUIRED", "reason": "ANALYSIS_FAILED", "fields": []}
        if _has_unsupported_raw_text(markup):
            # The shared static parser does not isolate every HTML raw-text or
            # RCDATA container. Fail closed rather than parse embedded content
            # as live controls or labels.
            return {"status": "REVIEW_REQUIRED", "reason": "MARKUP_PARSE_FAILED", "fields": []}
        try:
            analysis = analyze_lever_markup(markup)
            report = _contact_provider_report(analysis, type(self))
        except Exception:
            return {"status": "REVIEW_REQUIRED", "reason": "ANALYSIS_FAILED", "fields": []}
        if any(field.get("required") for field in report["fields"]):
            for field in report["fields"]:
                if field["required"] and field["review_reason"] is None:
                    field["review_reason"] = "REQUIRED_FIELD_REVIEW"
            report["status"] = "REVIEW_REQUIRED"
            report["reason"] = "FORM_REQUIRES_HUMAN_REVIEW"
        return report
