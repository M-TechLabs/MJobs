"""Browser document reads preserve their policy through the shared HTTP client."""
from __future__ import annotations

import httpx
import pytest

from services.discovery.sources import http_client
from services.discovery.sources.browser import BrowserCollection, MAX_DOCUMENT_BYTES
from services.discovery.sources.errors import SourceError


class _Check:
    def __call__(self):
        pass

    def remaining_seconds(self):
        return 10


def _source(monkeypatch, handler, **kwargs):
    requests = []

    def record(request):
        requests.append(request)
        return handler(request)

    monkeypatch.setattr(
        http_client, "SourceTransport",
        lambda _check: httpx.MockTransport(record),
    )
    source = BrowserCollection(
        "tenant", check=_Check(), trusted_origin="https://employer.example",
        **kwargs,
    )
    return source, requests


def test_fetch_document_uses_shared_client_and_preserves_html_response_metadata(monkeypatch):
    source, requests = _source(
        monkeypatch,
        lambda _request: httpx.Response(
            200, content=b"<html>roles</html>",
            headers={"content-type": "application/xhtml+xml; charset=utf-8"},
        ),
    )

    body, media_type = source._fetch_document("https://employer.example/careers")

    assert body == b"<html>roles</html>"
    assert media_type == "application/xhtml+xml"
    assert len(requests) == 1
    assert requests[0].headers["user-agent"] == "MJobs-Discovery/1.0 read-only"
    assert requests[0].headers["accept"] == "text/html,application/xhtml+xml"
    assert requests[0].headers["accept-encoding"] == "identity"


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (httpx.Response(302, headers={"location": "https://other.example/"}),
         "SOURCE_REDIRECT_BLOCKED"),
        (httpx.Response(404), "SOURCE_UNAVAILABLE"),
        (httpx.Response(503), "SOURCE_SERVER_ERROR"),
        (httpx.Response(200, content=b"{}", headers={"content-type": "application/json"}),
         "SOURCE_PAYLOAD_INVALID"),
        (httpx.Response(200, content=b"x", headers={
            "content-type": "text/html", "content-length": str(MAX_DOCUMENT_BYTES + 1),
        }), "SOURCE_PAYLOAD_LIMIT"),
    ],
)
def test_fetch_document_retains_status_redirect_type_and_size_errors(monkeypatch, response, code):
    source, requests = _source(monkeypatch, lambda _request: response)

    with pytest.raises(SourceError) as failure:
        source._fetch_document("https://employer.example/careers")

    assert failure.value.code == code
    assert len(requests) == 1
