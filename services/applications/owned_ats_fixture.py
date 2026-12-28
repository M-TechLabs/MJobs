"""Immutable reviewed-input contract for owned Greenhouse/Lever/Ashby fixtures.

This contract is a fixture admission prerequisite, not submission authorization.
The caller owns the isolated browser context, blocks egress before navigation,
and serves only its trusted fixture. ``template`` is the exact UTF-8 serialized
DOM at review time (``page.content()``); execution must compare that DOM again.
Only identities and digests belong in durable state. Values remain transient.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import time
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit

import httpx

from services.applications.adapters.ashby import AshbyApplicationAdapter
from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter
from services.applications.adapters.lever import LeverApplicationAdapter
from services.applications.form_analysis import analyze_controls
from services.applications.upload_integrity import UploadSnapshot, snapshot_bytes
from workers.operations import (
    OperationCancelled,
    OperationControlUnavailable,
    OperationTimedOut,
)

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z", re.ASCII)
_FIELD_KEYS = frozenset({"index", "tag", "labels", "name", "id", "placeholder", "aria_label",
                       "input_type", "nearby_text", "section_heading", "fieldset_legend",
                       "options", "ambiguous", "sensitivity", "semantic_contract_version",
                       "semantic_field_id", "semantic_classification", "offline_eligible"})
_DERIVED_KEYS = frozenset({"index", "ambiguous", "sensitivity", "semantic_contract_version",
                          "semantic_field_id", "semantic_classification", "offline_eligible"})
_DOCUMENT_UPLOAD_FIELD_IDS = ("resume_upload", "cover_letter_upload")
_MAX_BYTES = 1_000_000


class OwnedATSFixtureError(ValueError):
    """Opaque fixed error codes; never include page or profile content."""


@dataclass(frozen=True)
class DocumentBinding:
    kind: str
    document_id: str
    filename_sha256: str
    media_type: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class ReviewedFieldBinding:
    field_key: str
    field_sha256: str
    answer_id: str
    answer_sha256: str


@dataclass(frozen=True)
class OwnedATSFixtureContract:
    application_id: str
    provider: str
    route_url: str
    route_sha256: str
    origin: str
    page_url: str
    template_sha256: str
    analysis_sha256: str
    profile_id: str
    profile_version: int | str
    profile_sha256: str
    document_version: int
    documents: tuple[DocumentBinding, ...]
    reviewed_fields: tuple[ReviewedFieldBinding, ...]


@dataclass(frozen=True)
class OwnedFixtureForwardingContract:
    application_id: str
    request_id: str
    virtual_origin: str
    upstream_origin: str
    routes: tuple[tuple[str, str], ...]


def _fail(code):
    raise OwnedATSFixtureError(code)


def _identifier(value):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        _fail("OWNED_ATS_IDENTITY_INVALID")
    return value


def _version(value):
    if type(value) is not int or value < 1:
        _fail("OWNED_ATS_VERSION_INVALID")
    return value


def _profile_version(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
        return value
    return _version(value)


def _digest(value):
    try:
        content = json.dumps(value, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=True, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        _fail("OWNED_ATS_METADATA_INVALID")
    if len(content) > _MAX_BYTES:
        _fail("OWNED_ATS_METADATA_INVALID")
    return hashlib.sha256(content).hexdigest()


def _template_digest(template):
    if isinstance(template, str):
        try:
            template = template.encode("utf-8")
        except UnicodeError:
            _fail("OWNED_ATS_TEMPLATE_INVALID")
    if not isinstance(template, bytes) or not 0 < len(template) <= _MAX_BYTES:
        _fail("OWNED_ATS_TEMPLATE_INVALID")
    return hashlib.sha256(template).hexdigest()


def _live_template_digest(page):
    """Fingerprint form structure while excluding browser-edited control values."""
    template = page.evaluate("""() => {
      const root = document.documentElement.cloneNode(true);
      for (const node of root.querySelectorAll('input')) {
        const value = node.defaultValue;
        if (value) node.setAttribute('value', value); else node.removeAttribute('value');
        if (node.defaultChecked) node.setAttribute('checked', ''); else node.removeAttribute('checked');
      }
      for (const node of root.querySelectorAll('textarea')) node.textContent = node.defaultValue;
      for (const node of root.querySelectorAll('option')) {
        if (node.defaultSelected) node.setAttribute('selected', ''); else node.removeAttribute('selected');
      }
      return '<!DOCTYPE html>' + root.outerHTML;
    }""")
    return _template_digest(template)


def _origin(origin, page_url):
    try:
        if (not isinstance(origin, str) or origin != origin.strip()
                or any(ord(char) < 33 for char in origin) or "\\" in origin):
            raise ValueError
        parsed = urlsplit(origin)
        address = ipaddress.ip_address(parsed.hostname or "")
        if (parsed.scheme != "http" or not address.is_loopback
                or parsed.port is None or parsed.port < 1
                or parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment
                or origin != f"http://{parsed.netloc}"):
            raise ValueError
        if (not isinstance(page_url, str) or not page_url.startswith(origin + "/")
                or page_url != page_url.strip() or len(page_url) > 2048
                or any(ord(char) < 33 for char in page_url) or "\\" in page_url):
            raise ValueError
        page = urlsplit(page_url)
        if (page.scheme != parsed.scheme or page.netloc != parsed.netloc
                or page.fragment or page.query or not page.path):
            raise ValueError
    except (TypeError, ValueError):
        _fail("OWNED_ATS_ORIGIN_INVALID")


def _adapter(provider):
    if provider == "greenhouse":
        return GreenhouseApplicationAdapter()
    if provider == "lever":
        return LeverApplicationAdapter()
    if provider == "ashby":
        return AshbyApplicationAdapter()
    _fail("OWNED_ATS_PROVIDER_UNSUPPORTED")


def _fields(analysis):
    if (not isinstance(analysis, dict) or set(analysis) != {"status", "reason", "fields"}
            or analysis.get("status") != "PASS" or analysis.get("reason") is not None
            or not isinstance(analysis.get("fields"), list) or not 1 <= len(analysis["fields"]) <= 100):
        _fail("OWNED_ATS_FORM_REVIEW_REQUIRED")
    controls = []
    for field in analysis["fields"]:
        if not isinstance(field, dict) or set(field) != _FIELD_KEYS:
            _fail("OWNED_ATS_FORM_REVIEW_REQUIRED")
        controls.append({key: value for key, value in field.items() if key not in _DERIVED_KEYS})
    # Re-derive sensitivity/ambiguity; a supplied PASS cannot override metadata.
    if analyze_controls(controls) != analysis:
        _fail("OWNED_ATS_FORM_REVIEW_REQUIRED")
    fields = {}
    document_uploads = set()
    for field in analysis["fields"]:
        key = field.get("name") or field.get("id")
        _identifier(key)
        if (field.get("tag") == "input" and field.get("input_type") == "file"):
            upload_id = field.get("semantic_field_id")
            if (field.get("semantic_contract_version") != 1
                    or type(field.get("semantic_contract_version")) is not int
                    or upload_id not in _DOCUMENT_UPLOAD_FIELD_IDS
                    or upload_id in document_uploads
                    or field.get("semantic_classification") != "sensitive"
                    or field.get("sensitivity") != "SENSITIVE"
                    or field.get("ambiguous") is not False
                    or field.get("offline_eligible") is not False):
                _fail("OWNED_ATS_FORM_REVIEW_REQUIRED")
            document_uploads.add(upload_id)
            continue
        if key in fields or field["sensitivity"] != "STANDARD" or field["ambiguous"] is not False:
            _fail("OWNED_ATS_FORM_REVIEW_REQUIRED")
        fields[key] = field
    return fields


def _review_bindings(fields, profile, reviewed_fields, *, provider=None):
    if not isinstance(reviewed_fields, (list, tuple)) or len(reviewed_fields) > len(fields):
        _fail("OWNED_ATS_FIELD_REVIEW_REQUIRED")
    answers = profile.get("answers", [])
    if not isinstance(answers, list):
        _fail("OWNED_ATS_FIELD_REVIEW_REQUIRED")
    bindings = {}
    review_questions = {}
    for review in reviewed_fields:
        if not isinstance(review, dict) or set(review) != {"field_key", "answer_id"}:
            _fail("OWNED_ATS_FIELD_REVIEW_REQUIRED")
        key, answer_id = review["field_key"], review["answer_id"]
        _identifier(key)
        _identifier(answer_id)
        if key not in fields or key in bindings:
            _fail("OWNED_ATS_FIELD_REVIEW_REQUIRED")
        field = fields[key]
        candidates = [row for row in answers if isinstance(row, dict) and row.get("id") == answer_id]
        if len(candidates) != 1:
            _fail("OWNED_ATS_FIELD_REVIEW_REQUIRED")
        answer = candidates[0]
        question = answer.get("question")
        if (answer.get("verified") is not True or answer.get("user_approved") is not True
                or not isinstance(answer.get("text"), str) or not answer["text"].strip()
                or not isinstance(question, str)
                or (field["input_type"] or "").casefold() == "file"):
            _fail("OWNED_ATS_FIELD_REVIEW_REQUIRED")
        bindings[key] = ReviewedFieldBinding(key, _digest(field), answer_id, _digest(answer))
        review_questions[key] = question
    if bindings:
        from services.applications.form_matching_wiring import match_form_fields

        ordered_keys = sorted(fields)
        field_controls = {key: f"control-{index}" for index, key in enumerate(ordered_keys)}
        controls = []
        for index, key in enumerate(ordered_keys):
            field = fields[key]
            tag = field["tag"]
            input_type = field.get("input_type")
            if tag == "select":
                role = "combobox"
            elif tag == "textarea":
                role = "textbox"
            elif tag == "input":
                kind = (input_type or "text").casefold()
                role = (kind if kind in {"checkbox", "radio"}
                        else "button" if kind == "file" else "textbox")
            else:
                role = None
            controls.append({
                "control_id": f"control-{index}",
                "control_index": index,
                "tag": tag,
                "input_type": input_type,
                "name": field.get("name"),
                "id": field.get("id"),
                "placeholder": field.get("placeholder"),
                "aria_label": field.get("aria_label"),
                "role": role,
                "labels": list(field.get("labels") or []),
                "nearby_text": field.get("nearby_text"),
                "section_heading": field.get("section_heading"),
                "fieldset_legend": field.get("fieldset_legend"),
                "adapter_fields": [],
            })
        specs = []
        expected = {}
        for index, key in enumerate(sorted(bindings)):
            spec_id = f"reviewed-field-{index}"
            specs.append({"field_id": spec_id, "label": review_questions[key]})
            expected[spec_id] = field_controls[key]
        result = match_form_fields(specs, controls)
        rows = {row.get("field_id"): row for row in result.get("fields", [])
                if isinstance(row, dict)} if isinstance(result, dict) else {}
        if (not isinstance(result, dict) or result.get("status") != "PASS"
                or set(rows) != set(expected)
                or any(rows[spec_id].get("status") != "MATCHED"
                       or rows[spec_id].get("control_id") != control_id
                       for spec_id, control_id in expected.items())):
            _fail("OWNED_ATS_FIELD_REVIEW_REQUIRED")
    # Apply Ashby's policy only for Ashby; retain existing Lever policy for Greenhouse/Lever.
    policy = AshbyApplicationAdapter() if provider == "ashby" else LeverApplicationAdapter()
    for key, field in fields.items():
        if policy.requires_human_review({"status": "PASS", "fields": [field]}) and key not in bindings:
            _fail("OWNED_ATS_FIELD_REVIEW_REQUIRED")
    return tuple(bindings[key] for key in sorted(bindings))


def freeze_fixture(*, workspace_mode, application_id, provider, route, origin, page_url,
                   template, analysis, profile, document_version, documents, reviewed_fields=()):
    """Freeze explicitly reviewed fixture inputs; perform no browser/network I/O.

    ``reviewed_fields`` maps exact field keys to approved profile answer IDs.
    It proves a binding only: existing adapter review restrictions still apply.
    The integration owner must persist this result at deliberate review, then
    supply fresh authoritative inputs to ``validate_fixture`` at execution.
    """
    if workspace_mode != "FIXTURE":
        _fail("OWNED_ATS_FIXTURE_MODE_REQUIRED")
    adapter = _adapter(provider)
    normalized = adapter.normalize_route(route)
    if normalized is None:
        _fail("OWNED_ATS_ROUTE_UNSUPPORTED")
    _origin(origin, page_url)
    if not isinstance(profile, dict):
        _fail("OWNED_ATS_PROFILE_INVALID")
    fields = _fields(analysis)
    if not isinstance(documents, (list, tuple)) or len(documents) != 2:
        _fail("OWNED_ATS_DOCUMENTS_INVALID")
    bound_documents = {}
    for item in documents:
        if (not isinstance(item, UploadSnapshot) or item.kind not in {"resume", "cover-letter"}
                or item.kind in bound_documents):
            _fail("OWNED_ATS_DOCUMENTS_INVALID")
        try:
            verified = snapshot_bytes(item.kind, item.document_id, item.filename, item.media_type,
                                      item.content, item.sha256)
        except ValueError:
            _fail("OWNED_ATS_DOCUMENTS_INVALID")
        bound_documents[item.kind] = DocumentBinding(verified.kind, verified.document_id,
            _digest(verified.filename), verified.media_type, len(verified.content), verified.sha256)
    return OwnedATSFixtureContract(
        _identifier(application_id), provider, normalized["url"], _digest(route), origin, page_url,
        _template_digest(template), _digest(analysis), _identifier(profile.get("id")),
        _profile_version(profile.get("version")), _digest(profile), _version(document_version),
        tuple(bound_documents[kind] for kind in ("resume", "cover-letter")),
        _review_bindings(fields, profile, reviewed_fields, provider=provider))


def validate_fixture(contract, **current):
    """Reject changed inputs; accept a frozen contract or its JSON ``asdict`` payload.

    The return value is always a newly validated immutable contract, allowing
    a worker to consume a durable review without reconstructing trust from the
    current inputs. Compare canonical JSON to distinguish booleans and numbers.
    """
    if not isinstance(contract, (OwnedATSFixtureContract, dict)):
        _fail("OWNED_ATS_REVIEW_STALE")
    try:
        actual = freeze_fixture(**current)
        expected = asdict(contract) if isinstance(contract, OwnedATSFixtureContract) else contract
        matches = _digest(asdict(actual)) == _digest(expected)
    except (OwnedATSFixtureError, TypeError):
        _fail("OWNED_ATS_REVIEW_STALE")
    if not matches:
        _fail("OWNED_ATS_REVIEW_STALE")
    return actual


class _ReviewedFixturePolicyMixin:
    """Permit only one validated fixture's exact approved field hashes."""

    def __init__(self, contract):
        self._analysis_sha256 = contract.analysis_sha256
        self._approved_fields = frozenset(row.field_sha256 for row in contract.reviewed_fields)

    def requires_human_review(self, analysis):
        try:
            fields = _fields(analysis)
            if _digest(analysis) != self._analysis_sha256:
                return True
            parent_requires_review = super().requires_human_review
            return any(
                parent_requires_review({"status": "PASS", "fields": [field]})
                and _digest(field) not in self._approved_fields
                for field in fields.values())
        except OwnedATSFixtureError:
            return True


