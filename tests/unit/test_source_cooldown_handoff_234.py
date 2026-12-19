"""Offline source cooldown propagation through collection and worker retry state."""
from datetime import datetime, timedelta, timezone
import httpx
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.collect import configure_source
from services.discovery.sources import greenhouse
from workers.dispatch import enqueue_operation
from workers.operations import claim
from workers.tasks import execute_operation


INSTANT = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
STAMP = INSTANT.isoformat()


class FrozenDateTime(datetime):
    current = INSTANT

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


def frozen_now():
    return FrozenDateTime.current.isoformat()


def test_429_cooldown_persists_before_worker_retry_and_prevents_early_claim(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'cooldown.db').as_posix()}"
    store = Store(url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile({"id": "cooldown-profile", "name": "Synthetic", "email": "x@example.test",
                        "answers": [], "facts": []})
    source_id = configure_source(store, "example", provider="greenhouse", rate_limit=600)
    requests = []

    def response(request):
        requests.append((request, FrozenDateTime.current))
        return httpx.Response(429, headers={"Retry-After": "120"}, request=request)

    transport = httpx.MockTransport(response)
    monkeypatch.setattr("services.discovery.sources.http_client.SourceTransport", lambda _check: transport)
    monkeypatch.setattr("workers.tasks.Store", lambda _url: Store(url))
    monkeypatch.setattr("services.discovery.sources.collect.datetime", FrozenDateTime)
    monkeypatch.setattr("workers.retries.datetime", FrozenDateTime)
    monkeypatch.setattr("workers.dispatch.now", frozen_now)
    monkeypatch.setattr("workers.operations.now", frozen_now)
    monkeypatch.setattr("workers.tasks.now", frozen_now)
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
    operation_id = enqueue_operation(store, "DISCOVER", "cooldown-profile", {"source_id": source_id})

    result = execute_operation(operation_id)
    assert result["status"] == "QUEUED"
    # Greenhouse intentionally starts one board and one inventory GET in parallel.
    # Both settle as the same provider rejection; neither is an implicit resend.
    assert len(requests) == 2
    assert {str(request.url).split("?")[0] for request, _at in requests} == {
        "https://boards-api.greenhouse.io/v1/boards/example",
        "https://boards-api.greenhouse.io/v1/boards/example/jobs",
    }

    store.engine.dispose()
    reopened = Store(url)
    with reopened.engine.connect() as connection:
        source = connection.execute(select(m.job_sources).where(m.job_sources.c.id == source_id)).mappings().one()
        operation = connection.execute(select(m.operations).where(m.operations.c.id == operation_id)).mappings().one()
    assert source["last_error"] == "SOURCE_RATE_LIMITED"
    backoff = datetime.fromisoformat(source["backoff_until"])
    response_boundary = max(at for _request, at in requests)
    assert backoff >= response_boundary + timedelta(seconds=120)
    assert operation["state"] == "QUEUED"
    assert operation["current_step"] == "RETRY_WAIT"
    assert operation["retry_count"] == 1
    next_attempt = datetime.fromisoformat(operation["next_attempt_at"])
    assert next_attempt >= response_boundary + timedelta(seconds=120)
    assert next_attempt >= backoff
    FrozenDateTime.current = next_attempt - timedelta(seconds=1)
    assert claim(reopened, operation_id) is None
    assert len(requests) == 2, "worker retry scheduling must not issue a premature source read"
    FrozenDateTime.current = next_attempt
    assert claim(reopened, operation_id) is not None, "operation should become eligible at the persisted due time"
    assert len(requests) == 2, "claiming a due retry must not itself resend the source request"
    reopened.engine.dispose()
