"""No-browser ownership tests for the local mock fixture server lifecycle."""
from contextlib import ExitStack
from unittest import TestCase
from unittest.mock import patch

from fixtures import mock_server


class FakeSocket:
    def __init__(self, *, bind_error=None, close_error=None):
        self.bind_error = bind_error
        self.close_error = close_error
        self.close_count = 0

    def bind(self, address):
        if self.bind_error is not None:
            raise self.bind_error

    def getsockname(self):
        return ("127.0.0.1", 43210)

    def close(self):
        self.close_count += 1
        if self.close_error is not None:
            raise self.close_error


class FakeServer:
    def __init__(self, *, started=True, exit_error=None):
        self.started = started
        self.exit_error = exit_error
        self._should_exit = False

    def run(self, **_kwargs):
        raise AssertionError("Fake server must never run")

    @property
    def should_exit(self):
        return self._should_exit

    @should_exit.setter
    def should_exit(self, value):
        if self.exit_error is not None:
            raise self.exit_error
        self._should_exit = value


class FakeThread:
    def __init__(self, *, alive_after_start=True, start_error=None,
                 started_before_error=False, join_error=None,
                 alive_after_join=False):
        self.alive = False
        self.ident = None
        self.alive_after_start = alive_after_start
        self.start_error = start_error
        self.started_before_error = started_before_error
        self.join_error = join_error
        self.alive_after_join = alive_after_join
        self.start_count = 0
        self.join_count = 0
        self.join_timeouts = []

    def start(self):
        self.start_count += 1
        if self.start_error is not None:
            if self.started_before_error:
                self.alive = True
                self.ident = 1
            raise self.start_error
        self.alive = self.alive_after_start
        self.ident = 1 if self.alive else None

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        self.join_count += 1
        self.join_timeouts.append(timeout)
        if self.join_error is not None:
            raise self.join_error
        self.alive = self.alive_after_join