class _ReviewedFixtureLeverAdapter(_ReviewedFixturePolicyMixin, LeverApplicationAdapter):
    """One validated Lever fixture's exact approvals; never registered as a provider."""


class _ReviewedFixtureAshbyAdapter(_ReviewedFixturePolicyMixin, AshbyApplicationAdapter):
    """One validated Ashby fixture's exact approvals; never registered as a provider."""


def _fill_reviewed_fields(page, contract, current, guard, timeout):
    fields = _fields(current["analysis"])
    plan = []
    for binding in contract.reviewed_fields:
        field = fields[binding.field_key]
        if not (field["tag"] == "textarea" or (field["tag"] == "input"
                and (field["input_type"] or "text").casefold() in {"text", "email", "tel", "url"})):
            _fail("OWNED_ATS_REVIEWED_CONTROL_UNSUPPORTED")
        attribute = "name" if field["name"] else "id"
        control = page.locator(f'form [{attribute}="{binding.field_key}"]')
        if control.count() != 1:
            _fail("OWNED_ATS_REVIEW_STALE")
        answer = next(row for row in current["profile"]["answers"] if row["id"] == binding.answer_id)
        plan.append((control, answer["text"]))
    for control, value in plan:
        guard()
        control.fill(value, timeout=timeout())
        guard()
        if control.input_value(timeout=timeout()) != value:
            _fail("OWNED_ATS_ANSWER_READBACK_MISMATCH")


