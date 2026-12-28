"""Bounded, value-free analysis of fetched Greenhouse form HTML."""
from __future__ import annotations

from html.parser import HTMLParser
import re

from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter
from services.applications.form_analysis import (
    MAX_CONTROLS,
    MAX_METADATA_LENGTH,
    MAX_OPTIONS,
    analyze_controls,
)
from services.applications.form_html_context import (
    FormDisabledTracker,
    StaticFormContext,
    discover_single_form_id,
)


MAX_FORM_HTML_BYTES = 2 * 1024 * 1024
_RAW_TEXT_ELEMENTS = frozenset({"option", "script", "style", "textarea"})
_IGNORED_CONTENT_TAGS = frozenset({"template", "noscript"})
_CHALLENGE_MARKERS = (
    "captcha", "recaptcha", "hcaptcha", "turnstile", "challenge", "cloudflare",
    "cf-chl-", "datadome", "perimeterx", "arkose", "funcaptcha", "geetest", "bot-check",
)
_SAFE_IDENTIFIER = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.:\-\[\]]{0,99}\Z")
_SAFE_TYPES = {
    "text", "email", "tel", "url", "number", "date", "datetime-local", "time",
    "month", "week", "search", "password", "checkbox", "radio", "file", "select", "textarea",
}


class _FormMetadataParser(HTMLParser):
    """Collect analyzer inputs while discarding control values and page text."""

    def __init__(self, form_id=None):
        super().__init__(convert_charrefs=True)
        self.form_id = form_id if isinstance(form_id, str) and form_id else None
        self.form_count = 0
        self.controls = []
        self.challenge_protected = False
        self.invalid = False
        self._active_form = False
        self._labels = []
        self._label_text = {}
        self.id_occurrences = {}
        self.ambiguous_indices = set()
        self.unresolved_label = False
        self.ambiguous_form_owner = False
        self._option = None
        self._select = None
        self._raw_text_tag = None
        self._ignored_tag = None
        self._ignored_depth = 0
        self._table_depth = 0
        self._disabled_tracker = FormDisabledTracker()
        self._context = StaticFormContext()

    def _control_association(self, tag, values):
        if tag not in {"input", "select", "textarea"}:
            return "none"
        if "form" in values:
            if (self.form_id is not None
                    and values.get("form") == self.form_id):
                return "associated"
            return "foreign"
        return "associated" if self._active_form else "none"

    def _challenge(self, value):
        text = str(value or "").casefold()
        if any(marker in text for marker in _CHALLENGE_MARKERS):
            self.challenge_protected = True

    @staticmethod
    def _attrs(attrs):
        names = [str(name).casefold() for name, _ in attrs]
        if len(names) != len(set(names)):
            return None
        return {str(name).casefold(): str(value or "") for name, value in attrs}

    def _record_id(self, values, kind, index=None, in_form=None):
        element_id = values.get("id")
        if isinstance(element_id, str) and element_id:
            self.id_occurrences.setdefault(element_id, []).append({
                "kind": kind,
                "index": index,
                "in_form": (self._active_form if in_form is None else in_form),
            })

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        if self._raw_text_tag is not None:
            return
        if self._ignored_tag is not None:
            if tag == self._ignored_tag:
                self._ignored_depth += 1
            return
        if tag in _IGNORED_CONTENT_TAGS:
            self._ignored_tag = tag
            self._ignored_depth = 1
            return
        values = self._attrs(attrs)
        if values is None:
            self.invalid = True
            return
        self._challenge(" ".join((*values.keys(), *values.values())))
        self._disabled_tracker.start_tag(tag, values)
        if tag in _RAW_TEXT_ELEMENTS:
            self._raw_text_tag = tag
        if tag == "table":
            self._table_depth += 1
        if tag == "form":
            if (self._table_depth > 0 and not self._active_form
                    and self.form_count == 0):
                self.form_count += 1
                self._record_id(values, "form", in_form=False)
                return
            self.form_count += 1
            self._active_form = self.form_count == 1
            self._record_id(values, "form", in_form=self._active_form)
            if self._active_form:
                self._context.start_form()
            return
        if tag == "label":
            self._record_id(values, "other")
            self._labels.append({
                "for": values.get("for"),
                "has_for": "for" in values,
                "first_control": None,
                "unmodeled_target": False,
                "saw_synthetic": False,
                "saw_tracked": False,
                "in_form": self._active_form,
                "parts": [],
            })
            if self._active_form:
                self._context.start_tag(tag, values)
            return
        is_control = tag in {"input", "select", "textarea"}
        association = self._control_association(tag, values)
        if is_control and association in {"foreign", "none"}:
            if association == "foreign":
                self.ambiguous_form_owner = True
            self._record_id(values, "excluded_control")
            if tag == "input":
                input_type = values.get("type", "text").casefold()
                labelable = input_type != "hidden"
            else:
                labelable = True
            for label in self._labels:
                if not label["has_for"] and label["first_control"] is None:
                    label["saw_synthetic"] = True
                    if labelable:
                        label["unmodeled_target"] = True
            return
        if tag == "option" and self._select is not None and not self._active_form:
            self._record_id(values, "other")
            self._option = {"parts": []}
            self._context.start_tag(tag, values)
            return
        if not is_control and not self._active_form:
            self._record_id(values, "other")
            if tag in {"button", "meter", "output", "progress"}:
                for label in self._labels:
                    if not label["has_for"] and label["first_control"] is None:
                        label["saw_synthetic"] = True
                        label["unmodeled_target"] = True
            return
        if is_control and self._disabled_tracker.is_disabled(values):
            self._record_id(values, "disabled_control")
            labelable = True
            if tag == "input":
                disabled_type = values.get("type", "text").casefold()
                labelable = disabled_type != "hidden"
            if labelable:
                for label in self._labels:
                    if not label["has_for"] and label["first_control"] is None:
                        label["first_control"] = -1
            return
        control = None
        if is_control:
            input_type = values.get("type", "text").casefold() if tag == "input" else tag
            if tag == "input" and input_type in {"hidden", "submit", "button", "reset", "image"}:
                self._record_id(values, "excluded_control")
                for label in self._labels:
                    if not label["has_for"] and label["first_control"] is None:
                        label["saw_synthetic"] = True
                        if input_type != "hidden":
                            label["unmodeled_target"] = True
                return
            if len(self.controls) >= MAX_CONTROLS + 1:
                self.invalid = True
                return
            index = len(self.controls)
            self._record_id(values, "control", index)
            for label in self._labels:
                if label["has_for"]:
                    continue
                label["saw_tracked"] = True
                if label["unmodeled_target"]:
                    self.ambiguous_indices.add(index)
                elif label["first_control"] is None:
                    label["first_control"] = index
            control = {
                "tag": tag,
                "labels": [],
                "name": values.get("name"),
                "id": values.get("id"),
                "placeholder": values.get("placeholder"),
                "aria_label": values.get("aria-label"),
                "input_type": input_type,
                "required": "required" in values or values.get("aria-required", "").casefold() == "true",
            }
            self.controls.append(control)
            if tag == "select":
                self._select = control
        else:
            self._record_id(values, "other")
            if tag in {"button", "meter", "output", "progress"}:
                for label in self._labels:
                    if not label["has_for"] and label["first_control"] is None:
                        label["saw_synthetic"] = True
                        label["unmodeled_target"] = True
        if tag == "option" and self._select is not None:
            self._option = {"parts": []}
        self._context.start_tag(tag, values, control=control)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_data(self, data):
        if self._ignored_tag is not None:
            return
        self._challenge(data)
        if self._raw_text_tag is not None:
            if self._raw_text_tag == "option" and self._option is not None:
                if sum(map(len, self._option["parts"])) <= MAX_METADATA_LENGTH:
                    self._option["parts"].append(data)
                else:
                    self.invalid = True
            return
        if self._active_form:
            self._context.data(data)
        for label in self._labels:
            if sum(map(len, label["parts"])) <= MAX_METADATA_LENGTH:
                label["parts"].append(data)
            else:
                self.invalid = True

    def _finish_option(self):
        if self._option is None:
            return
        text = " ".join(" ".join(self._option["parts"]).split())
        if text and self._select is not None:
            options = self._select.setdefault("options", [])
            if len(options) >= MAX_OPTIONS + 1:
                self.invalid = True
            else:
                options.append(text)
        self._option = None

    def handle_endtag(self, tag):
        tag = tag.casefold()
        if self._ignored_tag is not None:
            if tag == self._ignored_tag:
                self._ignored_depth -= 1
                if self._ignored_depth == 0:
                    self._ignored_tag = None
            return
        if self._raw_text_tag is not None:
            if tag == self._raw_text_tag:
                closing = self._raw_text_tag
                self._raw_text_tag = None
                self._disabled_tracker.end_tag(closing)
                if closing == "option":
                    self._finish_option()
                if self._active_form:
                    self._context.end_tag(tag)
            return
        self._disabled_tracker.end_tag(tag)
        if tag == "table" and self._table_depth > 0:
            self._table_depth -= 1
        if tag == "label" and self._labels:
            label = self._labels.pop()
            text = " ".join(" ".join(label["parts"]).split())
            if len(text) > MAX_METADATA_LENGTH:
                self.invalid = True
            elif text:
                if label["has_for"]:
                    if label["for"]:
                        self._label_text.setdefault(label["for"], []).append(text)
                elif (not label["unmodeled_target"]
                      and isinstance(label["first_control"], int)
                      and 0 <= label["first_control"] < len(self.controls)):
                    self.controls[label["first_control"]]["labels"].append(text)
            if ((label["in_form"] or label["saw_tracked"])
                    and not label["has_for"] and label["first_control"] is None
                    and (label["unmodeled_target"]
                         or (label["saw_synthetic"]
                             and not label["saw_tracked"]))):
                self.unresolved_label = True
        if tag == "option" and self._option is not None:
            self._finish_option()
        if tag == "select":
            self._select = None
        if tag == "form":
            if self._active_form:
                self._context.end_form()
            self._active_form = False
            return
        if self._active_form:
            self._context.end_tag(tag)

    def finish(self):
        if (self._labels or self._option is not None or self.invalid
                or self._raw_text_tag is not None):
            return {"status": "UNKNOWN", "reason": "INVALID_FORM_METADATA", "fields": []}
        if self.form_count == 0:
            return {"status": "UNKNOWN", "reason": "NO_FORM", "fields": []}
        if self.form_count != 1:
            return {"status": "UNKNOWN", "reason": "AMBIGUOUS_FORM", "fields": []}
        if self.form_id is not None:
            form_occurrences = self.id_occurrences.get(self.form_id, [])
            if (len(form_occurrences) != 1
                    or form_occurrences[0].get("kind") != "form"):
                return {"status": "UNKNOWN", "reason": "AMBIGUOUS_FORM", "fields": []}
        ready, _reason = self._context.finish()
        if not ready:
            return {"status": "UNKNOWN", "reason": "INVALID_FORM_METADATA", "fields": []}
        for label_id, texts in self._label_text.items():
            occurrences = self.id_occurrences.get(label_id)
            if occurrences and occurrences[0]["kind"] == "control":
                index = occurrences[0]["index"]
                if (isinstance(index, int)
                        and 0 <= index < len(self.controls)):
                    self.controls[index]["labels"].extend(texts)
            elif (occurrences and occurrences[0].get("in_form") is True
                  and occurrences[0].get("kind") != "disabled_control"):
                self.unresolved_label = True
        for control in self.controls:
            control.update(self._context.metadata_for(control))
        duplicate_ids = {
            element_id for element_id, occurrences in self.id_occurrences.items()
            if len([
                item for item in occurrences
                if item.get("kind") != "disabled_control"
            ]) > 1
            and any(item["kind"] == "control" for item in occurrences)
        }
        for index, control in enumerate(self.controls):
            if control.get("id") in duplicate_ids:
                self.ambiguous_indices.add(index)
        if self.unresolved_label:
            self.ambiguous_indices.update(range(len(self.controls)))
        if self.ambiguous_form_owner:
            self.ambiguous_indices.update(range(len(self.controls)))
        required = [control.get("required") is True for control in self.controls]
        controls = [{key: value for key, value in control.items() if key != "required"}
                    for control in self.controls]
        analysis = analyze_controls(controls)
        for field in analysis.get("fields", []):
            index = field.get("index")
            if isinstance(index, int) and 0 <= index < len(required):
                field["required"] = required[index]
        if self.ambiguous_indices:
            for field in analysis.get("fields", []):
                if field.get("index") in self.ambiguous_indices:
                    field["ambiguous"] = True
                    field["offline_eligible"] = False
            if analysis.get("status") == "PASS":
                analysis = {
                    **analysis,
                    "status": "UNKNOWN",
                    "reason": "AMBIGUOUS_CONTROL_IDENTITY",
                }
        return analysis


