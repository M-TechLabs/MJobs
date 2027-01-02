"""Bounded HTML-to-text conversion that keeps posting block boundaries."""
from html import unescape
import math
import re

from bs4 import BeautifulSoup
from bs4.element import Comment, NavigableString, Tag


_HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)"
    r"|content-visibility\s*:\s*hidden)"
    r"\s*(?:!\s*important\s*)?(?:;|$)",
    re.I,
)
_CSS_IMPORTANT = re.compile(r"![ \t\n\r\f]*important[ \t\n\r\f]*$", re.I)
_SOURCE_WHITESPACE = re.compile(r"\s+")
_PREFORMATTED_TAGS = {"pre", "textarea"}
_CSS_WIDE_KEYWORDS = {"inherit", "initial", "unset", "revert", "revert-layer"}
_WHITE_SPACE_LEGACY = {
    "normal": ("collapse", "wrap"),
    "nowrap": ("collapse", "nowrap"),
    "pre": ("preserve", "nowrap"),
    "pre-wrap": ("preserve", "wrap"),
    "pre-line": ("preserve-breaks", "wrap"),
    "break-spaces": ("break-spaces", "wrap"),
    "collapse": ("collapse", "wrap"),
    "wrap": ("collapse", "wrap"),
    "preserve": ("preserve", "wrap"),
    "preserve-breaks": ("preserve-breaks", "wrap"),
    "preserve-spaces": ("preserve-spaces", "wrap"),
}
_WHITE_SPACE_COLLAPSE_VALUES = {
    "collapse", "discard", "preserve", "preserve-breaks", "preserve-spaces",
    "break-spaces",
}
_WHITE_SPACE_WRAP_VALUES = {"wrap", "nowrap"}
_OVERFLOW_VALUES = {"visible", "hidden", "clip", "scroll", "auto"}
_STYLE_INITIAL = {
    "display": "inline",
    "content-visibility": "visible",
    "clip": "auto",
    "clip-path": "none",
    "overflow-x": "visible",
    "overflow-y": "visible",
    "visibility": "visible",
    "white-space-collapse": "collapse",
    "width": "auto",
    "height": "auto",
    "max-width": "none",
    "max-height": "none",
    "min-width": "auto",
    "justify-items": "normal",
    "justify-self": "auto",
    "order": "0",
    "flex-grow": "0",
    "flex-shrink": "1",
    "flex-basis": "auto",
    "flex-direction": "row",
    "grid-template-columns": "none",
}
_INHERITED_STYLE_PROPERTIES = {"visibility", "white-space-collapse"}
_CLIP_RECT = re.compile(r"^rect\(\s*(.*?)\s*\)$", re.I | re.S)
_CLIP_INSET = re.compile(r"^inset\(\s*(.*?)\s*\)$", re.I | re.S)
_CLIP_CIRCLE = re.compile(r"^circle\(\s*([^)]*?)\s*\)$", re.I | re.S)
_CLIP_ELLIPSE = re.compile(r"^ellipse\(\s*([^)]*?)\s*\)$", re.I | re.S)
_CSS_LENGTH = re.compile(
    r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)([a-z%]*)$", re.I,
)
_ZERO_LENGTH = re.compile(
    r"^[+-]?(?:0+(?:\.0*)?|\.0+)(?:[eE][+-]?\d+)?(?:[a-z%]+)?$", re.I,
)
_CSS_NUMBER_TOKEN = re.compile(
    r"[+-]?(?:[0-9]*\.[0-9]+|[0-9]+)(?:e[+-]?[0-9]+)?([a-z%]*)", re.I | re.ASCII,
)
_CSS_MATH_FUNCTIONS = ("calc(", "min(", "max(", "clamp(")
_CSS_MATH_CONSTANTS = {
    "e": math.e,
    "pi": math.pi,
    "infinity": math.inf,
    "nan": math.nan,
}
_CSS_WHITESPACE = " \t\n\r\f"
_CSS_WHITESPACE_SPLIT = re.compile(r"[ \t\n\r\f]+")
_MAX_CSS_VAR_DEPTH = 8
_CSS_UNRESOLVED = "\x00css-unresolved"
_CSS_HEX_DIGITS = "0123456789abcdefABCDEF"
_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "dd", "details", "div",
    "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form",
    "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "main",
    "nav", "ol", "p", "pre", "section", "table", "tbody", "td", "th",
    "thead", "tr", "ul",
}
_BLOCK_FILL_TAGS = (
    _BLOCK_TAGS - {"table", "tbody", "thead", "tr", "td", "th"}
) | {"html", "body", "li"}
_BLOCK_DISPLAY_VALUES = {"block", "flow-root", "flex", "grid", "list-item"}
_INLINE_DISPLAY_VALUES = {
    "inline", "inline-block", "inline-flex", "inline-grid", "inline-table",
    "table", "table-cell", "table-row", "table-caption", "contents", "none",
}
_MAX_ENTITY_DECODE_PASSES = 8
_MAX_GRID_TRACKS = 1024
_GRID_FLEX_BREADTH = re.compile(
    r"[+-]?(?:[0-9]*\.[0-9]+|[0-9]+)(?:e[+-]?[0-9]+)?fr"
)
_GRID_LENGTH_UNITS = frozenset(
    "px cm mm q in pc pt em rem ex rex cap rcap ch rch ic ric lh rlh "
    "vw vh vi vb vmin vmax svw svh svi svb svmin svmax "
    "lvw lvh lvi lvb lvmin lvmax dvw dvh dvi dvb dvmin dvmax "
    "cqw cqh cqi cqb cqmin cqmax %".split()
)


def _decode_css_escapes(value):
    result = []
    index = 0
    length = len(value)
    while index < length:
        character = value[index]
        if character != "\\":
            result.append(character)
            index += 1
            continue
        index += 1
        if index >= length:
            break
        character = value[index]
        if character in {"\n", "\r", "\f"}:
            if character == "\r" and index + 1 < length and value[index + 1] == "\n":
                index += 2
            else:
                index += 1
            continue
        if character in _CSS_HEX_DIGITS:
            start = index
            end = min(length, index + 6)
            while index < end and value[index] in _CSS_HEX_DIGITS:
                index += 1
            code_point = int(value[start:index], 16)
            if index < length and value[index] in " \t\n\r\f":
                if value[index] == "\r" and index + 1 < length and value[index + 1] == "\n":
                    index += 2
                else:
                    index += 1
            if code_point == 0 or code_point > 0x10FFFF or 0xD800 <= code_point <= 0xDFFF:
                result.append("\ufffd")
            else:
                result.append(chr(code_point))
            continue
        result.append(character)
        index += 1
    return "".join(result)


def _style_entries(style):
    """Return inline CSS declarations in source order."""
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
        if character == "\\" and index + 1 < len(style):
            current.append(character)
            current.append(style[index + 1])
            index += 2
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
    entries = []
    for part in parts:
        property_name, separator, value = part.partition(":")
        if not separator:
            continue
        property_name = _decode_css_escapes(
            property_name.strip(_CSS_WHITESPACE)
        ).casefold()
        if not property_name:
            continue
        value = _decode_css_escapes(value.strip(_CSS_WHITESPACE)).strip(_CSS_WHITESPACE)
        important = bool(_CSS_IMPORTANT.search(value))
        if important:
            value = _CSS_IMPORTANT.sub("", value).strip(_CSS_WHITESPACE)
        entries.append((property_name, value.casefold(), important))
    return entries


