"""Public sources preserve local timeout authority over late transport errors."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store, now
from services.discovery.sources import http_client
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_client import RequestPolicy, SourceHttpClient
from workers.operations import (
    OperationCancelled,
    OperationControlUnavailable,
    OperationTimedOut,
)


class PendingWatcher:
    """Keep the synthetic watcher out of the request-close race."""

    def __init__(self, **_kwargs):
        pass

    def start(self):
        pass

    def is_alive(self):
        return False


def pending_watchers():
    return SimpleNamespace(
        Event=http_client.threading.Event,
        Lock=http_client.threading.Lock,
        BoundedSemaphore=http_client.threading.BoundedSemaphore,
        local=http_client.threading.local,
        Thread=PendingWatcher,
    )


@pytest.fixture
def greenhouse_store(tmp_path: Path):
    store = Store(f"sqlite:///{(tmp_path / 'late-transport.db').as_posix()}")
    store.migrate()
    store.save_profile({
        "id": "fixture",
        "name": "Synthetic profile",
        "email": "synthetic@example.invalid",
        "answers": [],
        "facts": [],
    })
    try:
        yield store
    finally:
        store.engine.dispose()


def _native_collection(store, budget):
    source_id = configure_source(
        store, "example", provider="greenhouse", request_timeout=2,
        rate_limit=600, jitter_seconds=0,
    )
    with store.engine.begin() as connection:
        connection.execute(m.operations.insert().values(
            id="parent-operation",
            kind="DISCOVER",
            entity_id="fixture",
            params={"source_id": source_id},
            state="RUNNING",
            updated_at=now(),
            attempt_count=1,
            cancel_requested=False,
            lease_expires_at=(
                datetime.now(timezone.utc) + timedelta(minutes=5)
            ).isoformat(),
        ))
    clock = [0.0]
    dispatched = []

    def check():
        return None

    check.remaining_seconds = lambda: max(0.0, budget - clock[0])

    def handler(request):
        dispatched.append(request)
        clock[0] = 0.04
        raise httpx.ConnectError("synthetic late transport failure", request=request)

    return source_id, clock, dispatched, check, httpx.MockTransport(handler)


def test_native_greenhouse_late_connect_error_keeps_local_timeout_and_health(
        greenhouse_store):
    store = greenhouse_store
    source_id, clock, dispatched, check, transport = _native_collection(store, 0.04)
    fake_clock = SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())

    with patch.object(http_client, "time", fake_clock), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(OperationTimedOut) as raised:
            collect_source(
                store, source_id, "fixture", check=check, transport=transport,
                native_posting_id=1234, parent_operation_id="parent-operation",
                parent_operation_attempt=1,
            )

    assert str(raised.value) == "OPERATION_TIMEOUT"
    assert len(dispatched) == 1
    with store.engine.connect() as connection:
        source = dict(connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id,
        )).mappings().one())
        observations = list(connection.execute(select(m.source_quality_observations).where(
            m.source_quality_observations.c.configured_source_id == source_id,
        )).mappings())
        jobs = list(connection.execute(select(m.jobs.c.id)).mappings())
    assert source["health_status"] == "NOT_CHECKED"
    assert source["consecutive_failures"] == 0
    assert source["last_error"] is None
    assert source["backoff_until"] is None
    assert observations == []
    assert jobs == []


def test_native_greenhouse_early_connect_error_stays_provider_failure(
        greenhouse_store):
    store = greenhouse_store
    source_id, clock, dispatched, check, transport = _native_collection(store, 10.0)
    fake_clock = SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())

    with patch.object(http_client, "time", fake_clock), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(SourceError) as raised:
            collect_source(
                store, source_id, "fixture", check=check, transport=transport,
                native_posting_id=1234, parent_operation_id="parent-operation",
                parent_operation_attempt=1,
            )

    assert raised.value.code == "SOURCE_NETWORK_ERROR"
    assert len(dispatched) == 1
    with store.engine.connect() as connection:
        source = dict(connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id,
        )).mappings().one())
        observations = list(connection.execute(select(m.source_quality_observations).where(
            m.source_quality_observations.c.configured_source_id == source_id,
        )).mappings())
    assert source["health_status"] == "FAILED"
    assert source["consecutive_failures"] == 1
    assert source["last_error"] == "NETWORK_ERROR"
    assert source["backoff_until"] is not None
    assert len(observations) == 1
    assert observations[0]["succeeded"] is False


def test_raw_transport_error_after_absolute_deadline_is_local_time_limit():
    clock = [100.0]
    requests = []

    def handler(request):
        requests.append(request)
        clock[0] = 106.0
        raise httpx.ConnectError("synthetic late transport failure", request=request)

    client = SourceHttpClient(
        transport=httpx.MockTransport(handler),
        request_timeout=10,
        rate_limit=600,
        policy=RequestPolicy(raw_transport_errors=True),
    )
    with patch.object(http_client, "time",
                      SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(SourceError) as raised:
            client.get_json("https://example.invalid/jobs", absolute_deadline=105.0)

    assert raised.value.code == "SOURCE_TIME_LIMIT"
    assert len(requests) == 1


def test_raw_transport_error_preserves_worker_stop_identity():
    clock = [100.0]
    stop = OperationCancelled("synthetic local stop")

    def check():
        if clock[0] >= 105.0:
            raise stop

    def handler(request):
        clock[0] = 106.0
        raise httpx.ConnectError("synthetic late transport failure", request=request)

    client = SourceHttpClient(
        transport=httpx.MockTransport(handler),
        check=check,
        request_timeout=10,
        rate_limit=600,
        policy=RequestPolicy(raw_transport_errors=True),
    )
    with patch.object(http_client, "time",
                      SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(OperationCancelled) as raised:
            client.get_json("https://example.invalid/jobs")

    assert raised.value is stop


@pytest.mark.parametrize(
    "error_type",
    [OperationCancelled, OperationTimedOut, OperationControlUnavailable],
)
def test_late_raw_transport_error_preserves_each_local_stop_identity(error_type):
    clock = [100.0]
    stop = error_type()

    def check():
        if clock[0] >= 105.0:
            raise stop

    def handler(request):
        clock[0] = 106.0
        raise httpx.ConnectError("synthetic late transport failure", request=request)

    client = SourceHttpClient(
        transport=httpx.MockTransport(handler),
        check=check,
        request_timeout=10,
        rate_limit=600,
        policy=RequestPolicy(raw_transport_errors=True),
    )
    with patch.object(http_client, "time",
                      SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(error_type) as raised:
            client.get_json(
                "https://example.invalid/jobs", absolute_deadline=105.0,
            )

    assert raised.value is stop


def test_early_raw_transport_error_keeps_identity_over_late_slow_check():
    clock = [100.0]
    completed = [False]
    failure = httpx.ConnectError("synthetic early transport failure")
    stop = OperationTimedOut("OPERATION_TIMEOUT")

    def check():
        if completed[0]:
            clock[0] = 115.0
            raise stop

    check.remaining_seconds = lambda: 110.0 - clock[0]

    def handler(request):
        completed[0] = True
        raise failure

    client = SourceHttpClient(
        transport=httpx.MockTransport(handler),
        check=check,
        request_timeout=2,
        rate_limit=600,
        policy=RequestPolicy(
            raw_transport_errors=True, late_rate_admission=True,
        ),
    )
    with patch.object(http_client, "time",
                      SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(httpx.ConnectError) as raised:
            client.get_json("https://example.invalid/jobs")

    assert raised.value is failure


def test_early_raw_timeout_before_absolute_deadline_keeps_identity():
    clock = [100.0]
    completed = [False]
    failure = httpx.ConnectTimeout("synthetic early provider timeout")
    stop = OperationTimedOut("OPERATION_TIMEOUT")

    def check():
        if completed[0]:
            clock[0] = 115.0
            raise stop

    def handler(request):
        completed[0] = True
        raise failure

    client = SourceHttpClient(
        transport=httpx.MockTransport(handler),
        check=check,
        request_timeout=10,
        rate_limit=600,
        policy=RequestPolicy(raw_transport_errors=True),
    )
    with patch.object(http_client, "time",
                      SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(httpx.ConnectTimeout) as raised:
            client.get_json(
                "https://example.invalid/jobs", absolute_deadline=105.0,
            )

    assert raised.value is failure


def test_late_raw_transport_error_leaves_client_healthy_for_next_request():
    clock = [100.0]
    stage = [1]
    requests = []

    def handler(request):
        requests.append(request)
        if stage[0] == 1:
            stage[0] = 2
            clock[0] = 106.0
            raise httpx.ConnectError(
                "synthetic late transport failure", request=request,
            )
        return httpx.Response(200, json={"ok": True}, request=request)

    client = SourceHttpClient(
        transport=httpx.MockTransport(handler),
        request_timeout=10,
        rate_limit=600,
        policy=RequestPolicy(raw_transport_errors=True),
    )
    with patch.object(http_client, "time",
                      SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(SourceError) as raised:
            client.get_json(
                "https://example.invalid/jobs", absolute_deadline=105.0,
            )
        assert raised.value.code == "SOURCE_TIME_LIMIT"
        recovered = client.get_json(
            "https://example.invalid/jobs", absolute_deadline=120.0,
        )

    assert recovered == {"ok": True}
    assert len(requests) == 2


def _native_source_with_parent(store, *, provider="greenhouse", tenant="example",
                               operation_id="parent-operation"):
    source_id = configure_source(
        store, tenant, provider=provider, request_timeout=2,
        rate_limit=600, jitter_seconds=0,
    )
    if provider == "greenhouse":
        with store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=operation_id,
                kind="DISCOVER",
                entity_id="fixture",
                params={"source_id": source_id},
                state="RUNNING",
                updated_at=now(),
                attempt_count=1,
                cancel_requested=False,
                lease_expires_at=(
                    datetime.now(timezone.utc) + timedelta(minutes=5)
                ).isoformat(),
            ))
    return source_id


def test_native_greenhouse_early_connect_error_keeps_provider_failure(
        greenhouse_store):
    store = greenhouse_store
    source_id = _native_source_with_parent(store)
    clock = [0.0]
    completed = [False]
    stop = OperationTimedOut("OPERATION_TIMEOUT")
    dispatched = []

    def check():
        if completed[0]:
            clock[0] = 20.0
            raise stop

    check.remaining_seconds = lambda: 10.0 - clock[0]

    def handler(request):
        dispatched.append(request)
        completed[0] = True
        raise httpx.ConnectError(
            "synthetic early transport failure", request=request,
        )

    with patch.object(http_client, "time",
                      SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(SourceError) as raised:
            collect_source(
                store, source_id, "fixture",
                check=check, transport=httpx.MockTransport(handler),
                native_posting_id=1234,
                parent_operation_id="parent-operation",
                parent_operation_attempt=1,
            )

    assert raised.value.code == "SOURCE_NETWORK_ERROR"
    assert len(dispatched) == 1
    with store.engine.connect() as connection:
        source = dict(connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id,
        )).mappings().one())
        observations = list(connection.execute(
            select(m.source_quality_observations).where(
                m.source_quality_observations.c.configured_source_id == source_id,
            )
        ).mappings())
    assert source["health_status"] == "FAILED"
    assert source["consecutive_failures"] == 1
    assert source["last_error"] == "NETWORK_ERROR"
    assert source["backoff_until"] is not None
    assert len(observations) == 1
    assert observations[0]["succeeded"] is False


def test_native_greenhouse_late_connect_error_preserves_exact_stop_identity(
        greenhouse_store):
    store = greenhouse_store
    source_id = _native_source_with_parent(store)
    clock = [0.0]
    stop = OperationTimedOut("OPERATION_TIMEOUT")
    dispatched = []

    def check():
        if clock[0] >= 0.04:
            raise stop

    check.remaining_seconds = lambda: max(0.0, 0.04 - clock[0])

    def handler(request):
        dispatched.append(request)
        clock[0] = 0.04
        raise httpx.ConnectError(
            "synthetic late transport failure", request=request,
        )

    with patch.object(http_client, "time",
                      SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(OperationTimedOut) as raised:
            collect_source(
                store, source_id, "fixture",
                check=check, transport=httpx.MockTransport(handler),
                native_posting_id=1234,
                parent_operation_id="parent-operation",
                parent_operation_attempt=1,
            )

    assert raised.value is stop
    assert len(dispatched) == 1
    with store.engine.connect() as connection:
        source = dict(connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id,
        )).mappings().one())
        observations = list(connection.execute(
            select(m.source_quality_observations).where(
                m.source_quality_observations.c.configured_source_id == source_id,
            )
        ).mappings())
    assert source["health_status"] == "NOT_CHECKED"
    assert source["consecutive_failures"] == 0
    assert source["last_error"] is None
    assert source["backoff_until"] is None
    assert observations == []


def test_native_greenhouse_late_timeout_then_next_collection_is_healthy(
        greenhouse_store):
    store = greenhouse_store
    source_id = _native_source_with_parent(store)
    clock = [0.0]
    stage = [1]
    budget = [0.04]
    dispatched = []
    raw = {
        "id": 1234,
        "internal_job_id": 5678,
        "title": "Python Engineer",
        "location": {"name": "Remote - United States"},
        "content": "Build services with Python and SQL.",
        "updated_at": "2026-09-29T12:00:00Z",
        "absolute_url": "https://job-boards.greenhouse.io/example/jobs/1234",
        "company_name": "Example Public Employer",
    }

    def check():
        if stage[0] == 1 and clock[0] >= budget[0]:
            raise OperationTimedOut("OPERATION_TIMEOUT")

    check.remaining_seconds = lambda: max(0.0, budget[0] - clock[0])

    def handler(request):
        dispatched.append(request)
        if stage[0] == 1:
            clock[0] = 0.04
            raise httpx.ConnectError(
                "synthetic late transport failure", request=request,
            )
        return httpx.Response(200, json=raw, request=request)

    with patch.object(http_client, "time",
                      SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(OperationTimedOut):
            collect_source(
                store, source_id, "fixture",
                check=check, transport=httpx.MockTransport(handler),
                native_posting_id=1234,
                parent_operation_id="parent-operation",
                parent_operation_attempt=1,
            )
        with store.engine.connect() as connection:
            source = dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == source_id,
            )).mappings().one())
        assert source["health_status"] == "NOT_CHECKED"
        assert source["last_error"] is None
        assert source["backoff_until"] is None

        stage[0] = 2
        budget[0] = 10.0
        clock[0] = 0.0
        result = collect_source(
            store, source_id, "fixture",
            check=check, transport=httpx.MockTransport(handler),
            native_posting_id=1234,
            parent_operation_id="parent-operation",
            parent_operation_attempt=1,
        )

    assert len(dispatched) == 2
    assert result["jobs_seen"] == 1
    with store.engine.connect() as connection:
        source = dict(connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id,
        )).mappings().one())
        observations = list(connection.execute(
            select(m.source_quality_observations).where(
                m.source_quality_observations.c.configured_source_id == source_id,
            )
        ).mappings())
        jobs = list(connection.execute(select(m.jobs.c.id)).mappings())
    assert source["health_status"] == "HEALTHY"
    assert source["consecutive_failures"] == 0
    assert source["last_error"] is None
    assert source["backoff_until"] is None
    assert len(observations) == 1
    assert observations[0]["succeeded"] is True
    assert len(jobs) == 1


def test_native_lever_late_connect_error_preserves_exact_stop_identity(
        greenhouse_store):
    store = greenhouse_store
    source_id = _native_source_with_parent(
        store, provider="lever", tenant="global:synthetic",
    )
    clock = [0.0]
    stop = OperationTimedOut("OPERATION_TIMEOUT")
    dispatched = []

    def check():
        if clock[0] >= 0.04:
            raise stop

    check.remaining_seconds = lambda: max(0.0, 0.04 - clock[0])

    def handler(request):
        dispatched.append(request)
        clock[0] = 0.04
        raise httpx.ConnectError(
            "synthetic late transport failure", request=request,
        )

    with patch.object(http_client, "time",
                      SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(OperationTimedOut) as raised:
            collect_source(
                store, source_id, "fixture",
                check=check, transport=httpx.MockTransport(handler),
            )

    assert raised.value is stop
    assert len(dispatched) == 1
    with store.engine.connect() as connection:
        source = dict(connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id,
        )).mappings().one())
        observations = list(connection.execute(
            select(m.source_quality_observations).where(
                m.source_quality_observations.c.configured_source_id == source_id,
            )
        ).mappings())
        jobs = list(connection.execute(select(m.jobs.c.id)).mappings())
    assert source["health_status"] == "NOT_CHECKED"
    assert source["consecutive_failures"] == 0
    assert source["last_error"] is None
    assert source["backoff_until"] is None
    assert observations == []
    assert jobs == []
