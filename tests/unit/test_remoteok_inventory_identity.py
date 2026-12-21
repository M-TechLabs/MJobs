"""Synthetic Remote OK inventory consistency; no live provider requests."""
from copy import deepcopy

import httpx
import pytest

from services.discovery.sources.remoteok import RemoteOK, SourceError


def posting(identity="42", **changes):
    return {"id": identity, "position": "Engineer", "company": "Fixture Co", **changes}


def adapter_for(rows):
    return RemoteOK(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=rows)))


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("operation", ["search", "limit", "fetch"])
@pytest.mark.parametrize("second_id", ["42", 42, "0042", " 42 "])
def test_conflicts_are_rejected_before_selection(reverse, operation, second_id):
    rows = [posting(), posting(second_id, position="Different role")]
    if reverse:
        rows.reverse()
    adapter = adapter_for(rows)
    with pytest.raises(SourceError, match="SOURCE_DUPLICATE_JOB_ID"):
        if operation == "fetch":
            adapter.fetch("42")
        else:
            adapter.search(limit=1 if operation == "limit" else None)
    assert adapter.health() == "SOURCE_DUPLICATE_JOB_ID"


def test_exact_repeats_collapse_without_changing_raw_or_order():
    first, second = posting(), posting("43")
    rows = [{"legal": "Fixture metadata"}, first, deepcopy(first), second]
    adapter = adapter_for(rows)
    batch = adapter.search(limit=2)
    assert [item.raw for item in batch.items] == [first, second]
    assert batch.complete_inventory is False
    assert adapter.health() == "HEALTHY"


def test_normalized_aliases_with_different_raw_values_are_not_exact_repeats():
    adapter = adapter_for([posting("42"), posting(42)])
    with pytest.raises(SourceError, match="SOURCE_DUPLICATE_JOB_ID"):
        adapter.search()


def test_non_numeric_ids_remain_supported():
    adapter = adapter_for([posting("role-42"), posting("role-43")])
    assert [adapter.normalize(item.raw)["requisition"]
            for item in adapter.search().items] == ["role-42", "role-43"]


def test_clean_inventory_recovers_after_conflict():
    rows = [posting(), posting(position="Different role")]
    adapter = adapter_for(rows)
    with pytest.raises(SourceError, match="SOURCE_DUPLICATE_JOB_ID"):
        adapter.search()
    rows.pop()
    assert len(adapter.search().items) == 1
    assert adapter.health() == "HEALTHY"


@pytest.mark.parametrize("identity", [[42], {"value": 42}, "²"])
def test_invalid_identity_has_truthful_health(identity):
    adapter = adapter_for([posting(identity)])
    with pytest.raises(SourceError, match="SOURCE_INVALID_JOB"):
        adapter.search()
    assert adapter.health() == "SOURCE_INVALID_JOB"


def test_inventory_processing_checks_cancellation(monkeypatch):
    from services.discovery.sources import remoteok

    processed = []
    original = remoteok.plain_text

    def tracked(value):
        processed.append(value)
        return original(value)

    def check():
        if processed:
            raise SourceError("SOURCE_TIME_LIMIT")

    monkeypatch.setattr(remoteok, "plain_text", tracked)
    adapter = adapter_for([posting(), posting("43")])
    adapter.check = check
    with pytest.raises(SourceError, match="SOURCE_TIME_LIMIT"):
        adapter.search()
    assert len(processed) == 1