def upload_fixture_documents(page, contract, *, current, check=None):
    """Select exact prepared bytes using the real adapter on an already owned page.

    ``current`` contains freshly loaded arguments for ``freeze_fixture``. The
    caller must block external traffic before loading the trusted page; this
    helper neither navigates, fills answers, clicks nor submits. It checks the
    live DOM, origin and page/frame isolation at every adapter checkpoint.
    A reviewed custom binding never overrides the adapter's own review policy.
    """
    return _prepare_fixture(page, contract, current=current, check=check, reviewed=False)


def prepare_reviewed_fixture(page, contract, *, current, check=None):
    """Fill exact approved fixture answers, validate and select prepared bytes.

    This explicit fixture-only entry point permits only the immutable reviewed
    STANDARD field hashes. Public adapter classes and their conservative entry
    points remain unchanged. The caller still owns any separate submit consent.
    """
    return _prepare_fixture(page, contract, current=current, check=check, reviewed=True)


def _prepare_fixture(page, contract, *, current, check, reviewed):
    if not isinstance(current, dict):
        _fail("OWNED_ATS_REVIEW_STALE")
    contract = validate_fixture(contract, **current)
    adapter = _adapter(contract.provider)
    if reviewed and contract.provider == "lever":
        adapter = _ReviewedFixtureLeverAdapter(contract)
    elif reviewed and contract.provider == "ashby":
        adapter = _ReviewedFixtureAshbyAdapter(contract)

    def guard():
        if check is not None:
            check()
        validate_fixture(contract, **current)
        if (page.url != contract.page_url or page.context.pages != [page]
                or page.frames != [page.main_frame]
                or _live_template_digest(page) != contract.template_sha256):
            _fail("OWNED_ATS_REVIEW_STALE")

    remaining = getattr(check, "remaining_seconds", None)
    if callable(remaining):
        guard.remaining_seconds = remaining

    def timeout():
        return max(1, min(5000, int(remaining() * 1000))) if callable(remaining) else 5000

    try:
        guard()
        analysis = adapter.analyze_page(page, check=guard)
        if _digest(analysis) != contract.analysis_sha256:
            _fail("OWNED_ATS_REVIEW_STALE")
        if reviewed:
            _fill_reviewed_fields(page, contract, current, guard, timeout)
        validation = adapter.validate_page(page, analysis, check=guard)
        if validation.get("status") != "PASS":
            _fail("OWNED_ATS_ADAPTER_REVIEW_REQUIRED")
        documents = tuple(current["documents"])
        manifest = adapter.upload_mock_fixture_documents(page, analysis, documents, check=guard)
        guard()
        if page.locator("form").evaluate("form => form.checkValidity()", timeout=timeout()) is not True:
            _fail("OWNED_ATS_ADAPTER_REVIEW_REQUIRED")
        guard()
    except (OwnedATSFixtureError, OperationCancelled, OperationControlUnavailable, OperationTimedOut):
        raise
    except ValueError:
        _fail("OWNED_ATS_ADAPTER_REVIEW_REQUIRED")
    except Exception:  # noqa: BLE001 - Browser errors can contain applicant values.
        if check is not None:
            check()
        _fail("OWNED_ATS_BROWSER_UNAVAILABLE")
    return {"context": "OWNED_ATS_FIXTURE", "provider": contract.provider,
            "template_sha256": contract.template_sha256, "verification": "BROWSER_SELECTED_BYTES",
            "documents": manifest, "external_submission_enabled": False,
            **({"reviewed_field_count": len(contract.reviewed_fields)} if reviewed else {})}


