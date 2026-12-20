"""Local native driver lifecycle and output-bound receipts; no provider I/O."""
import asyncio
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.discovery.sources import browser_runtime as runtime
from services.discovery.sources.browser_bounds import BrowserBudget
from services.discovery.sources.errors import SourceError
from workers.operations import OperationCancelled


class Check:
    def __call__(self):
        pass

    def remaining_seconds(self):
        return 20


@pytest.mark.parametrize('already_exited', [False, True])
def test_forced_posix_cleanup_never_certifies_descendants_from_root_exit(already_exited):
    # Exercise the POSIX branch on Windows without changing global platform
    # detection or signalling any real process/group.
    kills = []
    process = SimpleNamespace(returncode=0 if already_exited else None)

    def kill():
        kills.append(True)
        process.returncode = -9

    process.kill = kill
    tree = object.__new__(runtime.DriverTree)
    tree.job = tree.query = None
    tree.process = process
    with pytest.raises(SourceError, match='BROWSER_CLEANUP_UNCONFIRMED'):
        asyncio.run(tree.close())
    assert kills == ([] if already_exited else [True])


def test_posix_graceful_shutdown_accepts_driver_exit_without_forced_signal():
    tree = object.__new__(runtime.DriverTree)
    tree.job = tree.query = None
    tree.process = SimpleNamespace(returncode=0)
    asyncio.run(tree.close(graceful=True))


def test_protocol_frame_limit_rejects_header_before_body_materialization():
    async def run():
        tree = SimpleNamespace()
        transport = runtime._transport(asyncio.get_running_loop(), tree)
        read = AsyncMock(side_effect=[(runtime.MAX_PROTOCOL_BYTES + 1).to_bytes(4, 'little')])
        transport._proc = SimpleNamespace(stdout=SimpleNamespace(readexactly=read))
        transport._stopped_future = asyncio.get_running_loop().create_future()
        await transport.run()
        assert isinstance(transport.on_error_future.exception(), SourceError)
        assert transport.on_error_future.exception().code == 'BROWSER_ARTIFACT_TOO_LARGE'
        read.assert_awaited_once_with(4)
    asyncio.run(run())


@pytest.mark.skipif(sys.platform != 'win32', reason='native Windows Job accounting receipt')
@pytest.mark.parametrize('cancel', [False, True])
def test_stalled_driver_initialization_reaps_owned_descendant(tmp_path, monkeypatch, cancel):
    child_ready = tmp_path / 'ready'
    script = tmp_path / 'driver.py'
    script.write_text(
        'import subprocess, sys, time\n'
        'from pathlib import Path\n'
        'time.sleep(.1)\n'
        'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], '
        'stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
        f'Path({str(child_ready)!r}).write_text("ready")\n'
        'time.sleep(60)\n', encoding='utf-8')
    monkeypatch.setattr('playwright._impl._driver.compute_driver_executable',
                        lambda: (sys.executable, str(script)))
    retained = []
    original = runtime._transport

    def capture(loop, tree):
        retained.append(tree.job.query_handle())
        return original(loop, tree)

    monkeypatch.setattr(runtime, '_transport', capture)
    failure = OperationCancelled()

    class Stop(Check):
        def __call__(self):
            if cancel and child_ready.exists():
                raise failure

    started = time.monotonic()
    try:
        with pytest.raises(OperationCancelled if cancel else SourceError) as raised:
            with runtime.bounded_playwright(BrowserBudget(Stop(), 1.0)):
                pytest.fail('uninitialized driver must never be yielded')
        assert child_ready.exists()
        if cancel:
            assert raised.value is failure
        else:
            assert raised.value.code == 'SOURCE_TIME_LIMIT'
        assert time.monotonic() - started < 5
        assert retained[0].status() == 'EXITED'
        assert retained[0].accounting()['total'] >= 2
    finally:
        for query in retained:
            query.close()


@pytest.mark.skipif(sys.platform != 'win32', reason='native Windows Job accounting receipt')
def test_wedged_shutdown_kills_driver_and_browser_then_fresh_runtime_recovers(monkeypatch):
    from playwright._impl._connection import Connection
    original_stop = Connection.stop_async
    original_transport = runtime._transport
    retained = []

    def capture(loop, tree):
        retained.append(tree.job.query_handle())
        return original_transport(loop, tree)

    async def stalled_stop(self):
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime, '_transport', capture)
    monkeypatch.setattr(runtime, 'CLEANUP_SECONDS', .2)
    try:
        with pytest.raises(SourceError, match='BROWSER_COLLECTION_FAILED'):
            with runtime.bounded_playwright(BrowserBudget(Check(), 5)) as playwright:
                playwright.chromium.launch(headless=True)
                monkeypatch.setattr(Connection, 'stop_async', stalled_stop)
        assert retained[0].status() == 'EXITED'
        assert retained[0].accounting()['total'] >= 2
        monkeypatch.setattr(Connection, 'stop_async', original_stop)
        with runtime.bounded_playwright(BrowserBudget(Check(), 5)) as playwright:
            browser = playwright.chromium.launch(headless=True)
            browser.close()
        assert retained[1].status() == 'EXITED'
    finally:
        for query in retained:
            query.close()


def test_renderer_output_is_refused_before_values_cross_protocol():
    with runtime.bounded_playwright(BrowserBudget(Check(), 5)) as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content('<main>' + 'é' * 1000 + '</main>')
        assert page.evaluate(runtime.CONTENT_SCRIPT, 1000) is None
        assert 'é' * 1000 in page.evaluate(runtime.CONTENT_SCRIPT, 4000)
        page.set_content('<script type="application/ld+json">' + 'x' * 2000 + '</script>')
        assert page.evaluate(runtime.SCRIPTS_SCRIPT, 1000) is None
        assert page.evaluate(runtime.SCRIPTS_SCRIPT, 3000) == ['x' * 2000]
        page.set_content('<script type="application/ld+json">{}</script>' * 65)
        assert page.evaluate(runtime.SCRIPTS_SCRIPT, 3000) is None
        browser.close()
