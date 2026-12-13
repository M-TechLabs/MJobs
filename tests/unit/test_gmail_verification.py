"""Bounded extraction of user-reviewed ATS verification material."""
import base64
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from services.mailbox.gmail_verification import (
    GMAIL_READONLY_SCOPE,
    GmailMailboxError,
    GmailReadonlyMailbox,
    extract_verification_candidate,
    plausible_verification_headers,
)


def _payload(content: str, mime_type: str = "text/plain") -> dict:
    data = base64.urlsafe_b64encode(content.encode("utf-8")).decode("ascii").rstrip("=")
    return {"mimeType": mime_type, "body": {"data": data}}


def test_extracts_explicit_code_and_same_ats_verification_link_without_opening_it():
    headers = {
        "from": "Hiring Team <no-reply@greenhouse.io>",
        "subject": "Your application verification code",
        "date": "Tue, 01 Dec 2026 12:30:00 +0000",
    }
    payload = _payload(
        "Use verification code 738214 to continue. "
        "https://boards.greenhouse.io/verify?token=opaque-token"
    )

    assert plausible_verification_headers(headers)
    result = extract_verification_candidate(headers, payload)

    assert result == {
        "sender": "Hiring Team <no-reply@greenhouse.io>",
        "subject": "Your application verification code",
        "received_at": "2026-12-01T12:30:00+00:00",
        "code": "738214",
        "link": "https://boards.greenhouse.io/verify?token=opaque-token",
    }


def test_rejects_unrelated_identifier_and_untrusted_verification_destination():
    headers = {
        "from": "Hiring Team <no-reply@greenhouse.io>",
        "subject": "Application verification details",
        "date": "Tue, 01 Dec 2026 12:30:00 +0000",
    }
    payload = _payload(
        "Your application number is 738214. "
        "Verify here: https://malicious.example/verify?token=opaque-token"
    )

    assert extract_verification_candidate(headers, payload) is None


def test_html_verification_link_is_extracted_only_from_safe_ats_host():
    headers = {
        "from": "notifications@myworkdayjobs.com",
        "subject": "Verify your email to continue your application",
        "date": "Tue, 01 Dec 2026 12:30:00 +0000",
    }
    payload = _payload(
        '<html><body><a href="https://acme.myworkdayjobs.com/verify?key=secret">'
        "Verify email</a></body></html>",
        "text/html",
    )

    result = extract_verification_candidate(headers, payload)

    assert result is not None
    assert result["link"] == "https://acme.myworkdayjobs.com/verify?key=secret"
    assert "secret" not in result["subject"]


def test_generic_verification_mail_is_not_plausible_without_known_company_or_ats_sender():
    headers = {
        "from": "security@example.net",
        "subject": "Your application verification code",
    }

    assert not plausible_verification_headers(headers)