def freeze_forwarding(*, workspace_mode, application_id, request_id, virtual_origin,
                      upstream_origin, routes):
    """Freeze an owned transport mapping, not a grant of submission permission.

    Application/request IDs and this entire payload belong in the caller's
    queued review snapshot. An allowlisted POST still needs the caller's normal
    policy, reservation, consent and receipt-aware recovery gates.
    """
    if workspace_mode != "FIXTURE":
        _fail("OWNED_ATS_FIXTURE_MODE_REQUIRED")
    if not isinstance(virtual_origin, str) or not isinstance(upstream_origin, str):
        _fail("OWNED_ATS_ORIGIN_INVALID")
    _origin(virtual_origin, virtual_origin + "/")
    if upstream_origin == "http://mock:8090":
        if os.environ.get("MJOBS_COMPOSE_MOCK") != "1":
            _fail("OWNED_ATS_ORIGIN_INVALID")
    else:
        _origin(upstream_origin, upstream_origin + "/")
        # Match the existing mock client's numeric host; other loopback aliases
        # are not new network destinations merely because the browser is local.
        if urlsplit(upstream_origin).hostname != "127.0.0.1":
            _fail("OWNED_ATS_ORIGIN_INVALID")
    if not isinstance(routes, (list, tuple)) or not 1 <= len(routes) <= 12:
        _fail("OWNED_ATS_FORWARDING_ROUTES_INVALID")
    normalized = []
    for row in routes:
        if not isinstance(row, (tuple, list)) or len(row) != 2:
            _fail("OWNED_ATS_FORWARDING_ROUTES_INVALID")
        method, path = row
        if (method not in ("GET", "POST") or not isinstance(path, str) or len(path) > 512
                or not re.fullmatch(r"/(?:[A-Za-z0-9_-]+/?)+", path, re.ASCII)
                or (method, path) in normalized):
            _fail("OWNED_ATS_FORWARDING_ROUTES_INVALID")
        normalized.append((method, path))
    return OwnedFixtureForwardingContract(_identifier(application_id), _identifier(request_id),
                                         virtual_origin, upstream_origin, tuple(sorted(normalized)))


