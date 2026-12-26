"""Read-only extraction of short-lived ATS verification material from Gmail API data."""
from __future__ import annotations

import base64
import binascii
from datetime import datetime, timezone
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
import json
import logging
import re
import time
from typing import Any, Mapping, Sequence
from urllib.parse import quote, urlsplit

import httpx

from services.credentials.private_http import private_credential_http

MAX_PARTS = 40
MAX_DEPTH = 8
MAX_TEXT_BYTES = 64 * 1024
MAX_MESSAGES_PER_SCAN = 10
MAX_RESPONSE_BYTES = 512 * 1024
MAX_SCAN_SECONDS = 20.0
MAX_REQUEST_SECONDS = 8.0
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
_REVOKE_ENDPOINT = "https://oauth2.googleapis.com/revoke"
_MESSAGES_ENDPOINT = "https://gmail.googleapis.com/gmail/v1/users/me/messages"

_ATS_DOMAINS = frozenset({
    "ashbyhq.com", "bamboohr.com", "breezy.hr", "greenhouse.io",
    "greenhouse-mail.io", "icims.com", "jobvite.com", "lever.co",
    "myworkday.com", "myworkdayjobs.com", "recruitee.com",
    "smartrecruiters.com", "successfactors.com", "taleo.net",
    "teamtailor.com", "workable.com",
})
_VERIFICATION_SUBJECT = re.compile(
    r"\b(?:verify|verification|confirm|confirmation|security|one[- ]time|"
    r"sign[- ]in|login|passcode|verification code)\b", re.I,
)
_VERIFICATION_CONTEXT = re.compile(
    r"\b(?:verify|verification|confirm|confirmation|security|one[- ]time|"
    r"sign[- ]in|login|passcode|authentication)\b", re.I,
)
_PLAIN_LINK_CUE = re.compile(
    r"(?:"
    r"\b(?:verify|confirm|authenticate|sign[- ]in|log[- ]in)\b[^.!?;,\n:]{0,40}"
    r"|\b(?:verification|confirmation|security|one[- ]time|sign[- ]in|login|authentication)"
    r"\s+(?:link|url)\b[^.!?;,\n:]{0,20}"
    r")(?::\s*|-\s*|\s+)$",
    re.I,
)
_CODE_PATTERNS = (
    re.compile(
        r"\b(?:verification|security|one[- ]time|sign[- ]in|login|authentication)"
        r"\s+(?:code|passcode|pin|otp)\b[^\r\n\w]{0,24}([A-Z0-9]{4,10})\b", re.I,
    ),
    re.compile(
        r"\b(?:your|the)\s+(?:(?:verification|security|one[- ]time|sign[- ]in|login)"
        r"\s+)?(?:code|passcode|pin|otp)\s*(?:is|:|-)\s*([A-Z0-9]{4,10})\b", re.I,
    ),
    re.compile(
        r"\b([A-Z0-9]{4,10})\s+is\s+your\s+(?:verification|security|one[- ]time)"
        r"\s+(?:code|passcode|pin|otp)\b", re.I,
    ),
)
_URL = re.compile(r"https://[^\s<>\"'`()\[\]{}]+", re.I)
_URL_TRAILING = ".,;:!?"


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._anchor: str | None = None
        self._anchor_text: list[str] = []
        self._ignored = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "template"}:
            self._ignored += 1
        if tag == "a":
            href = next((value for key, value in attrs if key.lower() == "href"), None)
            self._anchor = href
            self._anchor_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "template"} and self._ignored:
            self._ignored -= 1
        if tag == "a" and self._anchor is not None:
            self.links.append((self._anchor, " ".join(self._anchor_text)))
            self._anchor = None
            self._anchor_text = []

    def handle_data(self, data: str) -> None:
        if self._ignored:
            return
        self.text.append(data)
        if self._anchor is not None:
            self._anchor_text.append(data)


