"""Value-free, bounded extraction of static Lever form control metadata.

Implemented surface: one bounded static HTML form (or a projected control
list) is inspected locally with the shared value-free analyzer. Only
allow-listed control attributes, label copy, and option labels are retained;
control values, answers, and selected options are discarded, and textarea
content is treated as a raw value that is never read as label metadata or
parsed as markup. HTML's self-closing slash is not an end tag for non-void
elements, so textarea/raw-text/label/form content stays raw or open until its
real end tag appears; unclosed elements fail closed.

Limitations: challenge-protected, malformed, multi-form, outside-control,
non-native interactive, and over-limit markup fail closed with a fixed reason
and no fields. This module performs no network request, browser navigation,
document upload, form interaction, or submission, and adds no anti-bot or
access-control circumvention.
"""
from __future__ import annotations

from collections.abc import Mapping
from html import unescape

from services.applications.form_analysis import analyze_controls
from services.applications.form_html_context import StaticFormContext


MAX_MARKUP_LENGTH = 100_000
_CONTROL_KEYS = {
    "tag", "label", "labels", "name", "id", "placeholder", "aria_label",
    "input_type", "nearby_text", "section_heading", "fieldset_legend", "options",
    "unsafe_text_context",
}
_DISCARDED_KEYS = {
    "value", "current_value", "selected_value", "checked", "answer", "answers",
    "current_answer", "selected_answer",
}
_HTML_ATTRIBUTES = {"name", "id", "for", "placeholder", "aria-label", "type"}
# HTML raw-text/RCDATA elements: their content is text, never form markup.
_RAW_TEXT_ELEMENTS = {
    "script", "style", "title", "textarea", "xmp", "iframe", "noembed",
    "noframes", "plaintext",
}
# Template and noscript content is parsed as markup in HTML. A balanced element
# is ignored; nesting one inside another is ambiguous and fails closed.
_AMBIGUOUS_CONTENT_ELEMENTS = {"template", "noscript"}
_ASCII_WHITESPACE = "\t\n\f\r "
_TAG_NAME_EXTRA = ":_.-"
_ATTR_NAME_EXTRA = "_:-."
_CHALLENGE_MARKERS = (
    "captcha", "recaptcha", "hcaptcha", "turnstile", "challenge", "cloudflare",
    "cf-chl-", "datadome", "perimeterx", "arkose", "funcaptcha", "geetest", "bot-check",
)
_TEXT_CHALLENGE_MARKERS = tuple(marker for marker in _CHALLENGE_MARKERS
                                if marker != "challenge")
_INTERACTIVE_ROLES = {
    "button", "checkbox", "combobox", "listbox", "option", "radio", "searchbox",
    "slider", "spinbutton", "switch", "textbox",
}


def _unknown(reason: str) -> dict:
    return {"status": "UNKNOWN", "reason": reason, "fields": []}


class _MarkupParseError(Exception):
    """Raised for malformed or ambiguous markup that must fail closed."""


def _project_controls(controls):
    if not isinstance(controls, list):
        return controls, []
    projected = []
    requiredness = []
    for control in controls:
        if not isinstance(control, Mapping):
            projected.append(control)
            requiredness.append(False)
            continue
        clean = {}
        invalid = False
        required = control.get("required") is True
        requiredness.append(required)
        for key, value in control.items():
            normalized = str(key).casefold()
            if normalized in _DISCARDED_KEYS or normalized == "required":
                continue
            if normalized not in _CONTROL_KEYS:
                invalid = True
                continue
            clean[normalized] = value
        if invalid:
            clean["__invalid_metadata__"] = True
        projected.append(clean)
    return projected, requiredness


