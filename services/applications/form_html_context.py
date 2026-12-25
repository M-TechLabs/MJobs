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
        self._control_headings = {}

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
            "headings": [],
            "legend": None,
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
            "headings": [],
            "legend": None,
        }
        return frame

    def start_tag(self, tag, attrs=None, *, control=None):
        """Record one start tag while the first form is open."""
        if not self._active:
            return
        if self._invalid:
            return
        tag = str(tag).casefold()
        if tag == "br":
            self.boundary()
            return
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

    def boundary(self):
        """Separate adjacent text segments across line breaks or comments."""
        if not self._active or not self._frames:
            return
        frame = self._frames[-1]
        if frame["hidden_text"]:
            return
        children = frame["children"]
        if children and children[-1]["kind"] == "text":
            parts = children[-1]["parts"]
            if parts and not parts[-1].endswith((" ", "\t", "\n", "\r")):
                parts.append(" ")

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

    def _assign_context(self, frame, containers, fieldsets):
        """Walk the frame tree in document order to bind headings and legends."""
        for entry in frame["children"]:
            if entry["kind"] == "control":
                heading = None
                for container in reversed(containers):
                    if container["heading"] is not None:
                        heading = container["heading"]
                        break
                self._control_headings[id(entry["control"])] = heading
                continue
            if entry["kind"] != "node":
                continue
            child = entry["frame"]
            tag = child["tag"]
            if tag in _HEADING_TAGS:
                text = self._frame_text(child, skip_nearby_children=False)
                if text and containers:
                    container = containers[-1]
                    container["headings"].append(text)
                    container["heading"] = text
            elif tag == "legend":
                text = self._frame_text(child, skip_nearby_children=False)
                if text:
                    for fieldset in reversed(fieldsets):
                        if fieldset["legend"] is None:
                            fieldset["legend"] = text
                        break
            child_containers = containers
            if tag in _CONTAINER_TAGS:
                child_containers = [*containers, child]
            child_fieldsets = fieldsets
            if tag == "fieldset":
                child_fieldsets = [*fieldsets, child]
            self._assign_context(child, child_containers, child_fieldsets)

    def _first_container_heading(self, frame):
        """Return main's first heading for the nearest container, if any."""
        while frame is not None:
            if frame["tag"] in _CONTAINER_TAGS and frame["headings"]:
                return frame["headings"][0]
            frame = frame["parent"]
        return None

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
            self._assign_context(self._root, [self._root], [])
            metadata = {}
            for control, parent, entry in self._controls:
                headings = []
                for value in (self._control_headings.get(id(control)),
                              self._first_container_heading(parent)):
                    if value and value not in headings:
                        headings.append(value)
                heading = " ".join(headings) if headings else None
                legend = None
                frame = parent
                while frame is not None:
                    if frame["tag"] == "fieldset":
                        legend = frame["legend"]
                        break
                    frame = frame["parent"]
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