def _expand_white_space(value):
    tokens = value.split()
    if len(tokens) == 1:
        token = tokens[0]
        if token in _CSS_WIDE_KEYWORDS:
            return token, token
        return _WHITE_SPACE_LEGACY.get(token)
    if len(tokens) == 2:
        first, second = tokens
        if first in _WHITE_SPACE_WRAP_VALUES and second in _WHITE_SPACE_COLLAPSE_VALUES:
            return second, first
        if second in _WHITE_SPACE_WRAP_VALUES and first in _WHITE_SPACE_COLLAPSE_VALUES:
            return first, second
    return None


def _css_whitespace_tokens(value):
    stripped = value.strip(_CSS_WHITESPACE)
    if not stripped:
        return []
    return _CSS_WHITESPACE_SPLIT.split(stripped)


def _normalize_css_whitespace(value):
    return " ".join(_css_whitespace_tokens(value))


def _is_css_ident_char(character):
    return (
        "a" <= character <= "z"
        or "A" <= character <= "Z"
        or "0" <= character <= "9"
        or character in "_-"
        or ord(character) >= 0x80
    )


def _skip_css_whitespace(value, index):
    length = len(value)
    while index < length and value[index] in _CSS_WHITESPACE:
        index += 1
    return index


def _skip_css_string(value, index):
    quote = value[index]
    index += 1
    length = len(value)
    while index < length:
        character = value[index]
        if character == "\\":
            index += 1
            if index >= length:
                return None
            if (
                value[index] == "\r"
                and index + 1 < length
                and value[index + 1] == "\n"
            ):
                index += 2
            else:
                index += 1
            continue
        if character == quote:
            return index + 1
        if character in "\n\r\f":
            return None
        index += 1
    return None


def _skip_css_escape(value, index):
    index += 1
    length = len(value)
    if index >= length:
        return None
    character = value[index]
    if character in "\n\r\f":
        if character == "\r" and index + 1 < length and value[index + 1] == "\n":
            return index + 2
        return index + 1
    if character in _CSS_HEX_DIGITS:
        count = 0
        while index < length and count < 6 and value[index] in _CSS_HEX_DIGITS:
            index += 1
            count += 1
        if index < length and value[index] in _CSS_WHITESPACE:
            if value[index] == "\r" and index + 1 < length and value[index + 1] == "\n":
                return index + 2
            return index + 1
        return index
    return index + 1


def _css_var_function_start(value, index):
    return (
        value[index:index + 3].casefold() == "var"
        and index + 3 < len(value)
        and value[index + 3] == "("
        and (
            index == 0
            or not (
                _is_css_ident_char(value[index - 1])
                or value[index - 1] == "\\"
            )
        )
    )


def _valid_custom_property_name(name):
    if not name.startswith("--") or len(name) == 2:
        return False
    index = 2
    length = len(name)
    while index < length:
        character = name[index]
        if character == "\\":
            index = _skip_css_escape(name, index)
            if index is None:
                return False
            continue
        if not _is_css_ident_char(character):
            return False
        index += 1
    return True


def _valid_css_value_syntax(value):
    stack = []
    closing = {")": "(", "]": "[", "}": "{"}
    index = 0
    length = len(value)
    while index < length:
        character = value[index]
        if character in {"'", '"'}:
            index = _skip_css_string(value, index)
            if index is None:
                return False
            continue
        if character == "\\":
            index = _skip_css_escape(value, index)
            if index is None:
                return False
            continue
        if _css_var_function_start(value, index):
            position = _skip_css_whitespace(value, index + 4)
            if not value.startswith("--", position):
                return False
            position += 2
            name_characters = 0
            while position < length:
                character = value[position]
                if character == "\\":
                    position = _skip_css_escape(value, position)
                    if position is None:
                        return False
                    name_characters += 1
                    continue
                if _is_css_ident_char(character):
                    position += 1
                    name_characters += 1
                    continue
                break
            if not name_characters:
                return False
            position = _skip_css_whitespace(value, position)
            if position >= length or value[position] not in ",)":
                return False
            stack.append("(")
            index = position
            continue
        if character in "([{":
            stack.append(character)
        elif character in ")]}":
            if not stack or stack[-1] != closing[character]:
                return False
            stack.pop()
        index += 1
    return not stack


def _parse_css_var_reference(value, start):
    length = len(value)
    position = _skip_css_whitespace(value, start + 4)
    if not value.startswith("--", position):
        return None
    name_start = position
    position += 2
    while position < length:
        character = value[position]
        if character == "\\":
            position = _skip_css_escape(value, position)
            if position is None:
                return None
            continue
        if _is_css_ident_char(character):
            position += 1
            continue
        break
    name = value[name_start:position].casefold()
    position = _skip_css_whitespace(value, position)
    if position >= length:
        return None
    if value[position] == ")":
        return start, position + 1, name, None
    if value[position] != ",":
        return None
    fallback_start = position + 1
    depth = 1
    position = fallback_start
    while position < length:
        character = value[position]
        if character in {"'", '"'}:
            position = _skip_css_string(value, position)
            if position is None:
                return None
            continue
        if character == "\\":
            position = _skip_css_escape(value, position)
            if position is None:
                return None
            continue
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                fallback = value[fallback_start:position].strip(_CSS_WHITESPACE)
                return start, position + 1, name, fallback
        position += 1
    return None


def _find_next_css_var(value, start):
    index = start
    length = len(value)
    while index < length:
        character = value[index]
        if character in {"'", '"'}:
            index = _skip_css_string(value, index)
            if index is None:
                return None
            continue
        if character == "\\":
            index = _skip_css_escape(value, index)
            if index is None:
                return None
            continue
        if _css_var_function_start(value, index):
            return _parse_css_var_reference(value, index)
        index += 1
    return None


def _resolve_css_vars(value, custom_properties):
    """Resolve inline var() references iteratively within a fixed depth bound."""
    if "var(" not in value.casefold():
        return "resolved", value
    if not _valid_css_value_syntax(value):
        return "invalid", None
    # Frame: [text, next index, depth, output pieces, fallback on failure].
    stack = [[value, 0, 0, [], None]]
    while stack:
        frame = stack[-1]
        text, index, depth = frame[0], frame[1], frame[2]
        reference = _find_next_css_var(text, index)
        if reference is None:
            result = "".join(frame[3]) + text[index:]
            stack.pop()
            if not stack:
                return "resolved", result
            stack[-1][3].append(result)
            continue
        start, end, name, fallback = reference
        if start > index:
            frame[3].append(text[index:start])
        frame[1] = end
        if depth >= _MAX_CSS_VAR_DEPTH:
            return "unknown", None
        property_value = custom_properties.get(name)
        if property_value == "initial":
            property_value = None
        elif property_value in _CSS_WIDE_KEYWORDS:
            return "unknown", None
        if property_value is not None:
            if "var(" not in property_value.casefold():
                frame[3].append(property_value)
                continue
            stack.append([property_value, 0, depth + 1, [], fallback])
            continue
        if fallback is not None:
            if "var(" not in fallback.casefold():
                frame[3].append(fallback)
                continue
            stack.append([fallback, 0, depth + 1, [], None])
            continue
        while stack:
            failed = stack.pop()
            if failed[4] is not None:
                stack.append([failed[4], 0, failed[2], [], None])
                break
        else:
            return "unset", None
    return "unset", None