class GmailMailboxError(ValueError):
    """Stable, value-free mailbox error suitable for API responses."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class GmailReadonlyMailbox:
    """Read only a bounded recent Gmail window after verifying the exact grant."""

    def __init__(self, *, client_id: str, client_secret: str, refresh_token: str,
                 company_domains: Sequence[str] = (), client_factory=httpx.Client) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        self._company_domains = tuple(company_domains)
        self._client_factory = client_factory

    @staticmethod
    def _json(response: httpx.Response, deadline: float) -> Mapping[str, Any]:
        if response.status_code in (401, 403):
            raise GmailMailboxError("GMAIL_CREDENTIAL_REJECTED")
        if not 200 <= response.status_code < 300:
            raise GmailMailboxError("GMAIL_PROVIDER_UNAVAILABLE")
        try:
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise GmailMailboxError("GMAIL_RESPONSE_TOO_LARGE")
                if time.monotonic() >= deadline:
                    raise GmailMailboxError("GMAIL_REQUEST_TIMEOUT")
            value = json.loads(body)
        except GmailMailboxError:
            raise
        except (ValueError, UnicodeError):
            raise GmailMailboxError("GMAIL_PROVIDER_UNAVAILABLE") from None
        if not isinstance(value, Mapping):
            raise GmailMailboxError("GMAIL_PROVIDER_UNAVAILABLE")
        return value


    def _request_json(self, client: httpx.Client, method: str, url: str,
                      deadline: float, *, params=None, data=None, headers=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GmailMailboxError("GMAIL_REQUEST_TIMEOUT")
        try:
            with client.stream(
                method, url, params=params, data=data, headers=headers,
                timeout=httpx.Timeout(min(MAX_REQUEST_SECONDS, remaining)),
            ) as response:
                # Only the fixed listing route identifies Gmail. Never log the
                # request URL, message IDs, query parameters or response text.
                if (method == "GET" and url == _MESSAGES_ENDPOINT
                        and response.request.method == "GET"
                        and response.request.url == httpx.URL(_MESSAGES_ENDPOINT, params=params)):
                    logging.getLogger(__name__).info("Gmail message listing provider=gmail.googleapis.com")
                return self._json(response, deadline)
        except GmailMailboxError:
            raise
        except httpx.TimeoutException:
            raise GmailMailboxError("GMAIL_REQUEST_TIMEOUT") from None
        except Exception:
            raise GmailMailboxError("GMAIL_PROVIDER_UNAVAILABLE") from None

    def _access_token(self, client: httpx.Client, deadline: float) -> str:
        try:
            data = self._request_json(client, "POST", _TOKEN_ENDPOINT, deadline, data={
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "refresh_token": self._refresh_token,
                "grant_type": "refresh_token",
            })
        except GmailMailboxError:
            raise
        except Exception:
            raise GmailMailboxError("GMAIL_PROVIDER_UNAVAILABLE") from None
        scopes = data.get("scope")
        access_token = data.get("access_token")
        token_type = data.get("token_type")
        if (not isinstance(scopes, str)
                or set(scopes.split()) != {GMAIL_READONLY_SCOPE}
                or not isinstance(access_token, str) or not 1 <= len(access_token) <= 4096
                or token_type != "Bearer"):
            raise GmailMailboxError("GMAIL_SCOPE_NOT_READ_ONLY")
        return access_token

    def _get(self, client: httpx.Client, url: str, access_token: str,
             params: Mapping[str, Any], deadline: float) -> Mapping[str, Any]:
        return self._request_json(
            client, "GET", url, deadline, params=params,
            headers={"Authorization": f"Bearer {access_token}"},
        )

    @staticmethod
    def _headers(value: Any) -> dict[str, str]:
        if not isinstance(value, list):
            return {}
        headers: dict[str, str] = {}
        for row in value[:32]:
            if not isinstance(row, Mapping):
                continue
            name, content = row.get("name"), row.get("value")
            if (isinstance(name, str) and name.casefold() in {"from", "subject", "date"}
                    and isinstance(content, str) and len(content) <= 1024):
                headers[name.casefold()] = content
        return headers

    def scan(self) -> dict[str, Any]:
        """Fetch recent IDs, then headers, then only plausible candidate bodies."""
        deadline = time.monotonic() + MAX_SCAN_SECONDS
        try:
            with private_credential_http(), self._client_factory(
                trust_env=False, follow_redirects=False,
                timeout=httpx.Timeout(MAX_REQUEST_SECONDS),
            ) as client:
                access_token = self._access_token(client, deadline)
                listing = self._get(
                    client, _MESSAGES_ENDPOINT, access_token,
                    {"q": "newer_than:1d", "maxResults": MAX_MESSAGES_PER_SCAN}, deadline,
                )
                raw_messages = listing.get("messages", [])
                if not isinstance(raw_messages, list):
                    raise GmailMailboxError("GMAIL_PROVIDER_UNAVAILABLE")
                message_ids = [item.get("id") for item in raw_messages[:MAX_MESSAGES_PER_SCAN]
                               if isinstance(item, Mapping)
                               and isinstance(item.get("id"), str)
                               and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", item["id"])]
                candidates: list[dict[str, str]] = []
                for message_id in message_ids:
                    message_url = f"{_MESSAGES_ENDPOINT}/{quote(message_id, safe='')}"
                    metadata = self._get(client, message_url, access_token, {
                        "format": "metadata",
                        "metadataHeaders": ["From", "Subject", "Date"],
                    }, deadline)
                    payload = metadata.get("payload")
                    metadata_headers = self._headers(
                        payload.get("headers") if isinstance(payload, Mapping) else None)
                    if not plausible_verification_headers(metadata_headers, self._company_domains):
                        continue
                    full = self._get(client, message_url, access_token,
                                     {"format": "full"}, deadline)
                    full_payload = full.get("payload")
                    if not isinstance(full_payload, Mapping):
                        continue
                    full_headers = self._headers(full_payload.get("headers")) or metadata_headers
                    candidate = extract_verification_candidate(
                        full_headers, full_payload, self._company_domains,
                        internal_date=metadata.get("internalDate"),
                    )
                    if candidate:
                        candidates.append(candidate)
                return {"headers_scanned": len(message_ids), "candidates": candidates}
        except GmailMailboxError:
            raise
        except Exception:
            # Never forward provider exception text, which can contain credentials or mail data.
            raise GmailMailboxError("GMAIL_PROVIDER_UNAVAILABLE") from None


def revoke_gmail_refresh_token(refresh_token: str, client_factory=httpx.Client) -> bool:
    """Best-effort Google grant revocation; callers always remove local ciphertext."""
    try:
        with private_credential_http(), client_factory(
            trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(MAX_REQUEST_SECONDS),
        ) as client:
            with client.stream("POST", _REVOKE_ENDPOINT,
                               data={"token": refresh_token},
                               timeout=httpx.Timeout(MAX_REQUEST_SECONDS)) as response:
                return response.status_code == 200
    except Exception:
        return False


def _header(headers: Mapping[str, Any], name: str) -> str:
    value = next((value for key, value in headers.items()
                  if isinstance(key, str) and key.casefold() == name.casefold()), "")
    return value[:1024] if isinstance(value, str) else ""


def _address_domain(value: str) -> str | None:
    for _, address in getaddresses([value[:1024]]):
        if "@" in address:
            domain = address.rsplit("@", 1)[1].strip().rstrip(".").casefold()
            if domain and not any(char.isspace() for char in domain):
                return domain
    return None


def _domain_matches(host: str, allowed: Sequence[str]) -> bool:
    normalized = host.casefold().rstrip(".")
    return any(normalized == domain.casefold().rstrip(".")
               or normalized.endswith("." + domain.casefold().rstrip("."))
               for domain in allowed if isinstance(domain, str) and domain)


def plausible_verification_headers(
    headers: Mapping[str, Any], company_domains: Sequence[str] = (),
) -> bool:
    """Return whether headers justify a bounded body fetch for this application."""
    subject = _header(headers, "subject")
    sender_domain = _address_domain(_header(headers, "from"))
    if not sender_domain:
        return False
    if _domain_matches(sender_domain, tuple(_ATS_DOMAINS)):
        return True
    return bool(_VERIFICATION_SUBJECT.search(subject)
                and _domain_matches(sender_domain, company_domains))


def _walk_text(payload: Mapping[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    parts_seen = 0
    text_parts: list[str] = []
    html_links: list[tuple[str, str]] = []

    def visit(part: Mapping[str, Any], depth: int) -> None:
        nonlocal parts_seen
        parts_seen += 1
        if parts_seen > MAX_PARTS or depth > MAX_DEPTH:
            return
        if part.get("filename"):
            return
        mime = part.get("mimeType")
        if not isinstance(mime, str):
            return
        mime = mime.casefold()
        if mime in {"text/plain", "text/html"}:
            body = part.get("body")
            data = body.get("data") if isinstance(body, Mapping) else None
            if isinstance(data, str) and len(data) <= MAX_TEXT_BYTES * 2:
                try:
                    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
                    if len(raw) <= MAX_TEXT_BYTES:
                        content = raw.decode("utf-8", errors="replace")
                        if mime == "text/plain":
                            text_parts.append(content)
                        else:
                            parser = _HTMLText()
                            parser.feed(content)
                            text_parts.append(" ".join(parser.text))
                            html_links.extend(parser.links[:MAX_PARTS])
                except (binascii.Error, ValueError):
                    pass
        children = part.get("parts")
        if isinstance(children, list):
            for child in children[:MAX_PARTS]:
                if isinstance(child, Mapping):
                    visit(child, depth + 1)

    visit(payload, 0)
    content = "\n".join(text_parts)
    if len(content.encode("utf-8", errors="replace")) > MAX_TEXT_BYTES:
        content = content[:MAX_TEXT_BYTES]
    return content, html_links


def _received_at(headers: Mapping[str, Any], internal_date: Any = None) -> str | None:
    value = _header(headers, "date")
    try:
        # Gmail receipt time is more reliable than the sender-controlled Date header.
        moment = (datetime.fromtimestamp(int(internal_date) / 1000, tz=timezone.utc)
                  if isinstance(internal_date, str) and internal_date.isdigit() else None)
        if moment is None and value:
            moment = parsedate_to_datetime(value)
        if moment is None:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (OverflowError, OSError, TypeError, ValueError):
        return None


def _safe_verification_url(value: str, allowed_domains: Sequence[str]) -> str | None:
    value = value.rstrip(_URL_TRAILING)
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if (parsed.scheme.casefold() != "https" or not host or parsed.username is not None
                or parsed.password is not None or parsed.port not in (None, 443)
                or parsed.fragment or not _domain_matches(host, allowed_domains)):
            return None
        return value if len(value) <= 4096 else None
    except ValueError:
        return None


def _is_verification_link(
    safe_url: str,
    label: str,
    preceding_text: str,
    *,
    from_html: bool,
) -> bool:
    """Require local path, anchor-label, or immediate link-cue verification evidence."""
    if _VERIFICATION_CONTEXT.search(urlsplit(safe_url).path):
        return True
    if from_html:
        return bool(label and _VERIFICATION_CONTEXT.search(label))
    return bool(_PLAIN_LINK_CUE.search(preceding_text))


def extract_verification_candidate(
    headers: Mapping[str, Any],
    payload: Mapping[str, Any],
    company_domains: Sequence[str] = (),
    internal_date: Any = None,
) -> dict[str, str] | None:
    """Extract one copy-only code/link candidate; never return or persist message text."""
    if not plausible_verification_headers(headers, company_domains):
        return None
    received_at = _received_at(headers, internal_date)
    if received_at is None:
        return None
    content, html_links = _walk_text(payload)
    if not content:
        return None
    subject = _header(headers, "subject")
    if not _VERIFICATION_CONTEXT.search(subject + " " + content):
        return None

    code = None
    text_without_urls = _URL.sub(" ", content)
    for pattern in _CODE_PATTERNS:
        # A token made only of letters can be ordinary prose ("below",
        # "required"). Infer only bounded codes containing at least one digit.
        match = next((match for match in pattern.finditer(text_without_urls)
                      if any(character.isdigit() for character in match.group(1))), None)
        if match:
            # Copy-only candidates must preserve the received token exactly.
            code = match.group(1)
            break

    allowed_domains = (*_ATS_DOMAINS, *company_domains)
    urls = [(href, label, "", True) for href, label in html_links]
    previous_end = 0
    for match in _URL.finditer(content):
        segment_start = max(
            previous_end,
            match.start() - 96,
            content.rfind("\n", previous_end, match.start()) + 1,
        )
        urls.append((
            match.group(0).rstrip(_URL_TRAILING),
            "",
            content[segment_start:match.start()],
            False,
        ))
        previous_end = match.end()
    link = None
    for candidate, label, preceding_text, from_html in urls:
        safe = _safe_verification_url(candidate, allowed_domains)
        if not safe:
            continue
        if _is_verification_link(safe, label, preceding_text, from_html=from_html):
            link = safe
            break

    if not code and not link:
        return None
    return {
        "sender": _header(headers, "from"),
        "subject": subject,
        "received_at": received_at,
        "code": code or "",
        "link": link or "",
    }


__all__ = [
    "GMAIL_READONLY_SCOPE", "GmailMailboxError", "GmailReadonlyMailbox",
    "extract_verification_candidate", "plausible_verification_headers",
    "revoke_gmail_refresh_token",
]
