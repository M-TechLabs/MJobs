"""Native-shaped async ports prove browser IPC bounds without provider access."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from services.discovery.sources import browser_bounds
from services.discovery.sources.browser_bounds import BrowserBudget
from services.discovery.sources.errors import SourceError
from workers.operations import OperationCancelled, OperationControlUnavailable, OperationTimedOut


class Check:
    def __call__(self):
        pass

    def remaining_seconds(self):
        return .06


class Port:
    def __init__(self, operation):
        self.operation = operation
        self._sync = asyncio.run

    def __getattr__(self, name):
        return lambda *args, **kwargs: self._sync(self.operation(*args, **kwargs))


@pytest.mark.parametrize('method', [
    'launch', 'new_context', 'new_page', 'goto', 'content',
    'all_text_contents', 'count', 'get_attribute', 'fulfill', 'abort',
    'route', 'route_web_socket', 'close',
])
def test_stalled_native_call_is_cancelled_and_never_replayed(method, monkeypatch):
    # Advance a module-local clock only once the native coroutine starts, so
    # runner scheduling delay cannot expire the 0.06 s budget before it ever
    # starts and fail the cancellation assertions for the wrong reason.
    now = [0.0]
    monkeypatch.setattr(browser_bounds, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    started, ended = [], []
    async def operation():
        started.append(True)
        now[0] += .07
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(True)
    port = Port(operation)
    original = port._sync
    before = time.monotonic()
    with pytest.raises(SourceError, match='SOURCE_TIME_LIMIT'):
        BrowserBudget(Check(), 10).call(port, method)
    assert time.monotonic() - before < 8
    assert started == ended == [True]
    assert port._sync is original


@pytest.mark.parametrize('failure_type', [OperationCancelled, OperationControlUnavailable, OperationTimedOut])
def test_pending_call_observes_stop_and_preserves_identity(failure_type):
    entered = []
    failure = failure_type()
    class Stop(Check):
        def __call__(self):
            if entered:
                raise failure
    async def operation():
        entered.append(True)
        await asyncio.Event().wait()
    with pytest.raises(failure_type) as raised:
        BrowserBudget(Stop(), 10).call(Port(operation), 'content')
    assert raised.value is failure


def test_shared_absolute_budget_is_not_restarted_between_calls(monkeypatch):
    # Advance a module-local clock instead of sleeping so scheduler jitter
    # cannot consume the 0.06 s budget before the first call finishes.
    now = [0.0]
    monkeypatch.setattr(browser_bounds, 'time', SimpleNamespace(monotonic=lambda: now[0]))

    async def operation():
        now[0] += .04
        return 'ok'
    budget = BrowserBudget(Check(), 10)
    port = Port(operation)
    assert budget.call(port, 'content') == 'ok'
    with pytest.raises(SourceError, match='SOURCE_TIME_LIMIT'):
        budget.call(port, 'count')
    assert BrowserBudget(Check(), 10).call(port, 'content') == 'ok'


def test_cleanup_gets_separate_bounded_allowance_after_stop(monkeypatch):
    monkeypatch.setattr(browser_bounds, 'CLEANUP_SECONDS', .03)
    class Stop(Check):
        def __call__(self):
            raise OperationCancelled()
    async def stalled():
        await asyncio.Event().wait()
    with pytest.raises(SourceError, match='BROWSER_COLLECTION_FAILED'):
        BrowserBudget(Stop(), 10).call(Port(stalled), 'close', cleanup=True)


def test_absent_native_bridge_has_no_unbounded_fallback():
    calls = []
    with pytest.raises(SourceError, match='BROWSER_RUNTIME_UNAVAILABLE'):
        BrowserBudget(Check(), 10).call(SimpleNamespace(content=lambda: calls.append(True)), 'content')
    assert calls == []


def test_primary_timeout_survives_cleanup_failure():
    from services.discovery.sources.browser import _close_without_masking_control
    failure = SourceError('SOURCE_TIME_LIMIT')
    def cleanup():
        raise SourceError('BROWSER_COLLECTION_FAILED')
    with pytest.raises(SourceError) as raised:
        try:
            raise failure
        finally:
            _close_without_masking_control(cleanup)
    assert raised.value is failure


@pytest.mark.parametrize('code', ['BROWSER_PAGE_TOO_LARGE', 'SOURCE_PAYLOAD_INVALID'])
def test_non_control_source_error_does_not_mask_cleanup_failure(code):
    from services.discovery.sources.browser import _close_without_masking_control
    cleanup_failure = RuntimeError('cleanup failed')

    def cleanup():
        raise cleanup_failure

    with pytest.raises(RuntimeError) as raised:
        try:
            raise SourceError(code)
        finally:
            _close_without_masking_control(cleanup)
    assert raised.value is cleanup_failure


def test_cancellation_suppressing_native_call_has_bounded_grace(monkeypatch):
    monkeypatch.setattr(browser_bounds, 'CANCEL_SECONDS', .02)

    async def scenario():
        release = asyncio.Event()
        ended = asyncio.Event()

        async def stubborn():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()
                return 'late result'
            finally:
                ended.set()

        budget = BrowserBudget(Check(), 10)
        before = time.monotonic()
        try:
            with pytest.raises(SourceError, match='SOURCE_TIME_LIMIT'):
                await budget._wait(stubborn(), budget.deadline, False)
            assert time.monotonic() - before < 8
            assert not ended.is_set()
        finally:
            release.set()
            await asyncio.wait_for(ended.wait(), timeout=1)

    asyncio.run(scenario())