def _inline_custom_properties(entries):
    properties = {}
    important_flags = {}
    for property_name, value, important in entries:
        if not property_name.startswith("--"):
            continue
        if not _valid_custom_property_name(property_name):
            continue
        if important_flags.get(property_name) and not important:
            continue
        if not _valid_css_value_syntax(value):
            continue
        properties[property_name] = value
        important_flags[property_name] = important
    return properties


def _valid_alignment(value, *, inline_axis, self_alignment):
    if value in {"normal", "stretch", "baseline", "first baseline", "last baseline"}:
        return True
    if self_alignment and value == "auto":
        return True
    if inline_axis and not self_alignment:
        parts = _css_whitespace_tokens(value)
        if value == "legacy" or (
            len(parts) == 2 and "legacy" in parts and bool({"left", "right", "center"}.intersection(parts))
        ):
            return True
    modifier, _, position = value.rpartition(" ")
    if modifier not in {"", "safe", "unsafe"}:
        return False
    if position in {"start", "end", "center", "self-start", "self-end", "flex-start", "flex-end"}:
        return True
    return (inline_axis and position in {"left", "right"}) or (
        self_alignment and position == "normal"
    )


def _place_inline_alignment(value, *, self_alignment):
    value = _normalize_css_whitespace(value)
    if value in _CSS_WIDE_KEYWORDS:
        return value
    tokens = _css_whitespace_tokens(value)
    if not tokens:
        return None
    # Each axis accepts one or two tokens, such as "start" or "safe start".
    for length in (2, 1):
        block = " ".join(tokens[:length])
        if not _valid_alignment(block, inline_axis=False, self_alignment=self_alignment):
            continue
        inline = " ".join(tokens[length:]) or block
        if _valid_alignment(inline, inline_axis=True, self_alignment=self_alignment):
            return inline
    return None


def _grid_order(value):
    if value in _CSS_WIDE_KEYWORDS:
        return value
    if re.fullmatch(r"[+-]?[0-9]+", value):
        return "0" if not value.lstrip("+-0") else value
    if value.startswith(_CSS_MATH_FUNCTIONS):
        if _evaluate_css_math(value, type_only=True) != 0:
            return None
        size = _evaluate_css_math(value)
        if size is None or size[1] != "":
            return value
        if -0.5 <= size[0] < 0.5:
            return "0"
        return value
    return None


def _parse_flex_number(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)", value):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _flex_number(value, default):
    parsed = _parse_flex_number(value)
    return default if parsed is None else parsed


def _is_flex_basis(value):
    if not isinstance(value, str):
        return False
    value = value.strip().casefold()
    if not value:
        return False
    if value in {"auto", "content"}:
        return True
    match = _CSS_LENGTH.fullmatch(value)
    if match is not None:
        number = float(match.group(1))
        if number < 0:
            return False
        return bool(match.group(2)) or number == 0.0
    if value.startswith(("calc(", "min(", "max(", "clamp(")):
        return _evaluate_css_math(value) is not None
    return False


def _split_css_whitespace(value):
    tokens = []
    current = []
    depth = 0
    quote = ""
    escaped = False
    for character in value:
        if quote:
            current.append(character)
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = ""
            continue
        if character in {"'", '"'}:
            quote = character
            current.append(character)
        elif character == "(":
            depth += 1
            current.append(character)
        elif character == ")":
            depth = max(0, depth - 1)
            current.append(character)
        elif character.isspace() and depth == 0:
            token = "".join(current).strip()
            if token:
                tokens.append(token)
            current = []
        else:
            current.append(character)
    if depth != 0 or quote:
        return None
    token = "".join(current).strip()
    if token:
        tokens.append(token)
    return tokens


def _expand_flex(value):
    tokens = _split_css_whitespace(value)
    if tokens is None:
        return None
    if not tokens:
        return None
    if len(tokens) == 1 and tokens[0] in {"none", "auto"}:
        if tokens[0] == "none":
            return "0", "0", "auto"
        return "1", "1", "auto"
    if len(tokens) == 1 and tokens[0] in _CSS_WIDE_KEYWORDS:
        return tokens[0], tokens[0], tokens[0]
    if len(tokens) == 1:
        if _parse_flex_number(tokens[0]) is not None:
            return tokens[0], "1", "0%"
        if _is_flex_basis(tokens[0]):
            return "1", "1", tokens[0]
        return None
    if len(tokens) == 2:
        if _parse_flex_number(tokens[0]) is None:
            return None
        if _parse_flex_number(tokens[1]) is not None:
            return tokens[0], tokens[1], "0%"
        if _is_flex_basis(tokens[1]):
            return tokens[0], "1", tokens[1]
        return None
    if len(tokens) == 3:
        if (
            _parse_flex_number(tokens[0]) is not None
            and _parse_flex_number(tokens[1]) is not None
            and _is_flex_basis(tokens[2])
        ):
            return tokens[0], tokens[1], tokens[2]
    return None


def _split_css_arguments(value):
    args = []
    current = []
    depth = 0
    for character in value:
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth < 0:
                return None
        if character == "," and depth == 0:
            args.append("".join(current).strip())
            current = []
            continue
        current.append(character)
    if depth != 0:
        return None
    args.append("".join(current).strip())
    return args


def _grid_column_tracks(value, allow_repeat=True):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.casefold() in _CSS_WIDE_KEYWORDS or text.casefold() == "none":
        return None
    tokens = []
    current = []
    paren_depth = 0
    bracket = False
    for character in text:
        if bracket:
            if character == "]":
                bracket = False
                token = "".join(current).strip()
                if token:
                    tokens.append(token)
                    current = []
            continue
        if character == "[" and paren_depth == 0:
            token = "".join(current).strip()
            if token:
                tokens.append(token)
                current = []
            bracket = True
            continue
        if character == "(":
            paren_depth += 1
            current.append(character)
        elif character == ")":
            if paren_depth == 0:
                return None
            paren_depth -= 1
            current.append(character)
        elif character.isspace() and paren_depth == 0:
            token = "".join(current).strip()
            if token:
                tokens.append(token)
                current = []
        else:
            current.append(character)
    if bracket or paren_depth != 0:
        return None
    token = "".join(current).strip()
    if token:
        tokens.append(token)
    expanded = []
    for token in tokens:
        if token.casefold().startswith("repeat(") and token.endswith(")"):
            if not allow_repeat:
                return None
            args = _split_css_arguments(token[len("repeat("):-1])
            if args is None or len(args) != 2 or re.fullmatch(r"[0-9]+", args[0]) is None:
                return None
            digits = args[0].lstrip("0")
            if not 1 <= len(digits) <= 2:
                return None
            count = int(digits)
            if count > 64:
                return None
            inner = _grid_column_tracks(args[1], allow_repeat=False)
            if inner is None or len(expanded) + len(inner) * count > _MAX_GRID_TRACKS:
                return None
            expanded.extend(inner * count)
        else:
            expanded.append(token)
            if len(expanded) > _MAX_GRID_TRACKS:
                return None
    return expanded or None