def _safe_identifier(value):
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    if not _SAFE_IDENTIFIER.fullmatch(normalized):
        return None
    if re.fullmatch(r"\+?\d[\d .()\-]{6,}\d", normalized):
        return None
    return normalized


def _sanitized_fields(analysis):
    fields = []
    for field in analysis.get("fields", []):
        sensitivity = field.get("sensitivity")
        ambiguous = field.get("ambiguous") is True
        identifier_invalid = ((field.get("id") and _safe_identifier(field.get("id")) is None)
                              or (field.get("name") and _safe_identifier(field.get("name")) is None))
        input_type = field.get("input_type") or field.get("tag")
        normalized_type = input_type.casefold() if isinstance(input_type, str) else ""
        if normalized_type not in _SAFE_TYPES:
            normalized_type = "other"
        if sensitivity == "CREDENTIAL":
            review_reason = "CREDENTIAL_FIELD"
        elif sensitivity == "SENSITIVE":
            review_reason = "SENSITIVE_FIELD"
        elif ambiguous:
            review_reason = "AMBIGUOUS_FIELD"
        elif identifier_invalid:
            review_reason = "UNSAFE_IDENTIFIER"
        elif not field.get("id") and not field.get("name"):
            review_reason = "UNIDENTIFIABLE_FIELD"
        elif normalized_type == "other":
            review_reason = "UNSUPPORTED_FIELD_TYPE"
        else:
            review_reason = None
        fields.append({
            "id": _safe_identifier(field.get("id")),
            "name": _safe_identifier(field.get("name")),
            "type": normalized_type,
            "required": field.get("required") is True,
            "review_reason": review_reason,
        })
    return fields


