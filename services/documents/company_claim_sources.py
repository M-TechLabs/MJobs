"""Source sentences behind each company claim in a cover letter (MJ-REQ-100).

The 1.0 gate is a word-for-word quote check, not a meaning check: a quoted
fragment can drop a qualifier or a negation. The reviewer therefore sees every
whole sentence that quotes a claim, plus the text just before it. This module
errs towards showing more text, never less.
"""
from bisect import bisect_right
import html
import json
import unicodedata

from services.company_discovery.company_context_refresh import (
    _quotes_whole_words,
    _visible_excerpt_blocks,
)
from services.documents.cover_letter import _approved_company_context

_SENTENCE_PUNCTUATION = frozenset(".!?\u2026")
_CLOSING_PUNCTUATION = frozenset("\"'\u201d\u2019)]")
_OPENING_PUNCTUATION = frozenset("\"'\u201c\u2018([")
# A full stop after one of these does not end a sentence. Single letters and
# dotted tokens (U.K., e.g.) are handled separately.
_ABBREVIATIONS = frozenset((
    "approx", "apr", "aug", "ave", "bros", "cf", "co", "corp", "dec", "dept", "dr", "est",
    "etc", "feb", "fig", "gov", "inc", "intl", "jan", "jr", "jul", "jun", "ltd", "mar",
    "max", "mfg", "min", "mr", "mrs", "ms", "mt", "no", "nov", "oct", "plc", "prof",
    "sep", "sept", "sr", "st", "vs",
))
_LEAD_IN_REACH = 20


def _clean(value):
    return " ".join(unicodedata.normalize("NFKC", html.unescape(value)).split())


def _is_word_character(char):
    return char == "_" or char.isalnum()


def _sentence_boundaries(block):
    """Yield each sentence end as (start, end, dotted, next_letter).

    One linear scan replaces the ambiguous regular expression so repeated
    sentence punctuation does not make matching polynomial in input length.
    """
    position, length = 0, len(block)
    while position < length:
        if block[position] not in _SENTENCE_PUNCTUATION:
            position += 1
            continue
        start = position
        while position < length and block[position] in _SENTENCE_PUNCTUATION:
            position += 1
        while position < length and block[position] in _CLOSING_PUNCTUATION:
            position += 1
        end = position
        following = position
        if following < length and block[following] == " ":
            following += 1
            while following < length and block[following] in _OPENING_PUNCTUATION:
                following += 1
            if following < length and _is_word_character(block[following]):
                yield start, end, block[start] == ".", block[following]


def _sentences(block):
    """Split cleaned visible text, joining wherever the boundary is doubtful."""
    start = 0
    for match_start, match_end, dotted, next_letter in _sentence_boundaries(block):
        if not next_letter.isupper():
            continue
        if dotted:
            words = block[start:match_start].split()
            token = words[-1].lstrip("\"'([\u201c\u2018") if words else ""
            if len(token) <= 1 or "." in token or token.casefold() in _ABBREVIATIONS:
                continue
        yield block[start:match_end].strip()
        start = match_end
    tail = block[start:].strip()
    if tail:
        yield tail


def _quoting_spans(claim, block):
    """Offsets in ``block`` of each whole-word, case-insensitive quote of ``claim``."""
    folded, offsets = [], []
    for index, char in enumerate(block):
        for part in char.casefold():
            folded.append(part)
            offsets.append(index)
    folded = "".join(folded)
    start = folded.find(claim)
    while start >= 0:
        end = start + len(claim)
        # Judge word edges on this occurrence only.
        low = max(start - 2, 0)
        if _quotes_whole_words(claim, folded[low:end + 2]):
            yield offsets[start], offsets[end - 1] + 1
        start = folded.find(claim, start + 1)


def _segments(snapshot):
    """Visible source sentences in page order, grouped by where they came from."""
    excerpt = snapshot.get("text_excerpt")
    if isinstance(excerpt, str):
        length = snapshot.get("text_length")
        truncated = type(length) is int and length > len(excerpt)
        blocks = [text for text in map(_clean, _visible_excerpt_blocks(
            excerpt, truncated=truncated)) if text]
        yield "PAGE", blocks, truncated
    statement = snapshot.get("employer_statement")
    if isinstance(statement, dict) and isinstance(statement.get("statement"), str):
        blocks = [text for text in map(_clean, statement["statement"].split("\n")) if text]
        yield "EMPLOYER_STATEMENT", blocks, False