def validate_forwarding(contract, **current):
    """Validate a persisted mapping against fresh authoritative runtime inputs."""
    if not isinstance(contract, (OwnedFixtureForwardingContract, dict)):
        _fail("OWNED_ATS_FORWARDING_STALE")
    try:
        actual = freeze_forwarding(**current)
        expected = asdict(contract) if isinstance(contract, OwnedFixtureForwardingContract) else contract
        matches = _digest(asdict(actual)) == _digest(expected)
    except (OwnedATSFixtureError, TypeError):
        _fail("OWNED_ATS_FORWARDING_STALE")
    if not matches:
        _fail("OWNED_ATS_FORWARDING_STALE")
    return actual


def _read_response(response, check):
    """Stop reading before retaining more than the fixture response limit."""
    content_type = response.headers.get("content-type", "")
    if (content_type.split(";", 1)[0] not in {"text/html", "application/json"}
            or "set-cookie" in response.headers or "content-encoding" in response.headers):
        _fail("OWNED_ATS_FORWARDING_RESPONSE_INVALID")
    length = response.headers.get("content-length")
    if length is not None and (not length.isascii() or not length.isdecimal() or int(length) > _MAX_BYTES):
        _fail("OWNED_ATS_FORWARDING_RESPONSE_INVALID")
    content = bytearray()
    for chunk in response.iter_bytes(chunk_size=65536):
        check()
        if len(content) + len(chunk) > _MAX_BYTES:
            _fail("OWNED_ATS_FORWARDING_RESPONSE_INVALID")
        content.extend(chunk)
    check()
    return bytes(content), content_type


