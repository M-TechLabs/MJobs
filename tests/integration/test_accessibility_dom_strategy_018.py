"""MJ-REQ-018 rung 7: guarded headless fixture proof for accessibility/DOM collection."""
from __future__ import annotations

import json

from services.agents.acceptance import CollectionContract
from services.agents.registry import AgentToolContext, PageBudget
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.accessibility_dom import AccessibilityDomCollection
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.contract import (
    CollectionStrategy, collection_precedence_order, collection_precedence_tier,
)
from services.discovery.sources.registry import source_adapter
from sqlalchemy import select


ORIGIN = "https://employer.example"
TENANT = "fixture"


def _page_budget_check():
    context = AgentToolContext("run", "profile", "collect", page_budget=PageBudget(1))

    def check():
        context.check_budget()

    check.consume_page = context.consume_page
    check.remaining_seconds = lambda: 30
    return check


def _rendered_fixture_html():
    # The page has no static job markup. Inline JavaScript creates an explicit
    # accessible article/description-list card after the headless browser
    # renders the document, so the stage is exercised only through the
    # rendered DOM/accessibility semantics.
    return (
        "<html><body><main id='roles'></main><script>"
        "document.getElementById('roles').innerHTML = "
        "'<article><h2>Rendered Data Engineer</h2><dl>"
        "<dt>Employer</dt><dd>Example Co</dd>"
        "<dt>Description</dt><dd>Build reliable rendered systems.</dd>"
        "<dt>Location</dt><dd>Remote</dd>"
        "<dt>Identifier</dt><dd>dom-rendered-17</dd>"
        "</dl><a href=\"/jobs/dom-rendered-17\">View role</a></article>';"
        "</script></body></html>"
    )


def test_real_headless_chromium_fixture_collects_rendered_accessibility_dom(
        tmp_path, monkeypatch):
    assert collection_precedence_tier(CollectionStrategy.ACCESSIBILITY) == "ACCESSIBILITY_DOM"
    assert collection_precedence_order("ACCESSIBILITY_DOM") == 7
    monkeypatch.setenv(
        "MJOBS_BROWSER_COLLECTION_ORIGINS",
        json.dumps({TENANT: ORIGIN}),
    )
    html = _rendered_fixture_html()
    fetched = []

    def document(self, url):
        assert url == ORIGIN + "/"
        fetched.append(url)
        return html.encode("utf-8"), "text/html"

    monkeypatch.setattr(AccessibilityDomCollection, "_fetch_document", document)
    store = Store(f"sqlite:///{(tmp_path / 'accessibility-dom-018.db').as_posix()}")
    store.migrate()
    try:
        source_id = configure_source(store, TENANT, provider="accessibility")
        with store.engine.connect() as connection:
            configured = connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == source_id,
            )).mappings().one()
        assert configured["strategy"] == "ACCESSIBILITY"
        assert configured["capabilities"]["strategy"] == "ACCESSIBILITY"
        adapter = source_adapter({"provider": "accessibility", "tenant": TENANT})
        assert isinstance(adapter, AccessibilityDomCollection)

        result = collect_source(
            store, source_id, None,
            check=_page_budget_check(),
            collection_contract=CollectionContract(
                items_key="items", count_key="count", expected_count=1,
                tail_key="id", expected_tail="dom-rendered-17",
                required_item_fields=("id", "position", "company"),
            ),
        )
        assert result["strategy"] == "ACCESSIBILITY"
        assert (result["jobs_seen"], result["rejected"]) == (1, 0)
        assert result["collection_result"]["code"] == "OUTPUT_VALID"
        assert fetched == [ORIGIN + "/"]
        assert store.count("canonical_jobs") == 1
        assert store.count("job_postings") == 1
        with store.engine.connect() as connection:
            source = connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == source_id,
            )).mappings().one()
            posting = connection.execute(select(m.postings)).mappings().one()
            company_source = connection.execute(select(m.company_sources)).mappings().one()
        assert source["health_status"] == "HEALTHY"
        assert source["strategy"] == "ACCESSIBILITY"
        assert posting["source_url"] == ORIGIN + "/"
        assert posting["application_url"] == ORIGIN + "/jobs/dom-rendered-17"
        assert posting["raw"]["position"] == "Rendered Data Engineer"
        assert posting["raw"]["company"] == "Example Co"
        assert company_source["collection_strategy"] == "ACCESSIBILITY"
        assert company_source["provider"] == "accessibility"
    finally:
        store.engine.dispose()
