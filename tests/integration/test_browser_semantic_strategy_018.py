"""Real Chromium, synthetic documents, no provider network or application actions."""
import json

import pytest

from services.discovery.sources.browser import BrowserCollection
from services.discovery.sources.errors import SourceError
from tests.unit.test_browser_semantic_fallback import ORIGIN, _card, _Check


@pytest.mark.parametrize("structured", [False, True])
def test_real_browser_keeps_structured_precedence_and_scoped_dom(monkeypatch, structured):
    html = _card().replace(
        '<span itemprop="name">Example Co</span>',
        '<span itemprop="name">Example Co</span>'
        '<a itemprop="url" href="https://company.example">Company</a>'
        '<span itemprop="identifier">company-1</span>',
    )
    if structured:
        html += '<script type="application/ld+json">' + json.dumps({
            "@type": "JobPosting", "identifier": "json-2",
            "title": "Structured Engineer", "description": "Structured description",
            "hiringOrganization": {"name": "Example Co"},
            "url": ORIGIN + "/jobs/json-2",
        }) + '</script>'
    calls = []

    def document(self, url):
        assert url == ORIGIN + "/"
        calls.append(url)
        return html.encode(), "text/html"

    monkeypatch.setattr(BrowserCollection, "_fetch_document", document)
    check = _Check()
    source = BrowserCollection("fixture", trusted_origin=ORIGIN, check=check)
    batch = source.search()
    assert calls == [ORIGIN + "/"]
    assert check.pages == 1
    assert len(batch.items) == 1
    expected = "json-2" if structured else "data-17"
    assert batch.items[0].raw["id"] == expected
    assert source.normalize(batch.items[0].raw)["application_url"] == ORIGIN + "/jobs/" + expected


def test_real_browser_dynamic_shell_cannot_claim_complete_inventory(monkeypatch):
    def document(self, url):
        assert url == ORIGIN + "/"
        return (b'<main id="jobs"></main><script>document.body.textContent="dynamic"</script>',
                "text/html")

    monkeypatch.setattr(BrowserCollection, "_fetch_document", document)
    source = BrowserCollection("fixture", trusted_origin=ORIGIN, check=_Check())
    with pytest.raises(SourceError, match="^SOURCE_PAYLOAD_INVALID$"):
        source.search()
    assert source.health() == "SOURCE_PAYLOAD_INVALID"
