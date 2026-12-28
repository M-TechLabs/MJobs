"""Bounded HTML-to-text conversion that keeps posting block boundaries."""
from html import unescape
import re

from bs4 import BeautifulSoup
from bs4.element import Comment, NavigableString, Tag


_HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)"
    r"|content-visibility\s*:\s*hidden)"
    r"\s*(?:!\s*important\s*)?(?:;|$)",
    re.I,
)
_CSS_IMPORTANT = re.compile(r"!\s*important\s*$", re.I)
_SOURCE_WHITESPACE = re.compile(r"\s+")
_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "dd", "details", "div",
    "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form",
    "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "main",
    "nav", "ol", "p", "pre", "section", "table", "tbody", "td", "th",
    "thead", "tr", "ul",
}
_MAX_ENTITY_DECODE_PASSES = 8


def _style_declarations(style):
    """Return the winning declarations from an inline CSS style value."""
    parts = []
    current = []
    quote = ""
    escaped = False
    paren_depth = 0
    index = 0
    while index < len(style):
        character = style[index]
        if quote:
            current.append(character)
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = ""
            index += 1
            continue
        if character == "/" and style.startswith("/*", index):
            end = style.find("*/", index + 2)
            if end == -1:
                break
            index = end + 2
            continue
        if character in {"'", '"'}:
            quote = character
            current.append(character)
        elif character == "(":
            paren_depth += 1
            current.append(character)
        elif character == ")":
            paren_depth = max(0, paren_depth - 1)
            current.append(character)
        elif character == ";" and paren_depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(character)
        index += 1
    if current:
        parts.append("".join(current))
    winners = {}
    for part in parts:
        property_name, separator, value = part.partition(":")
        property_name = property_name.strip().casefold()
        if not separator or not property_name:
            continue
        value = value.strip()
        important = bool(_CSS_IMPORTANT.search(value))
        if important:
            value = _CSS_IMPORTANT.sub("", value).strip()
        previous = winners.get(property_name)
        if previous is not None and previous[0] and not important:
            continue
        winners[property_name] = (important, value.casefold())
    return {name: value for name, (_, value) in winners.items()}


def _style_effects(style):
    """Return whether an inline style hard-hides content and any visibility override."""
    if not isinstance(style, str):
        return False, None
    declarations = _style_declarations(style)
    if declarations.get("display", "") == "none":
        return True, None
    if declarations.get("content-visibility", "") == "hidden":
        return True, None
    visibility = declarations.get("visibility", "")
    if visibility in {"hidden", "collapse"}:
        return False, False
    if visibility in {"visible", "initial"}:
        return False, True
    return False, None


def structured_text(value):
    """Return safe readable text while preserving headings, paragraphs, and lists."""
    value = str(value or "")[:500_000]
    for _ in range(_MAX_ENTITY_DECODE_PASSES):
        decoded = unescape(value)
        if decoded == value:
            break
        value = decoded
    else:
        if unescape(value) != value:
            return ""

    parsed = BeautifulSoup(value, "html.parser")
    for element in parsed(("script", "style", "noscript", "template", "iframe", "object",
                           "embed", "head")):
        element.decompose()
    for element in list(parsed.find_all("title")):
        if element.parent is not None:
            element.decompose()
    visibility_overrides = {}
    for element in list(parsed.find_all(True)):
        if element.parent is None:
            continue
        aria_hidden = element.get("aria-hidden")
        style_hidden, visibility = _style_effects(element.get("style"))
        if element.has_attr("hidden") or (
            isinstance(aria_hidden, str) and aria_hidden.strip().casefold() == "true"
        ) or style_hidden:
            element.decompose()
            continue
        if visibility is not None:
            visibility_overrides[id(element)] = visibility
        if element.name == "dialog" and not element.has_attr("open"):
            element.decompose()
            continue
        if element.name == "details" and not element.has_attr("open"):
            summary = element.find("summary", recursive=False)
            for child in list(element.children):
                if child is summary:
                    continue
                if isinstance(child, NavigableString):
                    child.extract()
                else:
                    child.decompose()

    def prune_hidden_visibility(element, inherited_visible):
        visible = visibility_overrides.get(id(element), inherited_visible)
        has_visible_child = False
        hidden_whitespace = []
        for child in list(element.children):
            if isinstance(child, Comment):
                child.extract()
            elif isinstance(child, NavigableString):
                if not visible:
                    if child.strip():
                        child.extract()
                    else:
                        hidden_whitespace.append(child)
            elif isinstance(child, Tag):
                if prune_hidden_visibility(child, visible):
                    has_visible_child = True
                else:
                    child.decompose()
        if not visible and not has_visible_child:
            for child in hidden_whitespace:
                child.extract()
        return visible or has_visible_child

    for child in list(parsed.children):
        if isinstance(child, Comment):
            child.extract()
        elif isinstance(child, Tag) and not prune_hidden_visibility(child, True):
            child.decompose()

    def collapse_source_whitespace(element, preserve=False):
        for child in list(element.children):
            if isinstance(child, Comment):
                continue
            if isinstance(child, NavigableString):
                if not preserve:
                    text = str(child)
                    collapsed = _SOURCE_WHITESPACE.sub(" ", text)
                    if collapsed != text:
                        child.replace_with(NavigableString(collapsed))
            elif isinstance(child, Tag):
                collapse_source_whitespace(
                    child, preserve or child.name in {"pre", "textarea"},
                )

    collapse_source_whitespace(parsed)

    for element in list(parsed.find_all("br")):
        element.replace_with(NavigableString("\n"))

    for element in list(parsed.find_all("li")):
        element.insert_before(NavigableString("\n- "))
        element.insert_after(NavigableString("\n"))

    for element in list(parsed.find_all(_BLOCK_TAGS)):
        element.insert_before(NavigableString("\n"))
        element.insert_after(NavigableString("\n"))

    lines = []
    for line in parsed.get_text("", strip=False).splitlines():
        normalized = " ".join(line.split())
        if normalized:
            lines.append(normalized)
    return "\n".join(lines)
