"""Arbeitnow Retry-After values remain intact through callers and collection."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources import collect as source_collection
from services.discovery.sources import arbeitnow
from services.discovery.sources.collect import configure_source
from services.discovery.sources.errors import SourceError
from workers import dispatch, operations, tasks
from workers.dispatch import enqueue_operation
from workers.tasks import execute_operation


YEAR = 31_536_000
INSTANT = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)


class FrozenDateTime(datetime):
    current = INSTANT

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


def frozen_now():
    return FrozenDateTime.current.isoformat()


@pytest.mark.parametrize("delay", [YEAR, YEAR + 1])
def test_adapter_preserves_at_limit_and_over_limit_retry_after(delay):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": str(delay)}, request=request)

    adapter = arbeitnow.Arbeitnow(transport=httpx.MockTransport(respond))
    with pytest.raises(SourceError) as failure:
        adapter.search()

    assert failure.value.code == "SOURCE_RATE_LIMITED"
    assert failure.value.retry_seconds == delay
    assert len(requests) == 1


def test_over_limit_retry_after_disables_source_and_schedules_no_worker_retry(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'arbeitnow-over-limit.db').as_posix()}"
    store = Store(url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile({"id": "synthetic-profile", "name": "Synthetic", "email": "x@example.test",
                        "answers": [], "facts": []})
    source_id = configure_source(store, "default", provider="arbeitnow", rate_limit=600,
                                 jitter_seconds=0)
    requests = []
    response_times = []

    def respond(request):
        requests.append(request)
        response_times.append(FrozenDateTime.current)
        return httpx.Response(429, headers={"Retry-After": str(YEAR + 1)}, request=request)

    transport = httpx.MockTransport(respond)
    real_collect = source_collection.collect_source

    def collect_with_recording_transport(*args, **kwargs):
        kwargs["transport"] = transport
        return real_collect(*args, **kwargs)

    monkeypatch.setattr("workers.tasks.Store", lambda _url: Store(url))
    monkeypatch.setattr(tasks, "collect_source", collect_with_recording_transport)
    monkeypatch.setattr(source_collection, "datetime", FrozenDateTime)
    monkeypatch.setattr("workers.retries.datetime", FrozenDateTime)
    monkeypatch.setattr(dispatch, "now", frozen_now)
    monkeypatch.setattr(operations, "now", frozen_now)
    monkeypatch.setattr(tasks, "now", frozen_now)
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
    operation_id = enqueue_operation(store, "DISCOVER", "synthetic-profile", {"source_id": source_id})

    result = execute_operation(operation_id)
    assert len(requests) == 1
    assert str(requests[0].url) == arbeitnow.API_URL
    assert response_times == [INSTANT]
    assert result["status"] == "DEAD_LETTERED"

    store.engine.dispose()
    reopened = Store(url)
    with reopened.engine.connect() as connection:
        source = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id)).mappings().one()
        operation = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one()
    response_boundary = response_times[0]
    assert source["enabled"] is False
    assert source["last_error"] == "SOURCE_RATE_LIMITED"
    assert datetime.fromisoformat(source["backoff_until"]) == response_boundary + timedelta(seconds=YEAR + 1)
    assert operation["retry_count"] == 0
    assert operation["next_attempt_at"] is None
    assert operation["state"] == "DEAD_LETTERED"

    with pytest.raises(SourceError, match="^SOURCE_DISABLED$"):
        real_collect(reopened, source_id, None, refresh_matches=False,
                     transport=httpx.MockTransport(respond))
    assert len(requests) == 1
    reopened.engine.dispose()