def analyze_form_html(provider, html, *, route_url):
    """Analyze fetched Greenhouse HTML into a bounded, value-free report.

    Fetching is intentionally outside this pure function; callers must use the
    repository's bounded public client before passing untrusted response bytes.
    """
    adapter = GreenhouseApplicationAdapter()
    normalized = adapter.normalize_route({"provider": provider, "url": route_url})
    if normalized is None:
        return {"status": "REVIEW_REQUIRED", "reason": "ROUTE_UNSUPPORTED", "fields": []}
    if isinstance(html, bytes):
        raw = html
    elif isinstance(html, str):
        if len(html) > MAX_FORM_HTML_BYTES:
            return {"status": "REVIEW_REQUIRED", "reason": "HTML_TOO_LARGE", "fields": []}
        try:
            raw = html.encode("utf-8")
        except UnicodeEncodeError:
            return {"status": "REVIEW_REQUIRED", "reason": "INVALID_FORM_HTML", "fields": []}
    else:
        return {"status": "REVIEW_REQUIRED", "reason": "INVALID_FORM_HTML", "fields": []}
    if len(raw) > MAX_FORM_HTML_BYTES:
        return {"status": "REVIEW_REQUIRED", "reason": "HTML_TOO_LARGE", "fields": []}

    text = raw.decode("utf-8", errors="replace")
    parser = _FormMetadataParser(form_id=discover_single_form_id(text))
    try:
        parser.feed(text)
        parser.close()
    except Exception:
        return {"status": "REVIEW_REQUIRED", "reason": "INVALID_FORM_HTML", "fields": []}
    if parser.challenge_protected:
        return {"status": "REVIEW_REQUIRED", "reason": "CHALLENGE_PROTECTED", "fields": []}

    analysis = parser.finish()
    fields = _sanitized_fields(analysis)
    if analysis.get("status") != "PASS":
        return {"status": "REVIEW_REQUIRED", "reason": analysis.get("reason") or "FORM_ANALYSIS_UNKNOWN",
                "fields": fields}
    if any(field["review_reason"] for field in fields):
        return {"status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW", "fields": fields}
    return {"status": "ANALYZED", "reason": None, "fields": fields}
