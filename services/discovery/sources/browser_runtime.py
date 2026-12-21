"""Operation-owned Playwright driver with bounded protocol and tree teardown.

Uses the pinned Playwright bridge; no global monkeypatch or shared driver.
The trusted driver is contained before its protocol initialization runs, hence
before any browser launch command can create descendants.
"""
import asyncio
from contextlib import contextmanager
import json
import subprocess
import sys
import time
from types import SimpleNamespace

from services.discovery.sources.browser_bounds import CLEANUP_SECONDS, POLL_SECONDS
from services.discovery.sources.errors import SourceError

MAX_PROTOCOL_BYTES = 16_000_000


class DriverTree:
    def __init__(self):
        self.job = self.query = self.process = None
        if sys.platform == 'win32':
            from services.applications.browser_tree import BrowserTreeJob
            self.job = BrowserTreeJob()
            self.query = self.job.query_handle()

    def attach(self, process):
        self.process = process
        if self.job is not None:
            from ctypes import wintypes
            kernel = self.job._kernel
            assign = kernel.AssignProcessToJobObject
            assign.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            assign.restype = wintypes.BOOL
            # Retain the original subprocess object handle, never reopen a PID.
            handle = process._transport._proc._handle
            if not assign(self.job._handle, int(handle)):
                process.kill()
                raise SourceError('BROWSER_RUNTIME_UNAVAILABLE')

    async def close(self, *, graceful=False):
        try:
            if self.process is None:
                return
            if self.job is not None:
                from ctypes import wintypes
                terminate = self.job._kernel.TerminateJobObject
                terminate.argtypes = [wintypes.HANDLE, wintypes.UINT]
                terminate.restype = wintypes.BOOL
                if not terminate(self.job._handle, 1):
                    raise SourceError('BROWSER_CLEANUP_UNCONFIRMED')
            else:
                # A POSIX process group is not a tree: Chromium may detach.
                # Never signal a numeric group after its original leader exits
                # or treat root exit as proof that descendants were reaped.
                if not graceful and self.process.returncode is None:
                    self.process.kill()
            deadline = time.monotonic() + CLEANUP_SECONDS
            while time.monotonic() < deadline:
                if self.job is not None:
                    exited = self.query.status() == 'EXITED'
                else:
                    exited = self.process.returncode is not None
                if exited and self.process.returncode is not None:
                    if self.job is None and not graceful:
                        raise SourceError('BROWSER_CLEANUP_UNCONFIRMED')
                    return
                await asyncio.sleep(POLL_SECONDS)
            raise SourceError('BROWSER_CLEANUP_UNCONFIRMED')
        finally:
            if self.query is not None:
                self.query.close()
            if self.job is not None:
                self.job.close()


def _transport(loop, tree):
    from playwright._impl._driver import compute_driver_executable, get_driver_env
    from playwright._impl._transport import PipeTransport

    class BoundedTransport(PipeTransport):
        async def connect(self):
            self._stopped_future = loop.create_future()
            executable, entrypoint = compute_driver_executable()
            options = ({'creationflags': subprocess.CREATE_NO_WINDOW}
                       if sys.platform == 'win32' else {'start_new_session': True})
            self._proc = await asyncio.create_subprocess_exec(
                executable, entrypoint, 'run-driver',
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=32768,
                env=get_driver_env(), **options)
            tree.attach(self._proc)
            self._output = self._proc.stdin

        async def run(self):
            try:
                while not self._stopped:
                    header = await self._proc.stdout.readexactly(4)
                    size = int.from_bytes(header, 'little')
                    if size > MAX_PROTOCOL_BYTES:
                        raise SourceError('BROWSER_ARTIFACT_TOO_LARGE')
                    data = await self._proc.stdout.readexactly(size)
                    self.on_message(json.loads(data))
            except Exception as failure:
                if not self._stopped and not self.on_error_future.done():
                    self.on_error_future.set_exception(failure)
            finally:
                if not self._stopped_future.done():
                    self._stopped_future.set_result(None)

    return BoundedTransport(loop)


@contextmanager
def bounded_playwright(budget):
    from greenlet import greenlet
    from playwright._impl._connection import Connection
    from playwright._impl._object_factory import create_remote_object
    from playwright._impl._sync_base import SyncBase
    from playwright.sync_api._generated import Playwright
    from services.discovery.sources.browser import _close_without_masking_control

    loop = asyncio.new_event_loop()
    tree = DriverTree()
    dispatcher = greenlet(loop.run_forever)
    transport = _transport(loop, tree)
    previous_protocol_error = budget.protocol_error
    budget.protocol_error = lambda: (
        transport.on_error_future.exception()
        if transport.on_error_future.done() and not transport.on_error_future.cancelled() else None)
    connection = Connection(dispatcher, create_remote_object, transport, loop)
    bridge = SyncBase(SimpleNamespace(_loop=loop, _dispatcher_fiber=dispatcher))
    runner = loop.create_task(connection.run_as_sync())

    async def initialize():
        done, _ = await asyncio.wait(
            {connection.playwright_future, transport.on_error_future, runner},
            return_when=asyncio.FIRST_COMPLETED)
        if transport.on_error_future in done:
            return transport.on_error_future.result()
        if runner in done:
            runner.result()
            raise SourceError('BROWSER_RUNTIME_UNAVAILABLE')
        return connection.playwright_future.result()

    def close():
        async def stop():
            graceful = False
            try:
                if getattr(transport, '_output', None) is not None:
                    await budget._wait(connection.stop_async(),
                                       time.monotonic() + CLEANUP_SECONDS, True)
                    graceful = True
            finally:
                await tree.close(graceful=graceful)
        try:
            bridge._sync(stop())
        finally:
            connection.cleanup()
            for task in asyncio.all_tasks(loop):
                task.cancel()
            # Pump cancellation once, without an unbounded gather/shutdown.
            bridge._sync(asyncio.sleep(0))
            for future in (transport.on_error_future, connection.playwright_future, runner):
                if future.done() and not future.cancelled():
                    future.exception()
            loop.call_soon(loop.stop)
            dispatcher.switch()
            asyncio._set_running_loop(None)
            loop.close()

    try:
        implementation = bridge._sync(budget._wait(
            initialize(), min(budget.deadline, time.monotonic() + budget.request_timeout), False))
        yield Playwright(implementation)
    finally:
        try:
            _close_without_masking_control(close)
        finally:
            budget.protocol_error = previous_protocol_error


# Renderer allocations stay in the owned process tree. Only accepted, capped
# values cross IPC; the transport also caps every serialized response frame.
CONTENT_SCRIPT = """limit => {
    const value = document.documentElement.outerHTML;
    return new TextEncoder().encode(value).length > limit ? null : value;
}"""
SCRIPTS_SCRIPT = """limit => {
    const nodes = document.querySelectorAll('script[type="application/ld+json"]');
    if (nodes.length > 64) return null;
    const values = []; let total = 0;
    for (const node of nodes) {
        const value = node.textContent || ''; total += value.length;
        if (total > limit) return null;
        values.push(value);
    }
    return values;
}"""