class _OwnedFixtureFacade:
    """Owned browser transport; never creates a server receipt or retries a POST."""

    def __init__(self, browser, contract, current, check):
        self.contract = validate_forwarding(contract, **current)
        if check is not None:
            check()
        self._current = current
        self._check = check
        self._error = None
        self._control_error = None
        self._page = None
        remaining_seconds = getattr(check, "remaining_seconds", None)
        if callable(remaining_seconds):
            self.remaining_seconds = remaining_seconds
        self.context = browser.new_context(service_workers="block", accept_downloads=False)
        try:
            self.context.route("**/*", self._forward)
            self.context.route_web_socket("**/*", self._block_socket)
        except BaseException:
            self.context.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        """Close only this facade's browser context, never the caller's browser."""
        self.context.close()

    def __call__(self):
        self.assert_healthy()

    def assert_healthy(self):
        if self._control_error is not None:
            raise self._control_error
        if self._check is not None:
            self._check()
        if self._error is not None:
            _fail(self._error)
        validate_forwarding(self.contract, **self._current)
        if self._page is not None and (
                self.context.pages != [self._page] or self._page.frames != [self._page.main_frame]):
            _fail("OWNED_ATS_FORWARDING_CONTEXT_CHANGED")

    def upstream_url(self, observed_url, *, method):
        """Map an observed URL exactly; the caller still verifies the real receipt."""
        self.assert_healthy()
        if not isinstance(observed_url, str):
            _fail("OWNED_ATS_FORWARDING_REQUEST_BLOCKED")
        origin = self.contract.virtual_origin
        if not observed_url.startswith(origin + "/"):
            _fail("OWNED_ATS_FORWARDING_REQUEST_BLOCKED")
        path = observed_url[len(origin):]
        if (method, path) not in self.contract.routes:
            _fail("OWNED_ATS_FORWARDING_REQUEST_BLOCKED")
        return self.contract.upstream_origin + path

    def _block_socket(self, socket):
        self._error = self._error or "OWNED_ATS_FORWARDING_REQUEST_BLOCKED"
        socket.close(code=1008, reason="Owned fixture requests only")

    def _forward(self, route):
        try:
            self.assert_healthy()
            request = route.request
            if self._page is None:
                if len(self.context.pages) != 1:
                    _fail("OWNED_ATS_FORWARDING_CONTEXT_CHANGED")
                self._page = self.context.pages[0]
            if (request.frame != self._page.main_frame or not request.is_navigation_request()
                    or request.redirected_from is not None):
                _fail("OWNED_ATS_FORWARDING_REQUEST_BLOCKED")
            destination = self.upstream_url(request.url, method=request.method)
            body = request.post_data_buffer
            if body is not None and (not isinstance(body, bytes) or len(body) > 4_100_000):
                _fail("OWNED_ATS_FORWARDING_BODY_INVALID")
            headers = {}
            if request.method == "POST":
                content_type = request.headers.get("content-type", "")
                if (not body or content_type.split(";", 1)[0] not in {
                        "multipart/form-data", "application/x-www-form-urlencoded"}):
                    _fail("OWNED_ATS_FORWARDING_BODY_INVALID")
                headers["content-type"] = content_type
            elif body:
                _fail("OWNED_ATS_FORWARDING_BODY_INVALID")
            remaining = getattr(self._check, "remaining_seconds", None)
            timeout = max(0.001, min(5, remaining())) if callable(remaining) else 5
            expires = time.monotonic() + timeout

            def bounded_check():
                self.assert_healthy()
                if time.monotonic() >= expires:
                    _fail("OWNED_ATS_FORWARDING_UNAVAILABLE")

            self.assert_healthy()
            # Exact multipart bytes and content type are forwarded. No credentials,
            # host override, redirects or retry policy are inherited from the page.
            headers["accept-encoding"] = "identity"
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=timeout,
                              transport=httpx.HTTPTransport(retries=0)) as client, \
                    client.stream(request.method, destination, headers=headers, content=body) as response:
                bounded_check()
                if str(response.url) != destination or 300 <= response.status_code < 400:
                    _fail("OWNED_ATS_FORWARDING_REDIRECT_BLOCKED")
                content, content_type = _read_response(response, bounded_check)
                status = response.status_code
            self.assert_healthy()
            route.fulfill(status=status, body=content, headers={
                "content-type": content_type,
                "Content-Security-Policy": "default-src 'none'; form-action 'self'; base-uri 'none'; frame-src 'none'",
            })
        except (OperationCancelled, OperationControlUnavailable, OperationTimedOut) as error:
            self._control_error = error
            route.abort()
        except OwnedATSFixtureError as error:
            self._error = self._error or str(error)
            route.abort()
        except Exception:  # noqa: BLE001 - Never expose upstream/browser payloads in errors.
            self._error = self._error or "OWNED_ATS_FORWARDING_UNAVAILABLE"
            route.abort()


def open_fixture_facade(browser, contract, *, current, check=None):
    """Create a fresh isolated context mapping virtual loopback to an owned mock.

    Persist ``asdict(freeze_forwarding(...))`` alongside the application's exact
    reviewed fixture contract; pass fresh runtime inputs here. All browser
    requests except the exact navigation allowlist are aborted. Redirects and
    retries are disabled. Responses, including confirmation, come from the mock
    service. Explicit submit consent, at-most-once admission and receipt-aware
    recovery remain the caller's responsibility; this helper never clicks.
    Pass the returned callable facade as the preparation helper's ``check`` to
    retain both transport health and the operation's remaining-time budget.
    """
    if not isinstance(current, dict):
        _fail("OWNED_ATS_FORWARDING_STALE")
    return _OwnedFixtureFacade(browser, contract, current, check)