def _grid_track_breadth(value, allow_flex=False):
    if value in {"auto", "min-content", "max-content"}:
        return value
    if not value.isascii():
        return None
    is_math = value.startswith(_CSS_MATH_FUNCTIONS)
    size = _evaluate_css_math(value) if is_math else _css_length(value)
    if size is None or not math.isfinite(size[0]):
        return None
    number, unit = size
    if unit == "fr":
        return size if allow_flex and number >= 0 and _GRID_FLEX_BREADTH.fullmatch(value) else None
    if (unit in _GRID_LENGTH_UNITS and (is_math or number >= 0)) or (
        not is_math and unit == "" and number == 0
    ):
        return max(0, number), unit
    return None


def _grid_track_bounds(token):
    value = token.casefold()
    if value.startswith("minmax(") and value.endswith(")"):
        args = _split_css_arguments(value[len("minmax("):-1])
        if args is None or len(args) != 2:
            return None
        minimum = _grid_track_breadth(args[0])
        maximum = _grid_track_breadth(args[1], allow_flex=True)
        return (minimum, maximum) if minimum is not None and maximum is not None else None
    if value.startswith("fit-content(") and value.endswith(")"):
        limit = value[len("fit-content("):-1].strip()
        # The content minimum can exceed the limit, even when the limit is zero.
        return ("min-content", "max-content") if _valid_length_percentage(limit) else None
    breadth = _grid_track_breadth(value, allow_flex=True)
    if isinstance(breadth, tuple) and breadth[1] == "fr":
        return "auto", breadth
    return (breadth, breadth) if breadth is not None else None


def _cascade_states(style, *, entries=None):
    states = {name: None for name in _STYLE_INITIAL}
    entries = _style_entries(style) if entries is None else entries
    custom_properties = _inline_custom_properties(entries)

    def assign(property_name, value, important, order):
        current = states.get(property_name)
        if current is not None and current[0] and not important:
            return
        states[property_name] = (important, order, value)

    for order, (property_name, value, important) in enumerate(entries):
        if property_name.startswith("--"):
            continue
        if property_name == "-webkit-clip-path":
            property_name = "clip-path"
        if "var(" in value.casefold():
            var_status, resolved_value = _resolve_css_vars(value, custom_properties)
            if var_status == "invalid":
                continue
            if var_status == "unknown":
                if property_name == "overflow":
                    assign("overflow-x", _CSS_UNRESOLVED, important, order)
                    assign("overflow-y", _CSS_UNRESOLVED, important, order)
                elif property_name in {"place-items", "place-self"}:
                    target = "justify-self" if property_name == "place-self" else "justify-items"
                    assign(target, _CSS_UNRESOLVED, important, order)
                elif property_name in _STYLE_INITIAL:
                    assign(property_name, _CSS_UNRESOLVED, important, order)
                continue
            value = "unset" if var_status == "unset" else resolved_value
        if property_name == "all":
            if value not in _CSS_WIDE_KEYWORDS:
                continue
            for name, initial in _STYLE_INITIAL.items():
                if value == "initial":
                    assigned = initial
                elif value == "inherit":
                    assigned = "inherit"
                elif name in _INHERITED_STYLE_PROPERTIES:
                    assigned = "inherit" if value == "unset" else "revert"
                else:
                    assigned = initial
                assign(name, assigned, important, order)
        elif property_name == "white-space":
            expanded = _expand_white_space(value)
            if expanded is not None:
                assign("white-space-collapse", expanded[0], important, order)
        elif property_name == "white-space-collapse":
            if value in _WHITE_SPACE_COLLAPSE_VALUES or value in _CSS_WIDE_KEYWORDS:
                assign(property_name, value, important, order)
        elif property_name in {"place-items", "place-self"}:
            self_alignment = property_name == "place-self"
            target = "justify-self" if self_alignment else "justify-items"
            inline = _place_inline_alignment(value, self_alignment=self_alignment)
            if inline is not None:
                assign(target, inline, important, order)
        elif property_name == "overflow":
            tokens = value.split()
            if len(tokens) == 1 and (
                tokens[0] in _OVERFLOW_VALUES or tokens[0] in _CSS_WIDE_KEYWORDS
            ):
                assign("overflow-x", tokens[0], important, order)
                assign("overflow-y", tokens[0], important, order)
            elif len(tokens) == 2 and all(token in _OVERFLOW_VALUES for token in tokens):
                assign("overflow-x", tokens[0], important, order)
                assign("overflow-y", tokens[1], important, order)
        elif property_name in {
            "overflow-x", "overflow-y", "display", "content-visibility",
            "clip", "clip-path", "visibility",
            "width", "height", "max-width", "max-height", "min-width",
            "justify-items", "justify-self",
        }:
            if property_name == "min-width" and not _valid_min_width(value):
                continue
            if property_name in {"justify-items", "justify-self"} and value not in _CSS_WIDE_KEYWORDS:
                value = _normalize_css_whitespace(value)
                if not _valid_alignment(
                    value,
                    inline_axis=True,
                    self_alignment=property_name == "justify-self",
                ):
                    continue
            assign(property_name, value, important, order)
        elif property_name == "order":
            computed = _grid_order(value)
            if computed is not None:
                assign(property_name, computed, important, order)
        elif property_name == "flex":
            expanded = _expand_flex(value)
            if expanded is not None:
                assign("flex-grow", expanded[0], important, order)
                assign("flex-shrink", expanded[1], important, order)
                assign("flex-basis", expanded[2], important, order)
        elif property_name in {"flex-grow", "flex-shrink"}:
            if value in _CSS_WIDE_KEYWORDS or _parse_flex_number(value) is not None:
                assign(property_name, value, important, order)
        elif property_name == "flex-basis":
            if value in _CSS_WIDE_KEYWORDS or _is_flex_basis(value):
                assign(property_name, value, important, order)
        elif property_name == "flex-direction":
            if value in _CSS_WIDE_KEYWORDS or value in {
                "row", "row-reverse", "column", "column-reverse",
            }:
                assign(property_name, value, important, order)
        elif property_name == "grid-template-columns":
            assign(property_name, value, important, order)
    return {
        name: state[2] for name, state in states.items() if state is not None
    }


