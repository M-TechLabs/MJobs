"""Transient static-HTML context metadata for the shared form analyzer.

Static form consumers parse markup locally before any control is ever rendered.
This collector supplies the three remaining analyzer metadata sources from that
markup -- section headings, fieldset legends, and nearby text -- without
returning or persisting the source text. Callers merge the result into control
metadata for sensitivity classification and discard it from public reports.

The collector fails closed on pathological structure or oversized context so
reviewers never receive a partial classification as if it were complete.
"""
from __future__ import annotations

from html.parser import HTMLParser

MAX_CONTEXT_LENGTH = 500
MAX_CONTEXT_FRAMES = 10_000
MAX_CONTEXT_DEPTH = 256

_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
_CONTAINER_TAGS = {"section", "article", "main", "form"}
_NEARBY_BOUNDARY_TAGS = _CONTAINER_TAGS | {"fieldset"}
_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_HIDDEN_TEXT_TAGS = {
    "button", "label", "noscript", "option", "script", "select", "style",
    "template", "textarea", "title",
}
_SKIP_NEARBY_TAGS = _HIDDEN_TEXT_TAGS | _HEADING_TAGS | {"legend"}


def _normalize_text(parts) -> str:
    return " ".join("".join(parts).split())


def _normalize_segments(segments) -> str:
    return " ".join(" ".join(segments).split())


class FormDisabledTracker:
    """Track disabled fieldset inheritance and the first-legend exception."""

    def __init__(self):
        self._root = {
            "tag": None,
            "parent": None,
            "disabled": False,
            "first_legend": None,
        }
        self._frames = [self._root]

    def start_tag(self, tag, attrs=None):
        tag = str(tag).casefold()
        parent = self._frames[-1]
        frame = {
            "tag": tag,
            "parent": parent,
            "disabled": (
                tag == "fieldset" and isinstance(attrs, dict)
                and "disabled" in attrs
            ),
            "first_legend": None,
        }
        if (tag == "legend" and parent["tag"] == "fieldset"
                and parent["first_legend"] is None):
            parent["first_legend"] = frame
        if tag not in _VOID_TAGS:
            self._frames.append(frame)

    def end_tag(self, tag):
        tag = str(tag).casefold()
        if tag in _VOID_TAGS:
            return
        for index in range(len(self._frames) - 1, 0, -1):
            if self._frames[index]["tag"] == tag:
                del self._frames[index:]
                return

    def is_disabled(self, attrs=None):
        if isinstance(attrs, dict) and "disabled" in attrs:
            return True
        current = self._frames[-1]
        frame = current
        while frame is not None:
            if frame["tag"] == "fieldset" and frame["disabled"]:
                first_legend = frame["first_legend"]
                if first_legend is not None:
                    ancestor = current
                    while ancestor is not None and ancestor is not first_legend:
                        ancestor = ancestor["parent"]
                    if ancestor is first_legend:
                        frame = frame["parent"]
                        continue
                return True
            frame = frame["parent"]
        return False


_FORM_SCAN_RAW_TEXT_TAGS = frozenset({"option", "script", "style", "textarea"})
_FORM_SCAN_IGNORED_TAGS = frozenset({"template", "noscript"})