class MockServerFixtureLifecycle134Tests(TestCase):
    def patched_fixture(self, sock, server, thread, *, config_error=None,
                        server_error=None, thread_factory_error=None):
        stack = ExitStack()
        stack.enter_context(patch.object(mock_server, "create_mock_app", return_value=object()))
        stack.enter_context(patch.object(mock_server.socket, "socket", return_value=sock))
        stack.enter_context(patch.object(
            mock_server.uvicorn, "Config",
            side_effect=config_error if config_error is not None else lambda *args, **kwargs: object()))
        stack.enter_context(patch.object(
            mock_server.uvicorn, "Server",
            side_effect=server_error if server_error is not None else lambda *_args, **_kwargs: server))
        stack.enter_context(patch.object(
            mock_server.threading, "Thread",
            side_effect=thread_factory_error if thread_factory_error is not None
            else lambda *_args, **_kwargs: thread))
        return stack

    def test_bind_failure_closes_socket_and_preserves_primary(self):
        primary = OSError("synthetic bind failure")
        sock = FakeSocket(bind_error=primary)
        server, thread = FakeServer(), FakeThread()
        with self.patched_fixture(sock, server, thread):
            with self.assertRaisesRegex(OSError, "synthetic bind failure") as caught:
                with mock_server.fixture_server():
                    self.fail("fixture should not yield after bind failure")
        self.assertIs(caught.exception, primary)
        self.assertEqual(sock.close_count, 1)
        self.assertEqual(thread.start_count, 0)
        self.assertFalse(server.should_exit)

    def test_config_and_server_construction_failures_close_bound_socket(self):
        for failure_stage in ("config", "server"):
            with self.subTest(failure_stage=failure_stage):
                primary = RuntimeError("synthetic " + failure_stage + " failure")
                sock = FakeSocket()
                server, thread = FakeServer(), FakeThread()
                with self.patched_fixture(
                        sock, server, thread,
                        config_error=primary if failure_stage == "config" else None,
                        server_error=primary if failure_stage == "server" else None):
                    with self.assertRaisesRegex(RuntimeError, "synthetic .* failure") as caught:
                        with mock_server.fixture_server():
                            self.fail("fixture should not yield after construction failure")
                self.assertIs(caught.exception, primary)
                self.assertEqual(sock.close_count, 1)
                self.assertEqual(thread.start_count, 0)
                self.assertFalse(server.should_exit)

    def test_thread_creation_and_unstarted_start_failure_do_not_stop_or_join(self):
        creation_error = RuntimeError("synthetic thread construction failure")
        sock = FakeSocket()
        server, thread = FakeServer(), FakeThread()
        with self.patched_fixture(sock, server, thread, thread_factory_error=creation_error):
            with self.assertRaisesRegex(RuntimeError, "thread construction failure") as caught:
                with mock_server.fixture_server():
                    self.fail("fixture should not yield after thread construction failure")
        self.assertIs(caught.exception, creation_error)
        self.assertEqual(sock.close_count, 1)
        self.assertFalse(server.should_exit)
        self.assertEqual(thread.join_count, 0)

        start_error = RuntimeError("synthetic thread start failure")
        sock = FakeSocket()
        server, thread = FakeServer(), FakeThread(start_error=start_error)
        with self.patched_fixture(sock, server, thread):
            with self.assertRaisesRegex(RuntimeError, "thread start failure") as caught:
                with mock_server.fixture_server():
                    self.fail("fixture should not yield after thread start failure")
        self.assertIs(caught.exception, start_error)
        self.assertEqual(sock.close_count, 1)
        self.assertFalse(server.should_exit)
        self.assertEqual(thread.join_count, 0)

    def test_partial_thread_start_failure_stops_started_thread_once(self):
        primary = RuntimeError("synthetic partial start failure")
        sock = FakeSocket()
        server = FakeServer()
        thread = FakeThread(start_error=primary, started_before_error=True)
        with self.patched_fixture(sock, server, thread):
            with self.assertRaisesRegex(RuntimeError, "partial start failure") as caught:
                with mock_server.fixture_server():
                    self.fail("fixture should not yield after partial thread start failure")
        self.assertIs(caught.exception, primary)
        self.assertTrue(server.should_exit)
        self.assertEqual(thread.join_count, 1)
        self.assertEqual(thread.join_timeouts, [10])
        self.assertEqual(sock.close_count, 1)

    def test_readiness_failure_stops_joins_and_closes_started_resources(self):
        sock = FakeSocket()
        server = FakeServer(started=False)
        thread = FakeThread(alive_after_start=False)
        with self.patched_fixture(sock, server, thread):
            with self.assertRaisesRegex(RuntimeError, "Fixture server failed to start"):
                with mock_server.fixture_server():
                    self.fail("fixture should not yield before readiness")
        self.assertTrue(server.should_exit)
        self.assertEqual(thread.start_count, 1)
        self.assertEqual(thread.join_count, 1)
        self.assertEqual(thread.join_timeouts, [10])
        self.assertEqual(sock.close_count, 1)

    def test_readiness_deadline_stops_live_thread_and_closes_socket(self):
        sock = FakeSocket()
        server = FakeServer(started=False)
        thread = FakeThread(alive_after_start=True)
        with self.patched_fixture(sock, server, thread):
            with patch.object(mock_server.time, "monotonic", side_effect=[100.0, 111.0]):
                with self.assertRaisesRegex(
                        RuntimeError, "Fixture server failed to start") as caught:
                    with mock_server.fixture_server():
                        self.fail("fixture should not yield after readiness deadline")
        self.assertEqual(str(caught.exception), "Fixture server failed to start")
        self.assertTrue(server.should_exit)
        self.assertEqual(thread.start_count, 1)
        self.assertEqual(thread.join_count, 1)
        self.assertEqual(thread.join_timeouts, [10])
        self.assertEqual(sock.close_count, 1)

    def test_body_error_remains_primary_when_shutdown_steps_fail(self):
        primary = ValueError("synthetic body failure")
        sock = FakeSocket()
        server = FakeServer(exit_error=RuntimeError("synthetic stop failure"))
        thread = FakeThread(join_error=RuntimeError("synthetic join failure"))
        with self.patched_fixture(sock, server, thread):
            with self.assertRaisesRegex(ValueError, "synthetic body failure") as caught:
                with mock_server.fixture_server():
                    raise primary
        self.assertIs(caught.exception, primary)
        self.assertEqual(thread.join_count, 1)
        self.assertEqual(sock.close_count, 1)
        self.assertEqual(caught.exception.__notes__, [
            "Fixture server cleanup failed at: server_stop_signal, thread_join, thread_still_alive."])

    def test_partial_start_failure_remains_primary_and_notes_live_thread(self):
        primary = RuntimeError("synthetic partial start failure")
        sock = FakeSocket()
        server = FakeServer()
        thread = FakeThread(start_error=primary, started_before_error=True,
                            alive_after_join=True)
        with self.patched_fixture(sock, server, thread):
            with self.assertRaisesRegex(RuntimeError, "partial start failure") as caught:
                with mock_server.fixture_server():
                    self.fail("fixture should not yield after partial start failure")
        self.assertIs(caught.exception, primary)
        self.assertTrue(server.should_exit)
        self.assertEqual(thread.join_timeouts, [10])
        self.assertEqual(sock.close_count, 1)
        self.assertEqual(caught.exception.__notes__, [
            "Fixture server cleanup failed at: thread_still_alive."])

    def test_body_error_remains_primary_and_notes_still_live_thread(self):
        primary = ValueError("synthetic body failure")
        sock = FakeSocket()
        server = FakeServer()
        thread = FakeThread(alive_after_join=True)
        with self.patched_fixture(sock, server, thread):
            with self.assertRaisesRegex(ValueError, "synthetic body failure") as caught:
                with mock_server.fixture_server():
                    raise primary
        self.assertIs(caught.exception, primary)
        self.assertTrue(server.should_exit)
        self.assertEqual(thread.join_timeouts, [10])
        self.assertEqual(sock.close_count, 1)
        self.assertEqual(caught.exception.__notes__, [
            "Fixture server cleanup failed at: thread_still_alive."])

    def test_normal_exit_surfaces_still_live_thread_cleanup_failure(self):
        sock = FakeSocket()
        server = FakeServer()
        thread = FakeThread(alive_after_join=True)
        with self.patched_fixture(sock, server, thread):
            with self.assertRaisesRegex(RuntimeError, "Fixture server cleanup failed") as caught:
                with mock_server.fixture_server():
                    pass
        self.assertEqual(caught.exception.__notes__, [
            "Fixture server cleanup failed at: thread_still_alive."])
        self.assertEqual(sock.close_count, 1)

    def test_normal_context_exit_stops_joins_and_closes_once(self):
        sock = FakeSocket()
        server, thread = FakeServer(started=True), FakeThread()
        with self.patched_fixture(sock, server, thread):
            with mock_server.fixture_server() as origin:
                self.assertEqual(origin, "http://127.0.0.1:43210")
        self.assertTrue(server.should_exit)
        self.assertEqual(thread.join_count, 1)
        self.assertEqual(thread.join_timeouts, [10])
        self.assertEqual(sock.close_count, 1)
