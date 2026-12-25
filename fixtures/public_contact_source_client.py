"""Offline fixture transport for the bounded public contact-source path.

This client implements the same `allowed` / `bounded_redirects` contract that
`bounded_get` requires, serves only local fixture files, and never opens a
socket or resolves DNS.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from services.company_discovery.public_client import PublicFetchError


FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "contact_proposals_457"


def _origin(url):
    parsed = urlsplit(url)
    return (parsed.scheme.casefold(), (parsed.hostname or "").casefold(),
            parsed.port or (443 if parsed.scheme.casefold() == "https" else 80))


class FixturePublicSourceClient:
    fixture_only = True
    bounded_redirects = True

    def __init__(self, base_url, factory):
        self.base_url = base_url
        self._origin = _origin(base_url)
        self._factory = factory

    def allowed(self, url):
        try:
            return _origin(url) == self._origin
        except (TypeError, ValueError):
            return False

    def get(self, url):
        self._factory.get_calls.append(url)
        if url in self._factory.errors:
            raise PublicFetchError(self._factory.errors[url])
        if url not in self._factory.pages and url not in self._factory.statuses:
            raise PublicFetchError("HTTP_STATUS_ERROR")
        page = self._factory.pages.get(url, b"")
        if isinstance(page, str):
            content = (FIXTURE_ROOT / page).read_bytes()
        else:
            content = bytes(page)
        return SimpleNamespace(
            url=self._factory.final_urls.get(url, url),
            status_code=self._factory.statuses.get(url, 200),
            content=content,
            text=content.decode("utf-8", errors="replace"),
        )

    def close(self):
        self._factory.closed.append(self.base_url)


class FixturePublicSourceFactory:
    """Serve mapped fixture pages keyed by exact URL; record every transport call."""

    def __init__(self, pages=None, *, errors=None, statuses=None, final_urls=None):
        self.pages = dict(pages or {})
        self.errors = dict(errors or {})
        self.statuses = dict(statuses or {})
        self.final_urls = dict(final_urls or {})
        self.client_creations = []
        self.get_calls = []
        self.closed = []

    def __call__(self, url):
        self.client_creations.append(url)
        return FixturePublicSourceClient(url, self)