class _FormBoundaryScanner(HTMLParser):
    """Discover top-level form boundaries with the shared static HTML rules."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.raw_text_tag = None
        self.ignored_tag = None
        self.ignored_depth = 0
        self.forms = []

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        if self.raw_text_tag is not None:
            return
        if self.ignored_tag is not None:
            if tag == self.ignored_tag:
                self.ignored_depth += 1
            return
        if tag in _FORM_SCAN_IGNORED_TAGS:
            self.ignored_tag = tag
            self.ignored_depth = 1
            return
        if tag in _FORM_SCAN_RAW_TEXT_TAGS:
            self.raw_text_tag = tag
        if tag != "form":
            return
        form_id = None
        for name, value in attrs:
            if str(name).casefold() == "id":
                form_id = str(value or "")
                break
        self.forms.append(form_id)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        tag = tag.casefold()
        if self.raw_text_tag is not None:
            if tag == self.raw_text_tag:
                self.raw_text_tag = None
            return
        if self.ignored_tag is not None and tag == self.ignored_tag:
            self.ignored_depth -= 1
            if self.ignored_depth == 0:
                self.ignored_tag = None


def discover_single_form_id(source) -> str | None:
    """Return the sole form id when one inert form boundary is unambiguous."""
    if not isinstance(source, str):
        return None
    scanner = _FormBoundaryScanner()
    try:
        scanner.feed(source)
        scanner.close()
    except Exception:
        return None
    if scanner.raw_text_tag is not None or len(scanner.forms) != 1:
        return None
    form_id = scanner.forms[0]
    return form_id if isinstance(form_id, str) and form_id else None


class StaticFormContext:
    """Collect bounded context metadata for controls in one static HTML form."""

    def __init__(self):
        self._root = None
        self._frames = []
        self._active = False
        self._invalid = False
        self._frame_count = 0
        self._controls = []
        self._metadata = {}

    def start_form(self):
        if self._root is not None:
            self._active = False
            return
        self._root = {
            "tag": "form",
            "parent": None,
            "children": [],
            "hidden_text": False,
            "skip_nearby": False,
            "heading": None,
            "legend": None,
            "legend_count": 0,
        }
        self._frames = [self._root]
        self._active = True
        self._frame_count = 1

    def end_form(self):
        self._active = False
        self._frames = []

    def _new_frame(self, tag, parent, *, hidden_text, skip_nearby):
        frame = {
            "tag": tag,
            "parent": parent,
            "children": [],
            "hidden_text": hidden_text,
            "skip_nearby": skip_nearby,
            "heading": None,
            "legend": None,
            "legend_count": 0,
        }
        return frame

    def start_tag(self, tag, attrs=None, *, control=None):
        """Record one start tag while the first form is open."""
        if not self._active:
            return
        if self._invalid:
            return
        tag = str(tag).casefold()
        self._frame_count += 1
        if (self._frame_count > MAX_CONTEXT_FRAMES
                or len(self._frames) >= MAX_CONTEXT_DEPTH):
            self._invalid = True
            return
        parent = self._frames[-1]
        if control is not None:
            entry = {"kind": "control", "control": control}
            parent["children"].append(entry)
            self._controls.append((control, parent, entry))
            if tag in _VOID_TAGS:
                return
            frame = self._new_frame(
                tag, parent, hidden_text=True, skip_nearby=True,
            )
            self._frames.append(frame)
            return
        if tag in _VOID_TAGS:
            return
        hidden_text = parent["hidden_text"] or tag in _HIDDEN_TEXT_TAGS
        skip_nearby = parent["skip_nearby"] or tag in _SKIP_NEARBY_TAGS
        frame = self._new_frame(
            tag, parent, hidden_text=hidden_text, skip_nearby=skip_nearby,
        )
        parent["children"].append({"kind": "node", "frame": frame})
        self._frames.append(frame)

    def end_tag(self, tag):
        if not self._active or not self._frames:
            return
        tag = str(tag).casefold()
        if len(self._frames) == 1 and tag == "form":
            self._frames = []
            return
        for index in range(len(self._frames) - 1, 0, -1):
            if self._frames[index]["tag"] == tag:
                del self._frames[index:]
                return

    def data(self, text):
        if not self._active or not self._frames or not isinstance(text, str):
            return
        if not text or not text.strip():
            return
        frame = self._frames[-1]
        if frame["hidden_text"]:
            return
        children = frame["children"]
        if children and children[-1]["kind"] == "text":
            children[-1]["parts"].append(text)
        else:
            children.append({"kind": "text", "parts": [text]})

    def _frame_text(self, frame, *, skip_nearby_children):
        segments = []
        stack = list(reversed(frame["children"]))
        while stack:
            entry = stack.pop()
            if entry["kind"] == "text":
                segments.append("".join(entry["parts"]))
            elif entry["kind"] == "node":
                child = entry["frame"]
                if skip_nearby_children and child["skip_nearby"]:
                    continue
                stack.extend(reversed(child["children"]))
        text = _normalize_segments(segments)
        if len(text) > MAX_CONTEXT_LENGTH:
            raise ValueError("CONTEXT_METADATA_TOO_LONG")
        return text

    def _assign_context(self):
        """Walk the frame tree in document order to bind headings and legends."""
        scopes = []

        def walk(frame):
            scope = None
            if frame["tag"] in _CONTAINER_TAGS:
                scope = {"heading": None}
                scopes.append(scope)
            try:
                for entry in frame["children"]:
                    if entry["kind"] == "control":
                        headings = [active["heading"] for active in scopes
                                    if active["heading"] is not None]
                        entry["section_heading"] = (
                            " ".join(headings) if headings else None
                        )
                        continue
                    if entry["kind"] != "node":
                        continue
                    child = entry["frame"]
                    if child["tag"] in _HEADING_TAGS:
                        text = self._frame_text(child, skip_nearby_children=False)
                        if text and scopes:
                            scopes[-1]["heading"] = text
                    elif child["tag"] == "legend":
                        text = self._frame_text(child, skip_nearby_children=False)
                        target = frame
                        while target is not None and target["tag"] != "fieldset":
                            target = target["parent"]
                        if target is not None:
                            target["legend_count"] += 1
                            if target["legend_count"] > 1:
                                raise ValueError("AMBIGUOUS_CONTEXT_METADATA")
                            target["legend"] = text or None
                    walk(child)
            finally:
                if scope is not None:
                    scopes.pop()

        walk(self._root)

    def _contains_control(self, frame):
        stack = [frame]
        while stack:
            node = stack.pop()
            for item in node["children"]:
                if item["kind"] == "control":
                    return True
                if item["kind"] == "node":
                    stack.append(item["frame"])
        return False

    def _has_later_control(self, children, position):
        for item in children[position + 1:]:
            if item["kind"] == "control":
                return True
            if (item["kind"] == "node"
                    and self._contains_control(item["frame"])):
                return True
        return False

    def _sibling_text(self, parent, entry, step):
        frame = parent
        current = entry
        while frame is not None:
            children = frame["children"]
            index = None
            for position, item in enumerate(children):
                if item is current:
                    index = position
                    break
            if index is None:
                break
            position = index + step
            while 0 <= position < len(children):
                item = children[position]
                if item["kind"] == "control":
                    break
                if item["kind"] == "text":
                    text = _normalize_text(item["parts"])
                    if text:
                        if len(text) > MAX_CONTEXT_LENGTH:
                            raise ValueError("CONTEXT_METADATA_TOO_LONG")
                        if step > 0 and self._has_later_control(children, position):
                            break
                        return text
                elif item["kind"] == "node":
                    child = item["frame"]
                    if self._contains_control(child):
                        break
                    if (not child["skip_nearby"]
                            and child["tag"] not in _NEARBY_BOUNDARY_TAGS):
                        text = self._frame_text(
                            child, skip_nearby_children=True,
                        )
                        if text:
                            if (step > 0
                                    and self._has_later_control(children, position)):
                                break
                            return text
                position += step
            if frame["tag"] in _NEARBY_BOUNDARY_TAGS:
                break
            parent_frame = frame["parent"]
            if parent_frame is None:
                break
            parent_entry = None
            for item in parent_frame["children"]:
                if item["kind"] == "node" and item["frame"] is frame:
                    parent_entry = item
                    break
            if parent_entry is None:
                break
            current = parent_entry
            frame = parent_frame
        return ""

    def finish(self):
        """Finalize metadata. Return ``(ok, reason)`` without exposing text."""
        if self._invalid:
            return False, "INVALID_FORM_METADATA"
        if self._root is None:
            return True, None
        try:
            self._assign_context()
            metadata = {}
            for control, parent, entry in self._controls:
                heading = entry.get("section_heading")
                if heading is not None and len(heading) > MAX_CONTEXT_LENGTH:
                    raise ValueError("CONTEXT_METADATA_TOO_LONG")
                legends = []
                frame = parent
                while frame is not None:
                    if frame["tag"] == "fieldset" and frame["legend"] is not None:
                        legends.append(frame["legend"])
                    frame = frame["parent"]
                legend = " ".join(reversed(legends)) if legends else None
                if legend is not None and len(legend) > MAX_CONTEXT_LENGTH:
                    raise ValueError("CONTEXT_METADATA_TOO_LONG")
                before = self._sibling_text(parent, entry, -1)
                after = self._sibling_text(parent, entry, 1)
                nearby = _normalize_segments([before, after])
                if len(nearby) > MAX_CONTEXT_LENGTH:
                    raise ValueError("CONTEXT_METADATA_TOO_LONG")
                metadata[id(control)] = {
                    "nearby_text": nearby or None,
                    "section_heading": heading,
                    "fieldset_legend": legend,
                }
        except ValueError:
            return False, "INVALID_FORM_METADATA"
        self._metadata = metadata
        return True, None

    def metadata_for(self, control):
        return dict(self._metadata.get(id(control), {
            "nearby_text": None,
            "section_heading": None,
            "fieldset_legend": None,
        }))
