"""Conservative metadata-only recognition for otherwise unsupported HTML forms.

This adapter deliberately does not fill controls, select documents, or submit
forms. A generic page has no provider contract, so every recognized field still
requires a person to review its meaning.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit

from services.applications.form_analysis import (
    MAX_METADATA_LENGTH,
    MAX_OPTIONS,
    analyze_controls,
)
from services.applications.form_html_context import (
    FormDisabledTracker,
    StaticFormContext,
    discover_single_form_id,
)


_MAX_URL_LENGTH = 2048
_MAX_CONTROLS = 100
_MAX_HTML_BYTES = 2 * 1024 * 1024
_SAFE_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:\-\[\]]{0,99}\Z")
_PHONE_LIKE = re.compile(r"\+?\d[\d .()\-]{6,}\d\Z")
_RAW_ROUTE_IDENTITY = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://([^/?#]*)([^?#]*)")
_RAW_TEXT_ELEMENTS = frozenset({"option", "script", "style", "textarea"})
_IGNORED_CONTENT_TAGS = frozenset({"template", "noscript"})
_SAFE_FIELD_TYPES = {
    "text", "email", "tel", "url", "number", "date", "datetime-local",
    "time", "month", "week", "search", "password", "checkbox", "radio",
    "file", "select", "textarea", "other",
}


def _plain_host(host: str) -> bool:
    """Reject host spellings that need URL decoding or are otherwise ambiguous."""
    return bool(re.fullmatch(r"[A-Za-z0-9.-]+", host)) and ".." not in host


def _safe_identifier(value):
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    if (not _SAFE_IDENTIFIER.fullmatch(normalized)
            or _PHONE_LIKE.fullmatch(normalized)):
        return None
    return normalized


class GenericHTMLApplicationAdapter:
    """Normalize HTTPS routes and inspect bounded control metadata only."""

    provider = "generic_html"

    def capabilities(self) -> dict[str, bool]:
        return {
            "route_normalization": True,
            "bounded_control_recognition": True,
            "human_review_for_unknown_fields": True,
            "form_metadata_extraction": True,
            "autofill": False,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        }

    def normalize_route(self, route: Mapping) -> dict | None:
        """Canonicalize a syntactically safe HTTPS route without fetching it."""
        if (not isinstance(route, Mapping)
                or not isinstance(route.get("provider"), str)
                or route["provider"].casefold() != self.provider):
            return None
        url = route.get("url")
        if (not isinstance(url, str) or not url or len(url) > _MAX_URL_LENGTH
                or any(char.isspace() or ord(char) < 32 for char in url)):
            return None
        raw_identity = _RAW_ROUTE_IDENTITY.match(url)
        if (raw_identity is None
                or any(not part.isascii() for part in raw_identity.groups())):
            return None
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return None
        host = parsed.hostname
        if (parsed.scheme.casefold() != "https" or not host or not _plain_host(host)
                or parsed.username is not None or parsed.password is not None
                or port not in (None, 443) or parsed.fragment):
            return None
        # Reject path spellings that an HTTP client or intermediary may normalize
        # differently, including literal traversal and Windows-style separators.
        if ("\\" in parsed.path
                or any(segment in {".", ".."} for segment in parsed.path.split("/"))
                or re.search(r"%(?:2f|5c|2e)", parsed.path, re.I)):
            return None
        normalized = urlunsplit(("https", host.casefold(), parsed.path or "/", parsed.query, ""))
        supplied_host = route.get("host")
        if supplied_host is not None and (
                not isinstance(supplied_host, str) or supplied_host.casefold() != host.casefold()):
            return None
        return {"provider": self.provider, "tenant": host.casefold(), "url": normalized}

    def recognize_controls(self, controls) -> dict:
        """Analyze at most 100 value-free controls; never return values or answers."""
        if not isinstance(controls, list) or len(controls) > _MAX_CONTROLS:
            return {"status": "UNKNOWN", "reason": "CONTROL_LIMIT_EXCEEDED"
                    if isinstance(controls, list) else "INVALID_CONTROL_LIST", "fields": []}
        return analyze_controls(controls)

    def analyze_form(self, html) -> dict:
        """Extract only bounded generic control metadata from supplied HTML.

        Values, checked state, option text and arbitrary page text are never
        returned. A generic form has no trusted question semantics, so its
        caller must keep every recognized field in human review.
        """
        controls, required, failure, ambiguous_indices = _extract_control_metadata(html)
        if failure is not None:
            return {"status": "UNKNOWN", "reason": failure, "fields": []}
        recognized = self.recognize_controls(controls)
        recognized_fields = recognized.get("fields")
        if not isinstance(recognized_fields, list):
            return {"status": "UNKNOWN", "reason": "CONTROL_METADATA_INVALID", "fields": []}
        for index in ambiguous_indices:
            if (isinstance(index, int) and 0 <= index < len(recognized_fields)
                    and isinstance(recognized_fields[index], Mapping)):
                recognized_fields[index]["ambiguous"] = True
                recognized_fields[index]["offline_eligible"] = False
        if ambiguous_indices and recognized.get("status") == "PASS":
            recognized = {
                **recognized,
                "status": "UNKNOWN",
                "reason": "AMBIGUOUS_CONTROL_IDENTITY",
            }
        fields = []
        for field in recognized_fields:
            if not isinstance(field, Mapping):
                return {"status": "UNKNOWN", "reason": "CONTROL_METADATA_INVALID", "fields": []}
            raw_id, raw_name = field.get("id"), field.get("name")
            safe_id = _safe_identifier(raw_id)
            safe_name = _safe_identifier(raw_name)
            raw_type = field.get("input_type") or field.get("tag")
            normalized_type = raw_type.casefold() if isinstance(raw_type, str) else "other"
            if normalized_type not in _SAFE_FIELD_TYPES:
                normalized_type = "other"
            sensitivity = field.get("sensitivity")
            if sensitivity == "CREDENTIAL":
                review_reason = "CREDENTIAL_FIELD"
            elif sensitivity == "SENSITIVE":
                review_reason = "SENSITIVE_FIELD"
            elif field.get("ambiguous") is True:
                review_reason = "AMBIGUOUS_FIELD"
            elif ((raw_id is not None and safe_id is None)
                  or (raw_name is not None and safe_name is None)):
                review_reason = "UNSAFE_IDENTIFIER"
            elif not safe_id and not safe_name:
                review_reason = "UNIDENTIFIABLE_FIELD"
            elif normalized_type == "other":
                review_reason = "UNSUPPORTED_FIELD_TYPE"
            else:
                review_reason = "UNKNOWN_QUESTION"
            index = field.get("index")
            required_value = (required[index] if isinstance(required, list)
                              and type(index) is int and 0 <= index < len(required) else False)
            fields.append({
                "id": safe_id, "name": safe_name, "type": normalized_type,
                "required": required_value is True,
                "review_reason": review_reason,
            })
        if recognized.get("status") != "PASS":
            reason = recognized.get("reason")
            if not isinstance(reason, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", reason):
                reason = "FORM_ANALYSIS_UNKNOWN"
            return {"status": "UNKNOWN", "reason": reason, "fields": fields}
        return {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": fields,
        }

    @staticmethod
    def requires_human_review(analysis) -> bool:
        """Generic fields are never authorized for automatic interpretation."""
        # Every recognized field needs review: generic metadata has no provider
        # contract, even when the shared analyzer found it unambiguous. Unknown
        # and malformed analyses also fail closed.
        return True


class _GenericControlParser(HTMLParser):
    """Small metadata-only parser for one static HTML form."""

    def __init__(self, form_id=None):
        super().__init__(convert_charrefs=True)
        self.form_id = form_id if isinstance(form_id, str) and form_id else None
        self.form_count = 0
        self.form_open = False
        self.form_closed = False
        self.malformed = False
        self.controls = []
        self.required = []
        self.labels_by_for = {}
        self.id_occurrences = {}
        self.ambiguous_indices = set()
        self.unresolved_label = False
        self.ambiguous_form_owner = False
        self._label_for = None
        self._label_has_for = False
        self._label_parts = None
        self._implicit_label_control = None
        self._implicit_label_parts = None
        self._label_unmodeled_target = False
        self._label_saw_synthetic = False
        self._label_saw_tracked = False
        self._label_in_form = False
        # Raw-text content is a control value or ignored document text, never
        # form markup. HTML ignores an XML-style self-closing slash on these
        # non-void elements, so they stay raw until their real end tag.
        self.raw_text_tag = None
        self.ignored_tag = None
        self.ignored_depth = 0
        self._table_depth = 0
        self._fostered_form_open = False
        self._disabled_tracker = FormDisabledTracker()
        self._context = StaticFormContext()
        self._select_control = None
        self._option_parts = None

    def _control_association(self, tag, values):
        if tag not in {"input", "select", "textarea"}:
            return "none"
        if "form" in values:
            if (self.form_id is not None
                    and values.get("form") == self.form_id):
                return "associated"
            return "foreign"
        return "associated" if self.form_open else "none"

    @staticmethod
    def _attrs(attrs):
        result = {}
        for key, value in attrs:
            normalized = key.casefold() if isinstance(key, str) else ""
            if not normalized or normalized in result:
                return None
            result[normalized] = value
        return result

    def _record_id(self, values, kind, index=None, in_form=None):
        element_id = values.get("id")
        if isinstance(element_id, str) and element_id:
            self.id_occurrences.setdefault(element_id, []).append({
                "kind": kind,
                "index": index,
                "in_form": (self.form_open if in_form is None else in_form),
            })

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        if self.raw_text_tag is not None:
            # Tags inside raw text are literal data; never parse them as
            # controls, labels, or prompts.
            return
        if self.ignored_tag is not None:
            if tag == self.ignored_tag:
                self.ignored_depth += 1
            return
        if tag in _IGNORED_CONTENT_TAGS:
            self.ignored_tag = tag
            self.ignored_depth = 1
            return
        values = self._attrs(attrs)
        if values is None:
            self.malformed = True
            return
        self._disabled_tracker.start_tag(tag, values)
        if tag in _RAW_TEXT_ELEMENTS:
            self.raw_text_tag = tag
        if tag == "option":
            self._option_parts = [] if self._select_control is not None else None
        if tag == "table":
            self._table_depth += 1
        if tag == "form":
            if (self._table_depth > 0 and not self.form_open
                    and self.form_count == 0):
                self.form_count += 1
                self._fostered_form_open = True
                self._record_id(values, "form", in_form=False)
                return
            self.form_count += 1
            if self.form_open or self.form_count > 1:
                self.malformed = True
            self.form_open = True
            self.form_closed = False
            self._record_id(values, "form", in_form=True)
            if self.form_count == 1:
                self._context.start_form()
            return
        if tag == "label":
            self._record_id(values, "other")
            if self._label_parts is not None:
                self.malformed = True
                return
            self._label_for = values.get("for")
            self._label_has_for = "for" in values
            self._label_parts = []
            self._implicit_label_control = None
            self._implicit_label_parts = []
            self._label_unmodeled_target = False
            self._label_saw_synthetic = False
            self._label_saw_tracked = False
            self._label_in_form = self.form_open
            if self.form_open:
                self._context.start_tag(tag, values)
            return
        is_control = tag in {"input", "select", "textarea"}
        if not is_control:
            self._record_id(values, "other")
            if (tag in {"button", "meter", "output", "progress"}
                    and self._label_parts is not None
                    and not self._label_has_for
                    and self._implicit_label_control is None
                    and not self._label_unmodeled_target):
                self._label_saw_synthetic = True
                self._label_unmodeled_target = True
            if self.form_open:
                self._context.start_tag(tag, values)
            return
        association = self._control_association(tag, values)
        if association in {"foreign", "none"}:
            if association == "foreign":
                self.ambiguous_form_owner = True
            self._record_id(values, "excluded_control")
            raw_type = values.get("type") if tag == "input" else tag
            outside_type = raw_type.casefold() if isinstance(raw_type, str) else "text"
            labelable = not (tag == "input" and outside_type == "hidden")
            if (self._label_parts is not None
                    and not self._label_has_for
                    and self._implicit_label_control is None):
                self._label_saw_synthetic = True
                if labelable:
                    self._label_unmodeled_target = True
            return
        if self._disabled_tracker.is_disabled(values):
            self._record_id(values, "disabled_control")
            disabled_raw_type = values.get("type") if tag == "input" else tag
            disabled_type = (disabled_raw_type.casefold()
                             if isinstance(disabled_raw_type, str) else "text")
            disabled_labelable = not (tag == "input" and disabled_type == "hidden")
            if (disabled_labelable and self._label_parts is not None
                    and not self._label_has_for
                    and self._implicit_label_control is None):
                self._implicit_label_control = -1
            return
        raw_type = values.get("type") if tag == "input" else tag
        input_type = raw_type.casefold() if isinstance(raw_type, str) else "text"
        if input_type in {"hidden", "submit", "reset", "button", "image"}:
            self._record_id(values, "excluded_control")
            if (self._label_parts is not None
                    and not self._label_has_for
                    and self._implicit_label_control is None):
                self._label_saw_synthetic = True
                if input_type != "hidden":
                    self._label_unmodeled_target = True
            return
        if len(self.controls) >= _MAX_CONTROLS:
            self.malformed = True
            return
        index = len(self.controls)
        self._record_id(values, "control", index)
        control = {
            "tag": tag,
            "name": values.get("name"),
            "id": values.get("id"),
            "input_type": input_type,
            "placeholder": values.get("placeholder"),
            "aria_label": values.get("aria-label"),
            "labels": [],
        }
        if (self._label_parts is not None and not self._label_has_for
                and self._implicit_label_control is None):
            self._label_saw_tracked = True
            if self._label_unmodeled_target:
                self.ambiguous_indices.add(index)
            else:
                self._implicit_label_control = index
        self.controls.append(control)
        self.required.append("required" in values)
        if tag == "select":
            self._select_control = control
        self._context.start_tag(tag, values, control=control)

    def handle_startendtag(self, tag, attrs):
        # HTML ignores an XML-style self-closing slash on non-void elements.
        # Synthesizing an end tag here would close textarea, label, form, and
        # raw-text containers too early and expose following content as live
        # markup or prompt text. Void elements have no end-tag state in this
        # parser, so every startend tag is handled as a start tag only.
        if self.raw_text_tag is not None:
            return
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        tag = tag.casefold()
        if self.raw_text_tag is not None:
            if tag == self.raw_text_tag:
                if tag == "option":
                    self._finish_option()
                self.raw_text_tag = None
                self._disabled_tracker.end_tag(tag)
                if self.form_open:
                    self._context.end_tag(tag)
            return
        if self.ignored_tag is not None:
            if tag == self.ignored_tag:
                self.ignored_depth -= 1
                if self.ignored_depth == 0:
                    self.ignored_tag = None
            return
        self._disabled_tracker.end_tag(tag)
        if tag == "table" and self._table_depth > 0:
            self._table_depth -= 1
        if tag in _RAW_TEXT_ELEMENTS:
            self.malformed = True
            return
        if tag == "form":
            if self._fostered_form_open:
                self._fostered_form_open = False
                self.form_closed = True
                return
            if not self.form_open:
                self.malformed = True
                return
            self.form_open = False
            self.form_closed = True
            self._context.end_form()
            return
        if tag == "label" and self._label_parts is not None:
            text = " ".join("".join(self._label_parts).split())
            if text:
                if self._label_has_for:
                    if isinstance(self._label_for, str) and self._label_for:
                        self.labels_by_for.setdefault(self._label_for, []).append(text)
                elif (not self._label_unmodeled_target
                      and type(self._implicit_label_control) is int
                      and 0 <= self._implicit_label_control < len(self.controls)):
                    self.controls[self._implicit_label_control]["labels"].append(text)
            if ((self._label_in_form or self._label_saw_tracked)
                    and not self._label_has_for
                    and self._implicit_label_control is None
                    and (self._label_unmodeled_target
                         or (self._label_saw_synthetic
                             and not self._label_saw_tracked))):
                self.unresolved_label = True
            self._label_for = None
            self._label_has_for = False
            self._label_parts = None
            self._implicit_label_control = None
            self._implicit_label_parts = None
            self._label_unmodeled_target = False
            self._label_saw_synthetic = False
            self._label_saw_tracked = False
            self._label_in_form = False
            if self.form_open:
                self._context.end_tag(tag)
            return
        if tag == "select":
            self._select_control = None
        if self.form_open:
            self._context.end_tag(tag)

    def _finish_option(self):
        parts = self._option_parts
        self._option_parts = None
        if parts is None or self._select_control is None:
            return
        text = " ".join("".join(parts).split())
        if not text:
            return
        if len(text) > MAX_METADATA_LENGTH:
            self.malformed = True
            return
        options = self._select_control.setdefault("options", [])
        if len(options) >= MAX_OPTIONS:
            self.malformed = True
            return
        options.append(text)

    def handle_data(self, data):
        # Text is used transiently only for sensitivity classification. It is
        # never placed in the adapter response or durable review receipt.
        if self.ignored_tag is not None:
            return
        if self.form_open and self.raw_text_tag is None and isinstance(data, str):
            self._context.data(data)
        if (self.raw_text_tag is None and self._label_parts is not None
                and isinstance(data, str)):
            self._label_parts.append(data)
        if (self.raw_text_tag == "option" and self._option_parts is not None
                and isinstance(data, str)):
            if sum(map(len, self._option_parts)) <= MAX_METADATA_LENGTH:
                self._option_parts.append(data)
            else:
                self.malformed = True


def _extract_control_metadata(html):
    if isinstance(html, bytes):
        if len(html) > _MAX_HTML_BYTES:
            return [], [], "HTML_TOO_LARGE", set()
        try:
            source = html.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            return [], [], "HTML_ENCODING_INVALID", set()
    elif isinstance(html, str):
        try:
            if len(html.encode("utf-8", errors="strict")) > _MAX_HTML_BYTES:
                return [], [], "HTML_TOO_LARGE", set()
        except UnicodeEncodeError:
            return [], [], "HTML_ENCODING_INVALID", set()
        source = html
    else:
        return [], [], "HTML_INPUT_INVALID", set()

    parser = _GenericControlParser(form_id=discover_single_form_id(source))
    try:
        parser.feed(source)
        parser.close()
    except Exception:
        return [], [], "HTML_PARSE_FAILED", set()
    if (parser.malformed or parser.form_count != 1 or parser.form_open
            or not parser.form_closed or parser._label_parts is not None
            or parser.raw_text_tag is not None
            or parser._option_parts is not None):
        return [], [], "FORM_STRUCTURE_UNSUPPORTED", set()
    if parser.form_id is not None:
        form_occurrences = parser.id_occurrences.get(parser.form_id, [])
        if (len(form_occurrences) != 1
                or form_occurrences[0].get("kind") != "form"):
            return [], [], "FORM_STRUCTURE_UNSUPPORTED", set()
    ready, _reason = parser._context.finish()
    if not ready:
        return [], [], "FORM_STRUCTURE_UNSUPPORTED", set()
    for label_id, texts in parser.labels_by_for.items():
        occurrences = parser.id_occurrences.get(label_id)
        if occurrences and occurrences[0]["kind"] == "control":
            index = occurrences[0]["index"]
            if (isinstance(index, int)
                    and 0 <= index < len(parser.controls)):
                parser.controls[index]["labels"].extend(texts)
        elif (occurrences and occurrences[0].get("in_form") is True
              and occurrences[0].get("kind") != "disabled_control"):
            parser.unresolved_label = True
    for control in parser.controls:
        control.update(parser._context.metadata_for(control))
    duplicate_ids = {
        element_id for element_id, occurrences in parser.id_occurrences.items()
        if len(occurrences) > 1
        and any(item["kind"] == "control" for item in occurrences)
    }
    for index, control in enumerate(parser.controls):
        if control.get("id") in duplicate_ids:
            parser.ambiguous_indices.add(index)
    if parser.unresolved_label:
        parser.ambiguous_indices.update(range(len(parser.controls)))
    if parser.ambiguous_form_owner:
        parser.ambiguous_indices.update(range(len(parser.controls)))
    if not parser.controls:
        return [], [], "NO_FORM_CONTROLS", set()
    return parser.controls, parser.required, None, parser.ambiguous_indices