class _StaticFormParser:
    """Collect labels/options attached to controls, ignoring all form values.

    The tokenizer accepts a strict HTML subset and raises ``_MarkupParseError``
    on malformed or ambiguous markup rather than guessing like a tolerant
    parser. Raw-text/RCDATA elements are consumed as text until their exact
    end tag; comments must be simple and closed. A balanced template/noscript
    element is ignored; a nested one fails closed.
    """

    def __init__(self):
        self.controls = []
        self.labels_by_id = {}
        self.label_stack = []
        self.option_index = None
        self.select_index = None
        self.ignored_stack = []
        self.challenge_protected = False
        self.unsupported_interactive_control = False
        self.requiredness = []
        self.invalid_attributes = False
        self.form_count = 0
        self.active_form = False
        self.outside_form_controls = False
        self.context = StaticFormContext()
        # HTML textarea content is a control value (raw text), not prompt copy
        # or markup. Track it so it cannot leak into labels or add controls.
        self.textarea_open = False

    def _challenge(self, value):
        text = str(value or "").casefold()
        if any(marker in text for marker in _CHALLENGE_MARKERS):
            self.challenge_protected = True

    def feed(self, source):
        source = str(source)
        n = len(source)
        i = 0
        while i < n:
            lt = source.find("<", i)
            if lt < 0:
                self._record_text(source[i:])
                return
            if lt > i:
                self._record_text(source[i:lt])
            i = lt
            if source.startswith("<!--", i):
                i = self._consume_comment(source, i)
                continue
            if source.startswith("<!", i):
                end = source.find(">", i + 2)
                if end < 0 or source[i + 2:end].strip().lower() != "doctype html":
                    raise _MarkupParseError
                i = end + 1
                continue
            if source.startswith("<?", i):
                raise _MarkupParseError
            if source.startswith("</", i):
                tag, i = self._parse_end_tag(source, i)
                self.handle_endtag(tag)
                continue
            if i + 1 < n and source[i + 1].isascii() and source[i + 1].isalpha():
                tag, attrs, _self_closing, i = self._parse_start_tag(source, i)
                self.handle_starttag(tag, attrs)
                if tag in _RAW_TEXT_ELEMENTS:
                    i = self._consume_raw_text(source, i, tag)
                continue
            self._record_text("<")
            i += 1

    def close(self):
        return None

    def _consume_comment(self, source, i):
        end = source.find("-->", i + 4)
        if end < 0:
            raise _MarkupParseError
        content = source[i + 4:end]
        # Keep only simple comments; reject malformed or nested forms such as
        # "-- >", "--!>" and "<!--" that tolerant parsers can terminate early.
        if "--" in content or "<" in content or ">" in content:
            raise _MarkupParseError
        self._separate_text()
        self.context.boundary()
        return end + 3

    def _parse_end_tag(self, source, i):
        n = len(source)
        j = i + 2
        if j >= n or not (source[j].isascii() and source[j].isalpha()):
            raise _MarkupParseError
        start = j
        j += 1
        while j < n:
            char = source[j]
            if char.isascii() and (char.isalnum() or char in _TAG_NAME_EXTRA):
                j += 1
            else:
                break
        tag = source[start:j].lower()
        while j < n and source[j] in _ASCII_WHITESPACE:
            j += 1
        if j >= n or source[j] != ">":
            raise _MarkupParseError
        return tag, j + 1

    def _parse_start_tag(self, source, i):
        n = len(source)
        j = i + 1
        if j >= n or not (source[j].isascii() and source[j].isalpha()):
            raise _MarkupParseError
        start = j
        j += 1
        while j < n:
            char = source[j]
            if char.isascii() and (char.isalnum() or char in _TAG_NAME_EXTRA):
                j += 1
            else:
                break
        tag = source[start:j].lower()
        attrs = []
        seen = set()
        while True:
            while j < n and source[j] in _ASCII_WHITESPACE:
                j += 1
            if j >= n:
                raise _MarkupParseError
            char = source[j]
            if char == ">":
                return tag, attrs, False, j + 1
            if char == "/":
                if j + 1 < n and source[j + 1] == ">":
                    return tag, attrs, True, j + 2
                raise _MarkupParseError
            if not (char.isascii() and (char.isalpha() or char in "_:")):
                raise _MarkupParseError
            name_start = j
            j += 1
            while j < n:
                next_char = source[j]
                if (next_char.isascii()
                        and (next_char.isalnum() or next_char in _ATTR_NAME_EXTRA)):
                    j += 1
                else:
                    break
            name = source[name_start:j].lower()
            while j < n and source[j] in _ASCII_WHITESPACE:
                j += 1
            value = None
            if j < n and source[j] == "=":
                j += 1
                while j < n and source[j] in _ASCII_WHITESPACE:
                    j += 1
                if j >= n:
                    raise _MarkupParseError
                quote = source[j]
                if quote in "\"'":
                    j += 1
                    end = source.find(quote, j)
                    if end < 0:
                        raise _MarkupParseError
                    raw = source[j:end]
                    if "\x00" in raw:
                        raise _MarkupParseError
                    value = unescape(raw)
                    j = end + 1
                    if (j < n and source[j] not in _ASCII_WHITESPACE
                            and source[j] not in ">/"):
                        raise _MarkupParseError
                else:
                    if quote in ">`<\"'`" or quote == "\x00":
                        raise _MarkupParseError
                    value_start = j
                    while j < n:
                        next_char = source[j]
                        if next_char in _ASCII_WHITESPACE or next_char == ">":
                            break
                        if next_char in "\"'`<" or next_char == "\x00":
                            raise _MarkupParseError
                        j += 1
                    if j == value_start:
                        raise _MarkupParseError
                    value = unescape(source[value_start:j])
            if name in seen:
                self.invalid_attributes = True
                raise _MarkupParseError
            seen.add(name)
            attrs.append((name, value))

    def _consume_raw_text(self, source, i, tag):
        n = len(source)
        if tag == "plaintext":
            self._record_text(source[i:], decode=False)
            return n
        while i < n:
            lt = source.find("<", i)
            if lt < 0:
                self._record_text(source[i:], decode=False)
                return n
            if lt > i:
                self._record_text(source[i:lt], decode=False)
            if tag == "script" and source.startswith("<!--", lt):
                # HTML5 script-data escaped states can change which end tag
                # closes a script; fail closed instead of guessing.
                raise _MarkupParseError
            if source.startswith("</", lt):
                name_start = lt + 2
                name_end = name_start + len(tag)
                if (name_end <= n
                        and source[name_start:name_end].lower() == tag):
                    boundary = source[name_end] if name_end < n else ""
                    if boundary == ">":
                        self.handle_endtag(tag)
                        return name_end + 1
                    if boundary in _ASCII_WHITESPACE:
                        j = name_end
                        while j < n and source[j] in _ASCII_WHITESPACE:
                            j += 1
                        if j < n and source[j] == ">":
                            self.handle_endtag(tag)
                            return j + 1
                        raise _MarkupParseError
                    if boundary == "/":
                        raise _MarkupParseError
            self._record_text("<", decode=False)
            i = lt + 1
        return n

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        if self.textarea_open:
            return
        names = [str(key).casefold() for key, _ in attrs]
        if len(names) != len(set(names)):
            self.invalid_attributes = True
        attr_map = {}
        for key, value in attrs:
            key = key.casefold()
            if key in _HTML_ATTRIBUTES and key not in attr_map:
                attr_map[key] = value
            self._challenge(key)
            self._challenge(value)

        all_attrs = {str(key).casefold(): str(value or "") for key, value in attrs}
        if self.ignored_stack:
            if tag in _AMBIGUOUS_CONTENT_ELEMENTS:
                raise _MarkupParseError
            return
        if tag in _AMBIGUOUS_CONTENT_ELEMENTS or (
                tag in _RAW_TEXT_ELEMENTS and tag != "textarea"):
            self.ignored_stack.append(tag)
            if self.active_form:
                self.context.start_tag(tag, all_attrs)
            return

        if tag == "form":
            self.form_count += 1
            self.active_form = True
            if self.form_count == 1:
                self.context.start_form()
            return
        if not self.active_form:
            if tag in {"input", "select", "textarea"}:
                self.outside_form_controls = True
            if tag == "textarea":
                self.ignored_stack.append("textarea")
            return

        role = all_attrs.get("role", "").casefold()
        if (role in _INTERACTIVE_ROLES
                or ("contenteditable" in all_attrs
                    and all_attrs["contenteditable"].casefold() != "false")):
            self.unsupported_interactive_control = True

        control = None
        if tag in {"input", "select", "textarea"}:
            if len(self.controls) < 101:
                control = {"tag": tag, "labels": [], "options": []}
                for key in ("name", "id", "placeholder"):
                    if key in attr_map:
                        control[key] = attr_map[key]
                if "aria-label" in attr_map:
                    control["aria_label"] = attr_map["aria-label"]
                if tag == "input":
                    control["input_type"] = attr_map.get("type") or "text"
                self.requiredness.append(
                    "required" in all_attrs
                    or all_attrs.get("aria-required", "").casefold() == "true"
                )
                self.controls.append(control)
                if tag == "select":
                    self.select_index = len(self.controls) - 1
                for label in self.label_stack:
                    label["wrapped_index"] = len(self.controls) - 1
            if tag == "textarea":
                # A textarea's initial content is its value, not a label or
                # markup. Self-closing syntax does not close it in HTML.
                self.textarea_open = True

        if tag == "label":
            self.label_stack.append({
                "for": attr_map.get("for"), "wrapped_index": None, "text": []
            })
        elif tag == "option" and self.select_index is not None:
            self.option_index = self.select_index
            if self.option_index < len(self.controls):
                self.controls[self.option_index]["options"].append("")
        if tag == "br":
            self._separate_text()
        self.context.start_tag(tag, all_attrs, control=control)

    def handle_startendtag(self, tag, attrs):
        # HTML ignores an XML-style self-closing slash on non-void elements.
        # Synthesizing an end tag here would close textarea, label, form, and
        # raw-text containers too early and expose following content as live
        # markup or prompt text. Void elements have no end-tag state in this
        # parser, so every startend tag is handled as a start tag only.
        if self.textarea_open:
            return
        self.handle_starttag(tag, attrs)

    def _separate_text(self):
        if self.textarea_open or self.ignored_stack or not self.active_form:
            return
        for label in self.label_stack:
            parts = label["text"]
            if parts and not parts[-1].endswith((" ", "\t", "\n", "\r")):
                parts.append(" ")
        if self.option_index is not None and self.option_index < len(self.controls):
            options = self.controls[self.option_index]["options"]
            if (options and options[-1]
                    and not options[-1].endswith((" ", "\t", "\n", "\r"))):
                options[-1] += " "

    def handle_comment(self, data):
        self._separate_text()
        self.context.boundary()

    def handle_endtag(self, tag):
        tag = tag.casefold()
        if self.textarea_open:
            if tag == "textarea":
                self.textarea_open = False
                self.context.end_tag(tag)
            return
        if self.ignored_stack:
            if self.ignored_stack[-1] == "plaintext":
                return
            if tag == self.ignored_stack[-1]:
                self.ignored_stack.pop()
                if self.active_form and not self.ignored_stack:
                    self.context.end_tag(tag)
            return
        if tag == "form":
            if self.active_form:
                self.context.end_form()
            self.active_form = False
            return
        if not self.active_form:
            return
        if tag == "option":
            self.option_index = None
        elif tag == "select":
            self.select_index = None
            # HTML permits the final option end tag to be omitted.
            self.option_index = None
        elif tag == "label" and self.label_stack:
            label = self.label_stack.pop()
            text = " ".join("".join(label["text"]).split())
            if text:
                wrapped = label["wrapped_index"]
                if wrapped is not None and wrapped < len(self.controls):
                    self.controls[wrapped]["labels"].append(text)
                if label["for"]:
                    self.labels_by_id.setdefault(label["for"], []).append(text)
        self.context.end_tag(tag)

    def _record_text(self, data, *, decode=True):
        if self.textarea_open:
            # Never retain or inspect a textarea's pre-filled control value.
            return
        text = unescape(data) if decode else data
        folded = str(text or "").casefold()
        if any(marker in folded for marker in _TEXT_CHALLENGE_MARKERS):
            self.challenge_protected = True
        if self.ignored_stack:
            return
        if not self.active_form:
            return
        self.context.data(text)
        for label in self.label_stack:
            label["text"].append(text)
        if self.option_index is not None and self.option_index < len(self.controls):
            options = self.controls[self.option_index]["options"]
            if options:
                options[-1] += text

    def finish(self):
        for control in self.controls:
            control_id = control.get("id")
            if control_id:
                control["labels"].extend(self.labels_by_id.get(control_id, []))
        return self.controls


