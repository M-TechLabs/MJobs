"""One acceptance/identity rule shared by feed import and link sampling."""
from dataclasses import dataclass
import hashlib
import json
import re
from urllib.parse import urljoin, urlsplit

from services.discovery.sources.greenhouse import plain_text


_PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")


def _has_invalid_percent_escape(value):
    index = 0
    while index < len(value):
        if value[index] == "%":
            if _PERCENT_ESCAPE.match(value, index) is None:
                return True
            index += 3
            continue
        index += 1
    return False


def _valid_destination_text(value):
    return not any(
        char.isspace() or ord(char) < 32 or ord(char) == 127
        or 0xD800 <= ord(char) <= 0xDFFF
        for char in value
    ) and not _has_invalid_percent_escape(value)


def _resolve_application_url(item, strategy, endpoint):
    destinations = (
        (item.get('url'), item.get('external_url'))
        if strategy == 'PUBLIC_JSON' else (item.get('link'),)
    )
    for index, destination in enumerate(destinations):
        value = str(destination or '').strip()
        if not value or not _valid_destination_text(value):
            continue
        try:
            target = urljoin(endpoint, value)
        except (TypeError, ValueError):
            continue
        if not _valid_destination_text(target):
            continue
        try:
            parsed = urlsplit(target)
            if (parsed.scheme.casefold() not in {'http', 'https'} or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or '\\' in parsed.netloc):
                continue
            parsed.port
        except (TypeError, ValueError):
            continue
        if len(target) <= 2000:
            return target, index > 0
    return None, False


def _application_url(item, strategy, endpoint):
    return _resolve_application_url(item, strategy, endpoint)[0]


def _external_key(item, url, *, fallback_resolved=False):
    """Use a stable identifier, or the destination URL when resolution fell back."""
    if fallback_resolved:
        return url
    for key in ('id', 'guid'):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return url


@dataclass(frozen=True)
class FeedItem:
    title: str
    application_url: str
    external_key: str
    raw_sha256: str


def describe_feed_item(item, strategy, endpoint):
    if not isinstance(item, dict):
        return None
    title = plain_text(item.get('title'))[:500]
    url, fallback_resolved = _resolve_application_url(item, strategy, endpoint)
    if not title or url is None:
        return None
    key = _external_key(item, url, fallback_resolved=fallback_resolved)
    raw = json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return FeedItem(title, url, key, hashlib.sha256(raw.encode()).hexdigest())