def _resolved_style(declared, parent_styles, block_level=False, grid_column_zero=None):
    """Resolve inline styles with parent values for inherited CSS-wide keywords."""
    resolved = {}
    for name, initial in _STYLE_INITIAL.items():
        parent_value = parent_styles.get(name, initial) if parent_styles else initial
        raw = declared.get(name)
        if name == "visibility":
            if raw in {"hidden", "visible", "collapse"}:
                value = raw
            elif raw == "initial":
                value = "visible"
            else:
                value = parent_value
        elif name in {"overflow-x", "overflow-y"}:
            if raw in _OVERFLOW_VALUES:
                value = raw
            elif raw == "inherit":
                value = parent_value
            else:
                value = initial
        elif name in {"width", "height", "max-width", "max-height", "min-width"}:
            if raw == "inherit":
                value = parent_value
            elif raw is None or raw in _CSS_WIDE_KEYWORDS:
                value = initial
            else:
                value = raw
            if isinstance(value, str) and value.endswith("%") and parent_styles:
                if name in {"width", "max-width", "min-width"}:
                    if grid_column_zero is None:
                        resolves_to_zero = parent_styles.get("display") not in {
                            "grid", "inline-grid",
                        } and _width_is_zero(parent_styles)
                    else:
                        resolves_to_zero = grid_column_zero
                else:
                    resolves_to_zero = _is_zero_size(parent_styles.get("height"))
                if resolves_to_zero:
                    value = "0"
            if (
                name == "min-width"
                and grid_column_zero is True
                and isinstance(value, str)
                and value.startswith(_CSS_MATH_FUNCTIONS)
            ):
                resolved_minimum = _evaluate_css_math(value, percentage_basis=0.0)
                if resolved_minimum is not None and math.isfinite(resolved_minimum[0]):
                    number, unit = resolved_minimum
                    if number <= 0:
                        value = "0"
                    elif unit and unit != "%":
                        value = f"{number}{unit}"
        elif name == "justify-items" and (raw is None or raw == "legacy" or raw in _CSS_WIDE_KEYWORDS - {"inherit"}):
            value = parent_value if "legacy" in _css_whitespace_tokens(parent_value) else initial
        elif name in _INHERITED_STYLE_PROPERTIES:
            if raw in {"inherit", "unset", "revert", "revert-layer"} or raw is None:
                value = parent_value
            elif raw == "initial":
                value = initial
            else:
                value = raw
        else:
            if raw is None:
                value = initial
            elif raw == "inherit":
                value = parent_value
            elif raw in _CSS_WIDE_KEYWORDS:
                value = initial
            else:
                value = raw
        resolved[name] = value
    if block_level and parent_styles and resolved.get("width") == "auto":
        parent_display = str(parent_styles.get("display", "")).strip().casefold()
        if parent_display not in {"flex", "inline-flex", "grid", "inline-grid"} and (
            _width_is_zero(parent_styles)
        ):
            resolved["width"] = "0"
    return resolved


_SCROLL_MIN_OVERFLOW = {"hidden", "scroll", "auto"}
_GRID_CONTAINER_PLACEMENT = {"grid", "grid-template", "grid-auto-flow", "writing-mode"}
_GRID_ITEM_PLACEMENT = {
    "grid-area", "grid-column", "grid-column-start", "grid-column-end",
    "grid-row", "grid-row-start", "grid-row-end", "position",
}


def _minimum_width_allows_zero(styles):
    minimum = styles.get("min-width", "auto")
    if minimum in {"auto", "initial", "unset", "revert", "revert-layer"}:
        return True
    math_value = _evaluate_css_math(minimum) if minimum.startswith(_CSS_MATH_FUNCTIONS) else None
    if math_value is not None:
        return math.isfinite(math_value[0]) and max(0.0, math_value[0]) == 0
    size = _css_length(minimum)
    return size is not None and (size[1] in _GRID_LENGTH_UNITS or size[1] == "") and size[0] == 0


def _valid_min_width(value):
    if value in _CSS_WIDE_KEYWORDS or value in {
        "auto", "min-content", "max-content", "fit-content", "stretch",
    }:
        return True
    if value.startswith("fit-content(") and value.endswith(")"):
        return _valid_length_percentage(value[len("fit-content("):-1].strip())
    return _valid_length_percentage(value)


def _valid_length_percentage(value):
    if value.startswith(_CSS_MATH_FUNCTIONS):
        return _evaluate_css_math(value, type_only=True) == 1
    if not _CSS_NUMBER_TOKEN.fullmatch(value):
        return False
    number, unit = _css_length(value)
    return (unit in _GRID_LENGTH_UNITS and number >= 0) or (unit == "" and number == 0)


def _width_is_zero(styles):
    return _is_zero_size(styles.get("width")) and _minimum_width_allows_zero(styles)


def _grid_track_is_zero(minimum, maximum, grid_width_zero, item_minimums_zero):
    """Return True for a zero track, False for a positive minimum, or None if unknown."""
    if isinstance(minimum, tuple):
        size, unit = minimum
        if size == 0 or (unit == "%" and grid_width_zero):
            # A fixed or flexible growth limit receives no free space at zero width.
            if isinstance(maximum, tuple) and (grid_width_zero or maximum[0] == 0):
                return True
        elif unit in {"px", "cm", "mm", "q", "in", "pc", "pt"}:
            return False
    if minimum == "auto" and item_minimums_zero and (
        grid_width_zero or (isinstance(maximum, tuple) and maximum[1] == "fr" and maximum[0] == 0)
    ):
        return True
    return None


def _grid_item_minimum_is_zero(declared, properties):
    # Scrollable overflow removes the automatic minimum. Explicit sizes and outer
    # box contributions can still give this item a positive minimum contribution.
    if (
        declared.get("overflow-x") not in _SCROLL_MIN_OVERFLOW
        or not _minimum_width_allows_zero(declared)
        or any(name.startswith(("padding", "margin", "border")) for name in properties)
        or properties.intersection({"inline-size", "min-inline-size", "aspect-ratio"})
    ):
        return False
    width = declared.get("width", "auto")
    size = _grid_track_breadth(width)
    return width == "auto" or (
        isinstance(size, tuple) and (size[0] == 0 or size[1] == "%")
    )