def analyze_lever_markup(source) -> dict:
    """Analyze supplied static controls or HTML, returning shared safe metadata.

    Mapping controls are projected to the form analyzer's allowlist. Current
    values and answers are discarded before analysis. HTML input is parsed
    locally; only static control attributes, label text, and option labels are
    retained. Page text is treated as untrusted data and is never executed.
    Malformed or ambiguous markup fails closed with an empty field list.
    """
    if isinstance(source, str):
        if len(source) > MAX_MARKUP_LENGTH:
            return _unknown("MARKUP_LIMIT_EXCEEDED")
        parser = _StaticFormParser()
        try:
            parser.feed(source)
            parser.close()
            controls = parser.finish()
        except Exception:
            return _unknown("MARKUP_PARSE_FAILED")
        # Incomplete input cannot establish that every question was inspected.
        if (parser.invalid_attributes or parser.active_form or parser.label_stack
                or parser.ignored_stack or parser.select_index is not None
                or parser.option_index is not None or parser.textarea_open):
            return _unknown("MARKUP_PARSE_FAILED")
        ready, _reason = parser.context.finish()
        if not ready:
            return _unknown("MARKUP_PARSE_FAILED")
        if parser.form_count == 0:
            return _unknown("NO_FORM")
        if parser.form_count != 1:
            return _unknown("AMBIGUOUS_FORM")
        if parser.outside_form_controls:
            return _unknown("AMBIGUOUS_FORM")
        if parser.challenge_protected:
            return _unknown("CHALLENGE_PROTECTED")
        if parser.unsupported_interactive_control:
            return _unknown("UNSUPPORTED_INTERACTIVE_CONTROL")
        for control in controls:
            if isinstance(control, dict):
                control.update(parser.context.metadata_for(control))
        requiredness = parser.requiredness
        static_html = True
    else:
        controls = source
        requiredness = None
        static_html = False
    projected, projected_requiredness = _project_controls(controls)
    if requiredness is None:
        requiredness = projected_requiredness
    analysis = analyze_controls(projected)
    fields = analysis.get("fields")
    if isinstance(fields, list):
        for index, field in enumerate(fields):
            if isinstance(field, dict):
                field["required"] = (requiredness[index]
                                     if index < len(requiredness) else False)
                if static_html:
                    # Static page context is used only transiently for review
                    # classification and is never returned by this analyzer.
                    for key in ("nearby_text", "section_heading", "fieldset_legend"):
                        field[key] = None
    return analysis