def test_mailbox_reads_headers_before_only_fetching_plausible_bodies():
    events: list[str] = []

    def response(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            assert request.method == "POST"
            assert parse_qs(request.content.decode())["grant_type"] == ["refresh_token"]
            events.append("refresh")
            return httpx.Response(200, json={
                "access_token": "ACCESS_TOKEN_PRIVATE",
                "scope": GMAIL_READONLY_SCOPE,
                "token_type": "Bearer",
            })
        assert request.url.host == "gmail.googleapis.com"
        assert request.method == "GET"
        assert request.headers["authorization"] == "Bearer ACCESS_TOKEN_PRIVATE"
        if request.url.path.endswith("/messages"):
            assert request.url.params["maxResults"] == "10"
            assert request.url.params["q"] == "newer_than:1d"
            events.append("list")
            return httpx.Response(200, json={"messages": [{"id": "ats"}, {"id": "other"}]})
        message_id = request.url.path.rsplit("/", 1)[-1]
        if request.url.params.get("format") == "metadata":
            events.append(f"metadata:{message_id}")
            headers = ([{"name": "From", "value": "jobs@greenhouse.io"},
                        {"name": "Subject", "value": "Verification code for application"},
                        {"name": "Date", "value": "Tue, 01 Dec 2026 12:30:00 +0000"}]
                       if message_id == "ats" else
                       [{"name": "From", "value": "store@example.net"},
                        {"name": "Subject", "value": "Your receipt"}])
            return httpx.Response(200, json={"id": message_id, "internalDate": "1796128200000",
                                             "payload": {"headers": headers}})
        assert request.url.params.get("format") == "full"
        assert message_id == "ats"
        events.append(f"full:{message_id}")
        return httpx.Response(200, json={
            "id": "ats", "internalDate": "1796128200000",
            "payload": _payload("Your verification code is 738214."),
        })

    factory = lambda **kwargs: httpx.Client(transport=httpx.MockTransport(response), **kwargs)
    mailbox = GmailReadonlyMailbox(
        client_id="CLIENT_ID", client_secret="CLIENT_SECRET",
        refresh_token="REFRESH_TOKEN_PRIVATE", client_factory=factory,
    )

    result = mailbox.scan()

    assert events == ["refresh", "list", "metadata:ats", "full:ats", "metadata:other"]
    assert result["headers_scanned"] == 2
    assert len(result["candidates"]) == 1
    assert result["candidates"][0]["code"] == "738214"
    assert "ACCESS_TOKEN_PRIVATE" not in repr(result)
    assert "REFRESH_TOKEN_PRIVATE" not in repr(result)


def test_mailbox_refuses_broader_oauth_scope_before_gmail_access():
    requests: list[str] = []

    def response(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.host or "")
        return httpx.Response(200, json={
            "access_token": "ACCESS_TOKEN_PRIVATE",
            "scope": "https://www.googleapis.com/auth/gmail.modify",
            "token_type": "Bearer",
        })

    factory = lambda **kwargs: httpx.Client(transport=httpx.MockTransport(response), **kwargs)
    mailbox = GmailReadonlyMailbox(
        client_id="CLIENT_ID", client_secret="CLIENT_SECRET",
        refresh_token="REFRESH_TOKEN_PRIVATE", client_factory=factory,
    )

    with pytest.raises(GmailMailboxError, match="GMAIL_SCOPE_NOT_READ_ONLY"):
        mailbox.scan()

    assert requests == ["oauth2.googleapis.com"]


@pytest.mark.parametrize("text,expected_code", [
    ("Your verification code is below.", None),
    ("Your code is required for verification.", None),
    ("Your verification code is AB12CD.", "AB12CD"),
    ("Your verification code is aB12cD.", "aB12cD"),
])
def test_verification_prose_is_not_mistaken_for_a_code(text, expected_code):
    headers = {"from": "jobs@greenhouse.io", "subject": "Application verification",
               "date": "Tue, 01 Dec 2026 12:30:00 +0000"}
    result = extract_verification_candidate(headers, _payload(text))
    if expected_code is None:
        assert result is None
    else:
        assert result["code"] == expected_code


def test_gmail_receipt_timestamp_precedes_untrusted_date_header():
    headers = {"from": "jobs@greenhouse.io", "subject": "Application verification",
               "date": "Mon, 01 Jan 2001 12:30:00 +0000"}
    result = extract_verification_candidate(headers, _payload("Use verification code 738214."),
                                            internal_date="1796128200000")
    assert result["received_at"] == "2026-12-01T12:30:00+00:00"


def test_html_skips_preceding_same_ats_unrelated_anchors_for_verification_anchor():
    headers = {"from": "Hiring Team <no-reply@greenhouse.io>",
               "subject": "Your application verification",
               "date": "Tue, 01 Dec 2026 12:30:00 +0000"}
    payload = _payload(
        '<html><body>'
        '<a href="https://boards.greenhouse.io/help?next=verify">Help</a>'
        '<a href="https://boards.greenhouse.io/privacy">Privacy</a>'
        '<a href="https://boards.greenhouse.io/verify?token=opaque-token">Verify email</a>'
        '</body></html>',
        "text/html",
    )
    result = extract_verification_candidate(headers, payload)
    assert result is not None
    assert result["link"] == "https://boards.greenhouse.io/verify?token=opaque-token"


def test_footer_only_and_neighbor_url_context_do_not_publish_unrelated_same_host_links():
    headers = {"from": "Hiring Team <no-reply@greenhouse.io>",
               "subject": "Your application verification",
               "date": "Tue, 01 Dec 2026 12:30:00 +0000"}
    footer_only = _payload(
        '<html><body><p>Your application verification update.</p>'
        '<footer><a href="https://boards.greenhouse.io/help?next=verify">Help</a>'
        '<a href="https://boards.greenhouse.io/privacy">Privacy</a></footer></body></html>',
        "text/html",
    )
    assert extract_verification_candidate(headers, footer_only) is None

    neighbor = _payload(
        "Visit https://boards.greenhouse.io/about?next=verify before you verify at "
        "https://boards.greenhouse.io/verify?token=opaque-token"
    )
    result = extract_verification_candidate(headers, neighbor)
    assert result is not None
    assert result["link"] == "https://boards.greenhouse.io/verify?token=opaque-token"


def test_plain_text_requires_immediately_associated_link_cue_for_opaque_urls():
    headers = {"from": "Hiring Team <no-reply@greenhouse.io>",
               "subject": "Your application verification",
               "date": "Tue, 01 Dec 2026 12:30:00 +0000"}
    assert extract_verification_candidate(
        headers,
        _payload("Application verification received. Help: https://boards.greenhouse.io/help"),
    ) is None

    explicit = extract_verification_candidate(
        headers,
        _payload("Verify here: https://boards.greenhouse.io/t/opaque-token"),
    )
    assert explicit is not None
    assert explicit["link"] == "https://boards.greenhouse.io/t/opaque-token"


@pytest.mark.parametrize("scope_value", [
    f"{GMAIL_READONLY_SCOPE} https://www.googleapis.com/auth/gmail.send",
    "",
])
def test_mailbox_refuses_non_exact_oauth_scope_before_gmail_access(scope_value):
    requests: list[str] = []

    def response(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.host or "")
        return httpx.Response(200, json={
            "access_token": "ACCESS_TOKEN_PRIVATE", "scope": scope_value, "token_type": "Bearer",
        })

    factory = lambda **kwargs: httpx.Client(transport=httpx.MockTransport(response), **kwargs)
    mailbox = GmailReadonlyMailbox(
        client_id="CLIENT_ID", client_secret="CLIENT_SECRET",
        refresh_token="REFRESH_TOKEN_PRIVATE", client_factory=factory,
    )
    with pytest.raises(GmailMailboxError, match="GMAIL_SCOPE_NOT_READ_ONLY"):
        mailbox.scan()
    assert requests == ["oauth2.googleapis.com"]


def test_mailbox_enforces_ten_message_cap_and_minimal_metadata_headers():
    metadata_ids, full_ids = [], []

    def response(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={
                "access_token": "ACCESS_TOKEN_PRIVATE", "scope": GMAIL_READONLY_SCOPE, "token_type": "Bearer",
            })
        assert request.method == "GET"
        if request.url.path.endswith("/messages"):
            assert "pageToken" not in request.url.params
            assert request.url.params["maxResults"] == "10"
            return httpx.Response(200, json={
                "messages": [{"id": f"m-{i}"} for i in range(12)],
                "nextPageToken": "PAGE_2",
            })
        message_id = request.url.path.rsplit("/", 1)[-1]
        if request.url.params.get("format") == "metadata":
            assert request.url.params.get_list("metadataHeaders") == ["From", "Subject", "Date"]
            metadata_ids.append(message_id)
            hdrs = ([{"name": "From", "value": "jobs@greenhouse.io"}, {"name": "Subject", "value": "Verification"}]
                    if message_id in {"m-0", "m-10", "m-11"} else
                    [{"name": "From", "value": "other@example.net"}, {"name": "Subject", "value": "Receipt"}])
            return httpx.Response(200, json={"id": message_id, "internalDate": "1796128200000", "payload": {"headers": hdrs}})
        full_ids.append(message_id)
        return httpx.Response(200, json={"id": message_id, "payload": _payload("Use verification code 738214.")})

    factory = lambda **kwargs: httpx.Client(transport=httpx.MockTransport(response), **kwargs)
    result = GmailReadonlyMailbox(
        client_id="CLIENT_ID", client_secret="CLIENT_SECRET",
        refresh_token="REFRESH_TOKEN_PRIVATE", client_factory=factory,
    ).scan()
    assert metadata_ids == [f"m-{i}" for i in range(10)]
    assert full_ids == ["m-0"]
    assert result["headers_scanned"] == 10
    assert [item["code"] for item in result["candidates"]] == ["738214"]