def _record_grid_item_tracks(element, styles, item_tracks):
    if styles["display"] not in {"grid", "inline-grid"}:
        return
    style = element.get("style")
    entries = _style_entries(style) if isinstance(style, str) else []
    properties = {name for name, _, _ in entries}
    if properties.intersection(_GRID_CONTAINER_PLACEMENT):
        return
    placed = []
    order_uncertain = False
    # Record placement while clipped and visually hidden items still occupy their tracks.
    for child in element.children:
        if isinstance(child, NavigableString) and not isinstance(child, Comment):
            if child.strip(" \t\r\n\f"):
                return  # Anonymous grid items can shift later auto-placed columns.
        if not isinstance(child, Tag):
            continue
        style = child.get("style")
        entries = _style_entries(style) if isinstance(style, str) else []
        declared = _cascade_states(style, entries=entries)
        if (
            child.has_attr("hidden")
            or declared.get("display") == "none"
            or (child.name == "dialog" and not child.has_attr("open"))
        ):
            continue
        child_properties = {name for name, _, _ in entries}
        if declared.get("display") == "contents" or child_properties.intersection(
            _GRID_ITEM_PLACEMENT
        ):
            return
        computed_order = declared.get("order", "0")
        if computed_order == "inherit":
            computed_order = styles["order"]
        if computed_order != "0" and computed_order not in _CSS_WIDE_KEYWORDS:
            order_uncertain = True
        placed.append((id(child), _grid_item_minimum_is_zero(declared, child_properties)))
    if not placed:
        return
    tracks = _grid_column_tracks(styles["grid-template-columns"])
    if not tracks:
        return
    bounds = [_grid_track_bounds(token) for token in tracks]
    if any(bound is None for bound in bounds):
        return  # An invalid or unsupported token leaves the whole declaration uncertain.
    grid_width_zero = _width_is_zero(styles) and not properties.intersection(
        {"inline-size", "min-inline-size"},
    )
    if order_uncertain and len(tracks) > 1:
        definitely_zero = all(
            _grid_track_is_zero(minimum, maximum, grid_width_zero, True) is True
            and _grid_track_is_zero(minimum, maximum, grid_width_zero, False) is True
            for minimum, maximum in bounds
        )
        if not definitely_zero:
            return
    minimums_zero = [True] * len(tracks)
    for index, (_, minimum_zero) in enumerate(placed):
        if not minimum_zero:
            minimums_zero[index % len(tracks)] = False
    zero_tracks = [
        _grid_track_is_zero(minimum, maximum, grid_width_zero, item_minimums_zero)
        for (minimum, maximum), item_minimums_zero in zip(bounds, minimums_zero)
    ]
    for index, (child_id, _) in enumerate(placed):
        item_tracks[child_id] = zero_tracks[index % len(tracks)]


def _apply_layout_sizing(declarations, parent_styles, grid_column_zero):
    if not parent_styles:
        return
    display = str(parent_styles.get("display", "")).strip().casefold()
    alignment = declarations.get("justify-self", "auto")
    if alignment == "auto":
        alignment = parent_styles.get("justify-items", "normal")
    stretches = alignment in {"normal", "safe normal", "unsafe normal", "stretch"}
    if display in {"grid", "inline-grid"} and grid_column_zero and stretches:
        width = declarations.get("width", "auto")
        if isinstance(width, str) and (
            width.strip().casefold() == "auto" or width.strip().endswith("%")
        ):
            declarations["width"] = "0"
    if display not in {"flex", "inline-flex"}:
        return
    direction = str(parent_styles.get("flex-direction", "row")).strip().casefold()
    vertical = direction in {"column", "column-reverse"}
    main_name = "height" if vertical else "width"
    overflow_name = "overflow-y" if vertical else "overflow-x"
    main_size = declarations.get(main_name, "auto")
    parent_main = parent_styles.get(main_name, "auto")
    parent_zero = _is_zero_size(parent_main)
    grow = _flex_number(declarations.get("flex-grow"), 0.0)
    shrink = _flex_number(declarations.get("flex-shrink"), 1.0)
    basis = str(declarations.get("flex-basis", "auto")).strip()
    basis_lower = basis.casefold()
    basis_valid = (
        basis_lower in {"auto", "content"}
        or basis_lower in _CSS_WIDE_KEYWORDS
        or _is_flex_basis(basis)
    )
    main_zero = _is_zero_size(main_size) or (
        isinstance(main_size, str) and main_size.strip().endswith("%")
        and _is_zero_size(parent_main)
    )
    overflow_main_hidden = declarations.get(overflow_name, "visible") in {
        "hidden", "clip",
    }
    if parent_zero and shrink > 0 and overflow_main_hidden:
        declarations[main_name] = "0"
        return
    if basis_valid and basis_lower not in {"auto", "content"} and (
        basis_lower not in _CSS_WIDE_KEYWORDS
    ):
        basis_zero = _is_zero_size(basis) or (
            basis_lower.endswith("%") and _is_zero_size(parent_main)
        )
        if basis_zero:
            declarations[main_name] = (
                "auto" if grow > 0 and not parent_zero else "0"
            )
        else:
            declarations[main_name] = basis
        return
    if main_zero and grow > 0 and not parent_zero:
        declarations[main_name] = "auto"


def _is_block_level(element, declared):
    display = declared.get("display")
    if display in _BLOCK_DISPLAY_VALUES:
        return True
    if display in _INLINE_DISPLAY_VALUES:
        return False
    return element.name in _BLOCK_FILL_TAGS


def _style_effects(style, parent_styles=None, element=None, grid_column_zero=None):
    declared = _cascade_states(style) if isinstance(style, str) else {}
    block_level = _is_block_level(element, declared) if element is not None else False
    declarations = _resolved_style(declared, parent_styles or {}, block_level, grid_column_zero)
    _apply_layout_sizing(declarations, parent_styles or {}, grid_column_zero)
    if declarations.get("display") == "none":
        return True, None, declarations
    if declarations.get("content-visibility") == "hidden":
        return True, None, declarations
    if _clip_rect_is_hidden(declarations.get("clip", "")):
        return True, None, declarations
    if _clip_path_is_hidden(declarations.get("clip-path", "")):
        return True, None, declarations
    if _overflow_clip_is_hidden(declarations):
        return True, None, declarations
    visibility = declarations.get("visibility", "visible")
    return False, visibility == "visible", declarations


def _css_length(value):
    match = _CSS_LENGTH.fullmatch(value.strip())
    if match is None:
        return None
    return float(match.group(1)), match.group(2).casefold()


def _is_zero_size(value, parent_value=None):
    if not isinstance(value, str):
        return False
    value = value.strip().casefold()
    if not value:
        return False
    if _ZERO_LENGTH.fullmatch(value):
        return True
    if value.endswith("%"):
        return parent_value is not None and _is_zero_size(parent_value)
    if value.startswith(_CSS_MATH_FUNCTIONS):
        result = _evaluate_css_math(value)
        return result is not None and result[0] == 0
    return False


def _math_add(left, right, subtract=False):
    left_value, left_unit = left
    right_value, right_unit = right
    if subtract:
        right_value = -right_value
    if left_value == 0:
        return right_value, right_unit
    if right_value == 0:
        return left_value, left_unit
    if left_unit != right_unit:
        return None
    return left_value + right_value, left_unit


def _math_multiply(left, right, divide=False):
    left_value, left_unit = left
    right_value, right_unit = right
    if divide:
        if right_value == 0 or right_unit != "":
            return None
        return (0.0 if left_value == 0 else left_value / right_value), left_unit
    if left_unit != "" and right_unit != "":
        return None
    return left_value * right_value, left_unit or right_unit


def _math_function(name, args):
    if name == "calc":
        return args[0] if len(args) == 1 else None
    if name in {"min", "max"}:
        if not args:
            return None
        units = {unit for _, unit in args}
        if len(units) == 1:
            numbers = [number for number, _ in args]
            value = min(numbers) if name == "min" else max(numbers)
            return value, args[0][1]
        if name == "min" and any(number == 0 for number, _ in args) and all(
            number >= 0 for number, _ in args
        ):
            return 0.0, next(unit for number, unit in args if number == 0)
        if name == "max" and all(number <= 0 for number, _ in args) and any(
            number == 0 for number, _ in args
        ):
            return 0.0, next(unit for number, unit in args if number == 0)
        return None
    if name == "clamp":
        if len(args) != 3:
            return None
        units = {unit for _, unit in args}
        if len(units) == 1 or all(number == 0 for number, _ in args):
            minimum, middle, maximum = (number for number, _ in args)
            return max(minimum, min(middle, maximum)), args[0][1]
    return None