def _spans(block):
    """The sentences of a block and where each one sits in it."""
    sentences = list(_sentences(block))
    spans, position = [], 0
    for sentence in sentences:
        position = block.index(sentence, position)
        spans.append((position, position + len(sentence)))
        position += len(sentence)
    return sentences, spans


def _touched(spans, start, end):
    """First and last sentence a quote touches, or None."""
    found = [i for i, (a, b) in enumerate(spans) if a < end and b > start]
    return (found[0], found[-1]) if found else None


def _crossing_sources(needle, lines):
    """Sources for quotes that run across the lines of an employer statement.

    The support check reads the statement as one piece of text, so a quote it
    accepts can start on one line and end on another.
    """
    joined = " ".join(lines)
    starts, position = [], 0
    for line in lines:
        starts.append(position)
        position += len(line) + 1
    sentences, spans = _spans(joined)
    for start, end in _quoting_spans(needle, joined):
        line = bisect_right(starts, start) - 1
        touched = _touched(spans, start, end)
        if line == bisect_right(starts, end - 1) - 1 or not touched:
            continue
        first, last = touched
        sentence = joined[spans[first][0]:spans[last][1]]
        preceding = [sentences[first - 1]] if first else []
        lead_in = next((text for text in reversed(lines[max(line - _LEAD_IN_REACH, 0):line])
                        if text.endswith(":")), "")
        if lead_in and lead_in not in sentence and lead_in not in preceding:
            preceding.insert(0, lead_in)
        yield {"origin": "EMPLOYER_STATEMENT", "sentence": sentence,
               "preceding": preceding, "cut_off": False}


def _claim_sources(claim, groups):
    needle = _clean(claim).casefold()
    found = []
    for origin, blocks, truncated in groups:
        previous, lead_in, lead_at = "", "", 0
        for number, block in enumerate(blocks):
            sentences, spans = _spans(block)
            for start, end in _quoting_spans(needle, block):
                # A quote can run across sentences: show all that it touches.
                touched = _touched(spans, start, end)
                if not touched:
                    continue
                first, last = touched
                before = sentences[first - 1] if first else previous
                preceding = [before] if before else []
                if lead_in and number - lead_at <= _LEAD_IN_REACH and lead_in != before:
                    preceding.insert(0, lead_in)
                source = {
                    "origin": origin,
                    "sentence": block[spans[first][0]:spans[last][1]],
                    "preceding": preceding,
                    "cut_off": bool(truncated and number == len(blocks) - 1
                                    and last == len(sentences) - 1),
                }
                if source not in found:
                    found.append(source)
            if sentences:
                previous = sentences[-1]
                if previous.endswith(":"):
                    lead_in, lead_at = previous, number
        if origin == "EMPLOYER_STATEMENT":
            for source in _crossing_sources(needle, blocks):
                if source not in found:
                    found.append(source)
    return found


def company_claim_sources(context):
    """List each company claim in an approved context with its source sentences.

    Typed text has no captured source sentence, so it is listed with none.
    """
    if context.get("content_origin") == "USER_PROVIDED":
        return [{"field": "user_provided", "text": context["content"].strip(), "sources": []}]
    generated = json.loads(context["content"])
    claims = [("summary", generated.get("summary")), ("industry", generated.get("industry"))]
    signals = generated.get("key_signals")
    if isinstance(signals, list):
        claims += [("key_signal", value) for value in signals]
    snapshot = context.get("source_snapshot")
    groups = list(_segments(snapshot if isinstance(snapshot, dict) else {}))
    return [{"field": field, "text": value.strip(), "sources": _claim_sources(value, groups)}
            for field, value in claims if isinstance(value, str) and value.strip()]


def saved_letter_claim_sources(document):
    """Claims of a saved letter, from the context snapshot saved with it.

    Returns None when the letter used company context whose source sentences
    cannot all be shown, so a reviewer is never told there are no claims.
    """
    saved = document.get("generation_context")
    if not isinstance(saved, dict):
        return None
    snapshot = saved.get("job_snapshot")
    if snapshot is None:
        snapshot = {}
    elif not isinstance(snapshot, dict):
        return None
    try:
        context = _approved_company_context(snapshot, document.get("profile_id"))
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if context is None:
        raw_attributes = snapshot.get("attributes")
        attributes = raw_attributes if isinstance(raw_attributes, dict) else {}
        used = saved.get("company_context") or attributes.get("approved_company_context")
        return None if used else []
    try:
        claims = company_claim_sources(context)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if context["content_origin"] == "GENERATED" and not all(c["sources"] for c in claims):
        return None
    return claims
