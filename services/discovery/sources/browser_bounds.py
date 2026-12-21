"""Deadline and cancellation bridge for the pinned Playwright sync API."""
import asyncio
import time

from services.discovery.sources.errors import SourceError


POLL_SECONDS = .05
CANCEL_SECONDS = .25
CLEANUP_SECONDS = 2.0


class BrowserBudget:
    def __init__(self, check, request_timeout):
        self.check = check
        self.deadline = time.monotonic() + max(0, check.remaining_seconds())
        self.request_timeout = request_timeout
        self.protocol_error = None

    def checkpoint(self):
        self.check()
        if self.protocol_error is not None:
            failure = self.protocol_error()
            if failure is not None:
                raise failure
        if time.monotonic() >= self.deadline:
            raise SourceError("SOURCE_TIME_LIMIT")

    async def _wait(self, coroutine, deadline, cleanup):
        task = asyncio.ensure_future(coroutine)
        try:
            while True:
                if not cleanup:
                    self.checkpoint()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SourceError("BROWSER_COLLECTION_FAILED" if cleanup else "SOURCE_TIME_LIMIT")
                done, _ = await asyncio.wait({task}, timeout=min(POLL_SECONDS, remaining))
                if done:
                    if not cleanup:
                        self.checkpoint()
                    return task.result()
        finally:
            if not task.done():
                task.cancel()
                # wait_for can wait forever for cancellation-suppressing code.
                # Never await an uncooperative task without a second bound.
                await asyncio.wait({task}, timeout=CANCEL_SECONDS)
            if task.done():
                if not task.cancelled():
                    task.exception()  # Retrieve failures on a simultaneous stop.
            else:
                task.add_done_callback(lambda result: None if result.cancelled() else result.exception())

    def call(self, target, method, *args, cleanup=False, **kwargs):
        if not cleanup:
            self.checkpoint()
        sync = getattr(target, "_sync", None)
        if not callable(sync):
            # No unbounded public-method fallback when the native bridge is absent.
            raise SourceError("BROWSER_RUNTIME_UNAVAILABLE")
        deadline = time.monotonic() + (CLEANUP_SECONDS if cleanup else self.request_timeout)
        if not cleanup:
            deadline = min(deadline, self.deadline)
        sentinel = object()
        previous = target.__dict__.get("_sync", sentinel)
        # Keep the public API's argument/result/handler mapping, intercepting
        # only its native coroutine. Playwright objects are thread-confined.
        target._sync = lambda coroutine: sync(self._wait(coroutine, deadline, cleanup))
        try:
            result = getattr(target, method)(*args, **kwargs)
            if not cleanup:
                self.checkpoint()
            return result
        except Exception as failure:
            from playwright.sync_api import TimeoutError as BrowserTimeout
            if isinstance(failure, BrowserTimeout):
                if not cleanup:
                    self.checkpoint()
                raise SourceError("BROWSER_COLLECTION_FAILED" if cleanup else "SOURCE_TIME_LIMIT") from None
            raise
        finally:
            if previous is sentinel:
                del target._sync
            else:
                target._sync = previous