def _evaluate_css_math(value, *, type_only=False, percentage_basis=None):
    """Evaluate supported math, or return its length exponent without resolving units."""
    if len(value) > 400:
        return None
    position = 0
    length = len(value)

    def skip_space(index):
        while index < length and value[index].isspace():
            index += 1
        return index

    def parse_expression(index):
        left, index = parse_term(index)
        if left is None:
            return None, index
        while True:
            space_before = index < length and value[index].isspace()
            index = skip_space(index)
            if index >= length or value[index] not in "+-":
                return left, index
            operator = value[index]
            after = index + 1
            if not space_before or after >= length or not value[after].isspace():
                return None, index
            right, index = parse_term(after)
            if right is None:
                return None, index
            if type_only:
                left = left if left == right else None
            else:
                left = _math_add(left, right, subtract=operator == "-")
            if left is None:
                return None, index

    def parse_term(index):
        left, index = parse_factor(index)
        if left is None:
            return None, index
        while True:
            next_index = skip_space(index)
            if next_index >= length or value[next_index] not in "*/":
                return left, index
            operator = value[next_index]
            right, index = parse_factor(next_index + 1)
            if right is None:
                return None, index
            if type_only:
                left = left - right if operator == "/" else left + right
            else:
                left = _math_multiply(left, right, divide=operator == "/")
            if left is None:
                return None, index

    def parse_factor(index):
        index = skip_space(index)
        if index >= length:
            return None, index
        character = value[index]
        if character == "(":
            result, index = parse_expression(index + 1)
            if result is None:
                return None, index
            index = skip_space(index)
            if index >= length or value[index] != ")":
                return None, index
            return result, index + 1
        match = _CSS_NUMBER_TOKEN.match(value, index)
        if match:
            unit = match.group(1).casefold()
            if type_only:
                if not unit:
                    return 0, match.end()
                # In a length-percentage context, percentages have length type.
                return (1 if unit in _GRID_LENGTH_UNITS else None), match.end()
            number = float(match.group(0)[:len(match.group(0)) - len(match.group(1))])
            if unit == "%" and percentage_basis is not None:
                return (percentage_basis * number / 100.0, "px"), match.end()
            return (number, unit), match.end()
        if character.isalpha():
            start = index
            while index < length and (value[index].isalpha() or value[index] == "-"):
                index += 1
            name = value[start:index].casefold()
            if index >= length or value[index] != "(":
                if name in _CSS_MATH_CONSTANTS:
                    if type_only:
                        return 0, index
                    return (_CSS_MATH_CONSTANTS[name], ""), index
                return None, index
            index += 1
            args = []
            while True:
                argument, index = parse_expression(index)
                if argument is None:
                    return None, index
                args.append(argument)
                index = skip_space(index)
                if index < length and value[index] == ",":
                    index += 1
                    continue
                if index < length and value[index] == ")":
                    index += 1
                    break
                return None, index
            if type_only:
                if name == "calc" and len(args) == 1:
                    return args[0], index
                if (name in {"min", "max"} or (name == "clamp" and len(args) == 3)) and len(set(args)) == 1:
                    return args[0], index
                return None, index
            return _math_function(name, args), index
        return None, index

    result, position = parse_factor(0) if type_only else parse_expression(0)
    if result is None or skip_space(position) != length:
        return None
    return result


def _length_span_empty(start, end):
    if end[0] > start[0]:
        return False
    return end[0] <= 0 or end[1] == start[1]


def _clip_rect_is_hidden(value):
    match = _CLIP_RECT.fullmatch(value.strip())
    if match is None:
        return False
    parts = [part for part in re.split(r"[,\s]+", match.group(1).strip()) if part]
    if len(parts) != 4:
        return False
    lengths = []
    for part in parts:
        if part.casefold() == "auto":
            lengths.append(None)
            continue
        length = _css_length(part)
        if length is None:
            return False
        lengths.append(length)
    top, right, bottom, left = lengths
    if right is not None and left is not None and _length_span_empty(left, right):
        return True
    return top is not None and bottom is not None and _length_span_empty(top, bottom)


def _clip_inset_is_hidden(value):
    match = _CLIP_INSET.fullmatch(value.strip())
    if match is None:
        return False
    body = re.split(r"\bround\b", match.group(1), maxsplit=1, flags=re.I)[0]
    tokens = body.split()
    if not tokens:
        return False
    values = []
    for token in tokens:
        if token.endswith("%"):
            try:
                values.append(float(token[:-1]))
            except ValueError:
                return False
        elif _ZERO_LENGTH.fullmatch(token):
            values.append(0.0)
        else:
            return False
    if len(values) == 1:
        top = right = bottom = left = values[0]
    elif len(values) == 2:
        top = bottom = values[0]
        right = left = values[1]
    elif len(values) == 3:
        top = values[0]
        right = left = values[1]
        bottom = values[2]
    elif len(values) == 4:
        top, right, bottom, left = values
    else:
        return False
    return top + bottom >= 100 or left + right >= 100


def _clip_circle_is_hidden(value):
    match = _CLIP_CIRCLE.fullmatch(value.strip())
    if match is None:
        return False
    body = re.split(r"\bat\b", match.group(1), maxsplit=1, flags=re.I)[0].strip()
    tokens = body.split()
    return bool(tokens and _ZERO_LENGTH.fullmatch(tokens[0]))


def _clip_ellipse_is_hidden(value):
    match = _CLIP_ELLIPSE.fullmatch(value.strip())
    if match is None:
        return False
    body = re.split(r"\bat\b", match.group(1), maxsplit=1, flags=re.I)[0].strip()
    tokens = body.split()
    return len(tokens) >= 2 and any(
        _ZERO_LENGTH.fullmatch(token) for token in tokens[:2]
    )


def _clip_path_is_hidden(value):
    return (
        _clip_inset_is_hidden(value)
        or _clip_circle_is_hidden(value)
        or _clip_ellipse_is_hidden(value)
    )


def _overflow_clip_is_hidden(declarations):
    hidden_x = declarations.get("overflow-x", "visible") in {"hidden", "clip"}
    hidden_y = declarations.get("overflow-y", "visible") in {"hidden", "clip"}
    if not hidden_x and not hidden_y:
        return False
    width_zero = _width_is_zero(declarations) or (
        _is_zero_size(declarations.get("max-width"))
        and _minimum_width_allows_zero(declarations)
    )
    height_zero = any(
        _is_zero_size(declarations.get(name, ""))
        for name in ("height", "max-height")
    )
    return (hidden_x and width_zero) or (hidden_y and height_zero)


def _collapse_pre_line(value):
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    collapsed = re.sub(r"[^\S\n]+", " ", value)
    return re.sub(r" *\n *", "\n", collapsed)


