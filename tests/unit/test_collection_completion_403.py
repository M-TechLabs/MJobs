"""Production collector coverage for bounded collection completion."""
import pytest

from packages.persistence.store import Store
from services.agents.acceptance import CollectionContract
from services.agents.registry import AgentToolContext, PageBudget
from services.discovery.sources.collect import SourceCollectionContractError, collect_source, configure_source
from services.discovery.sources.contract import (
    CollectionStrategy, SearchBatch, SourceCapabilities, SourceCapability,
    SourceCompany, SourceItem,
)
from services.discovery.sources.registry import SourceAdapterRegistry
from services.discovery.sources.remoteok import RemoteOK


@pytest.fixture
def collection(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'completion.db').as_posix()}")
    store.migrate()
    state = {"items": (), "complete": True, "searches": 0}
    company = SourceCompany(("fixture", "employer"), "Example", "")

    class Adapter(RemoteOK):
        def capabilities(self):
            return SourceCapabilities(CollectionStrategy.BROWSER,
                                      frozenset({SourceCapability.DISCOVERY}))

        def search(self):
            state["searches"] += 1
            self.check.consume_page()
            items = tuple(SourceItem({"id": i, "position": "Python Engineer",
                                      "company": "Example", "location": "Remote",
                                      "description": "Python SQL role",
                                      "url": f"https://fixture.invalid/jobs/{i}"}, company)
                          for i in state["items"])
            return SearchBatch("https://fixture.invalid/jobs", items,
                               complete_inventory=state["complete"])

    registry = SourceAdapterRegistry((("fixture_completion",
                                       lambda _source, **kwargs: Adapter(**kwargs)),))
    source_id = configure_source(store, "employer", provider="fixture_completion", registry=registry)
    try:
        yield store, source_id, registry, state
    finally:
        store.engine.dispose()


def context(max_pages=1):
    ctx = AgentToolContext("run", "profile", "collect", page_budget=PageBudget(max_pages))
    def check():
        ctx.check_budget()
    check.consume_page = ctx.consume_page
    check.page_budget = ctx.page_budget
    return check


def contract(count=1, tail=None):
    return CollectionContract("items", count_key="count", expected_count=count,
                              tail_key="id" if tail is not None else None, expected_tail=tail)


def test_real_collector_accepts_complete_inventory_count_and_tail(collection):
    store, source_id, registry, state = collection
    state["items"] = (7,)
    result = collect_source(store, source_id, None, registry=registry, check=context(),
                            collection_contract=contract(tail=7))
    assert result["jobs_seen"] == 1
    assert result["collection_result"]["code"] == "OUTPUT_VALID"
    with store.engine.connect() as connection:
        from packages.persistence import models as m
        from sqlalchemy import select
        source = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id)).mappings().one()
    assert source["health_status"] == "HEALTHY"
    assert source["consecutive_failures"] == 0


@pytest.mark.parametrize(("items", "expected_count", "complete", "expected"), [
    ((), 1, False, "COUNT_UNKNOWN"),
    ((7,), 2, True, "COUNT_MISMATCH"),
])
def test_real_collector_distinguishes_unknown_and_expected_count_mismatch(
        collection, items, expected_count, complete, expected):
    store, source_id, registry, state = collection
    state["items"], state["complete"] = items, complete
    with pytest.raises(SourceCollectionContractError) as failure:
        collect_source(store, source_id, None, registry=registry, check=context(),
                       collection_contract=contract(count=expected_count))
    assert failure.value.stop_reason == expected
    with store.engine.connect() as connection:
        from packages.persistence import models as m
        from sqlalchemy import select
        source = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id)).mappings().one()
    assert source["health_status"] != "COLLECTING"
    assert source["consecutive_failures"] == 0


def test_real_collector_accepts_verified_empty_inventory(collection):
    store, source_id, registry, state = collection
    result = collect_source(store, source_id, None, registry=registry, check=context(),
                            collection_contract=contract(count=0))
    assert result["jobs_seen"] == 0
    assert result["collection_result"]["code"] == "OUTPUT_VALID"


def test_real_collector_rejects_bad_tail_and_restores_persisted_state(collection):
    store, source_id, registry, state = collection
    state["items"] = (7,)
    with pytest.raises(SourceCollectionContractError) as failure:
        collect_source(store, source_id, None, registry=registry, check=context(),
                       collection_contract=contract(tail=999))
    assert failure.value.stop_reason == "TAIL_MISMATCH"
    with store.engine.connect() as connection:
        from packages.persistence import models as m
        from sqlalchemy import select
        source = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id)).mappings().one()
    assert source["health_status"] != "COLLECTING"
    assert source["consecutive_failures"] == 0


def test_real_collector_reports_exhausted_and_missing_page_budget(collection):
    store, source_id, registry, state = collection
    exhausted_check = context()
    exhausted_check.consume_page()
    with pytest.raises(Exception) as exhausted:
        collect_source(store, source_id, None, registry=registry, check=exhausted_check,
                       collection_contract=contract())
    assert isinstance(exhausted.value, SourceCollectionContractError)
    assert exhausted.value.stop_reason == "PAGE_BUDGET_EXHAUSTED"
    assert exhausted_check.page_budget.consumed == 1
    with store.engine.connect() as connection:
        from packages.persistence import models as m
        from sqlalchemy import select
        source = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id)).mappings().one()
    assert source["health_status"] != "COLLECTING"
    assert source["consecutive_failures"] == 0

    # A fresh source avoids cooldown after the first attempt.
    source_id = configure_source(store, "second", provider="fixture_completion", registry=registry)
    with pytest.raises(SourceCollectionContractError) as missing:
        collect_source(store, source_id, None, registry=registry, check=lambda: None,
                       collection_contract=contract())
    assert missing.value.stop_reason == "PAGE_BUDGET_REQUIRED"


@pytest.mark.parametrize(("items", "count", "expected"), [
    ((), None, "COUNT_UNKNOWN"),
    ((7,), 2, "COUNT_MISMATCH"),
])
def test_real_collector_surfaces_empty_unknown_and_truncated_count(collection, items, count, expected):
    store, source_id, registry, state = collection
    state["items"], state["count"] = items, count
    if not items:
        state["complete"] = False
    with pytest.raises(SourceCollectionContractError) as failure:
        collect_source(store, source_id, None, registry=registry, check=context(),
                       collection_contract=contract(count=2 if items else 1))
    assert failure.value.stop_reason == expected