def _white_space_mode(element, inherited):
    style = element.get("style")
    declared = (
        _cascade_states(style).get("white-space-collapse")
        if isinstance(style, str) else None
    )
    if declared in {"inherit", "unset"}:
        return inherited
    if declared == "initial":
        return "normal"
    if declared in {"revert", "revert-layer"}:
        return "pre" if element.name in _PREFORMATTED_TAGS else inherited
    modes = {
        "collapse": "normal",
        "discard": "normal",
        "preserve": "pre",
        "preserve-breaks": "pre-line",
        "preserve-spaces": "pre-spaces",
        "break-spaces": "pre",
    }
    if declared in modes:
        return modes[declared]
    return "pre" if element.name in _PREFORMATTED_TAGS else inherited


_PUA_MARKER_START = 0xE000
_PUA_MARKER_END = 0xF900


def _placeholder_marker(*texts):
    used = set()
    for text in texts:
        used.update(text)
    for code_point in range(_PUA_MARKER_START, _PUA_MARKER_END):
        candidate = chr(code_point)
        if candidate not in used:
            return candidate
    # Every single private-use character is present. Select a two-character
    # private-use marker absent from both inputs in one linear pass rather than
    # growing a fallback prefix with repeated full-input scans.
    observed_pairs = set()
    for text in texts:
        for index in range(len(text) - 1):
            first = text[index]
            second = text[index + 1]
            if (
                "\ue000" <= first <= "\uf8ff"
                and "\ue000" <= second <= "\uf8ff"
            ):
                observed_pairs.add((ord(first) << 16) | ord(second))
    for first_code in range(_PUA_MARKER_START, _PUA_MARKER_END):
        first = chr(first_code)
        prefix = first_code << 16
        for second_code in range(_PUA_MARKER_START, _PUA_MARKER_END):
            if (prefix | second_code) not in observed_pairs:
                return first + chr(second_code)
    return None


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

    parsed = BeautifulSoup(
        value, "html.parser",
        parser_kwargs={"on_duplicate_attribute": "ignore"},
    )
    for element in parsed.find_all(sorted(_PREFORMATTED_TAGS)):
        if element.contents and isinstance(element.contents[0], NavigableString):
            first = element.contents[0]
            text = str(first)
            if text.startswith("\r\n"):
                text = text[2:]
            elif text.startswith(("\r", "\n")):
                text = text[1:]
            if text != str(first):
                first.replace_with(NavigableString(text))
    for element in parsed(("script", "style", "noscript", "template", "iframe", "object",
                           "embed", "head")):
        element.decompose()
    for element in list(parsed.find_all("title")):
        if element.parent is not None:
            element.decompose()
    computed_styles = {}
    visibility_overrides = {}
    grid_item_tracks = {}
    for element in list(parsed.find_all(True)):
        if element.parent is None:
            continue
        aria_hidden = element.get("aria-hidden")
        parent_styles = computed_styles.get(id(element.parent), {})
        grid_column_zero = grid_item_tracks.pop(id(element), None)
        style_hidden, visibility, computed = _style_effects(
            element.get("style"), parent_styles, element, grid_column_zero,
        )
        if element.has_attr("hidden") or (
            isinstance(aria_hidden, str) and aria_hidden.strip().casefold() == "true"
        ) or style_hidden:
            element.decompose()
            continue
        computed_styles[id(element)] = computed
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
        _record_grid_item_tracks(element, computed, grid_item_tracks)

    def prune_hidden_visibility(root, inherited_visible):
        results = {}
        pending = {}
        stack = [(root, inherited_visible, False)]
        while stack:
            element, inherited, visited = stack.pop()
            if not visited:
                visible = visibility_overrides.get(id(element), inherited)
                hidden_whitespace = []
                tag_children = []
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
                        tag_children.append(child)
                pending[id(element)] = (visible, hidden_whitespace, tag_children)
                stack.append((element, visible, True))
                for child in reversed(tag_children):
                    stack.append((child, visible, False))
            else:
                visible, hidden_whitespace, tag_children = pending.pop(id(element))
                has_visible_child = False
                for child in tag_children:
                    if results.pop(id(child), False):
                        has_visible_child = True
                    else:
                        child.decompose()
                if not visible and not has_visible_child:
                    for child in hidden_whitespace:
                        child.extract()
                results[id(element)] = visible or has_visible_child
        return results.get(id(root), False)

    for child in list(parsed.children):
        if isinstance(child, Comment):
            child.extract()
        elif isinstance(child, Tag) and not prune_hidden_visibility(child, True):
            child.decompose()

    white_space_modes = {}

    white_space_stack = [
        (child, "normal")
        for child in reversed(list(parsed.children))
        if isinstance(child, Tag)
    ]
    while white_space_stack:
        element, inherited = white_space_stack.pop()
        mode = _white_space_mode(element, inherited)
        white_space_modes[id(element)] = mode
        for child in reversed(list(element.children)):
            if isinstance(child, Tag):
                white_space_stack.append((child, mode))

    collapse_stack = [(parsed, "normal")]
    while collapse_stack:
        element, mode = collapse_stack.pop()
        for child in list(element.children):
            if isinstance(child, Comment):
                continue
            if isinstance(child, NavigableString):
                text = str(child)
                if mode == "pre":
                    collapsed = text
                elif mode == "pre-line":
                    collapsed = _collapse_pre_line(text)
                elif mode == "pre-spaces":
                    collapsed = (
                        text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
                    )
                else:
                    collapsed = _SOURCE_WHITESPACE.sub(" ", text)
                if collapsed != text:
                    child.replace_with(NavigableString(collapsed))
            elif isinstance(child, Tag):
                collapse_stack.append(
                    (child, white_space_modes.get(id(child), "normal"))
                )

    for element in list(parsed.find_all("br")):
        element.replace_with(NavigableString("\n"))

    for element in list(parsed.find_all("li")):
        element.insert_before(NavigableString("\n- "))
        element.insert_after(NavigableString("\n"))

    for element in list(parsed.find_all(_BLOCK_TAGS)):
        element.insert_before(NavigableString("\n"))
        element.insert_after(NavigableString("\n"))

    source_text = parsed.get_text("", strip=False)
    marker = _placeholder_marker(value, source_text)
    if marker is None:
        # Unreachable under the bounded input size; fail closed without scanning.
        return ""
    placeholders = {}
    for element in list(parsed.find_all(True)):
        mode = white_space_modes.get(id(element))
        if element.parent is None or mode not in {"pre", "pre-spaces"}:
            continue
        captured = element.get_text("", strip=False)
        if not captured:
            element.decompose()
            continue
        captured = captured.replace("\r\n", "\n").replace("\r", "\n")
        index = len(placeholders)
        token = f"{marker}{index}{marker}"
        placeholders[token] = captured
        for child in list(element.children):
            if isinstance(child, Tag):
                child.decompose()
            else:
                child.extract()
        element.append(NavigableString(token))

    lines = []
    for line in parsed.get_text("", strip=False).splitlines():
        normalized = " ".join(line.split())
        if normalized:
            lines.append(normalized)
    result = "\n".join(lines)
    for token, captured in placeholders.items():
        result = result.replace(token, captured)
    return result
