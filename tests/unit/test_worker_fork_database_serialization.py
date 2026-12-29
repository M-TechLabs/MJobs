"""Serialize RQ work-horse forks with the worker's dispatcher DB transactions."""
from contextlib import contextmanager
import os
import signal
import subprocess
import sys
import textwrap
import threading
import unittest
from unittest.mock import Mock, patch

from packages.domain.sync_bounds import BoundedCallPool
from workers import dispatch
from workers import main as worker_main


_POSIX_SIGNAL_MASK = all(
    hasattr(signal, name)
    for name in ("pthread_sigmask", "SIGALRM", "setitimer", "ITIMER_REAL")
)
_POSIX_EXACT_MASK_PROBE = _POSIX_SIGNAL_MASK and all(
    hasattr(signal, name) for name in ("SIGUSR1", "SIGUSR2", "valid_signals")
)


class ForkedBoundedWorkerTests(unittest.TestCase):
    def test_child_discards_parent_work_and_replaces_stale_synchronization(self):
        pool = BoundedCallPool("child-reset", max_workers=1)
        inherited = pool._condition
        # No parent worker survives a fork, even if its counters and queue do.
        pool._workers = pool._idle = 1
        pool._jobs.append(object())
        pool._reset_after_fork()
        self.assertIsNot(pool._condition, inherited)
        self.assertEqual((pool._workers, pool._idle, len(pool._jobs)), (0, 0, 0))
        self.assertEqual(pool.run(lambda: "child", 2), "child")

    @unittest.skipUnless(hasattr(os, "fork"), "Requires POSIX fork")
    def test_real_fork_after_pool_warmup_services_both_processes(self):
        # Isolate the fork from pytest's threads, plugins and database state.
        program = textwrap.dedent("""
            import os, signal
            from packages.domain.sync_bounds import BoundedCallPool

            pool = BoundedCallPool("fork-test", max_workers=1)
            assert pool.run(os.getpid, 2) == os.getpid()
            pid = os.fork()
            if pid == 0:
                signal.alarm(5)
                os._exit(0 if pool.run(os.getpid, 2) == os.getpid() else 1)
            assert os.waitpid(pid, 0)[1] == 0
            assert pool.run(os.getpid, 2) == os.getpid()
        """)
        subprocess.run([sys.executable, "-c", program], check=True, timeout=15)

    @unittest.skipUnless(_POSIX_SIGNAL_MASK, "Requires POSIX SIGALRM signal masks")
    def test_forked_pool_worker_cannot_steal_main_thread_blocked_sigalrm(self):
        program = textwrap.dedent("""
            import os, signal, sys, threading, time
            from packages.domain.sync_bounds import BoundedCallPool

            class Fired(Exception):
                pass

            def handler(signum, frame):
                raise Fired()

            signal.signal(signal.SIGALRM, handler)
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
            pool = BoundedCallPool("fork-signal-test", max_workers=1)
            assert pool.run(lambda: "parent", 2) == "parent"
            pid = os.fork()
            if pid == 0:
                try:
                    # A forked horse starts its pool empty; its first database
                    # call creates a persistent worker thread in the child.
                    inherited = set(signal.pthread_sigmask(signal.SIG_BLOCK, set()))

                    def child_job():
                        observed = set(signal.pthread_sigmask(signal.SIG_BLOCK, set()))
                        assert observed == inherited | {signal.SIGALRM}, (
                            sorted(int(s) for s in observed),
                            sorted(int(s) for s in inherited))
                        return "child"

                    assert pool.run(child_job, 2) == "child"
                    assert any(t.name.startswith("fork-signal-test-")
                               for t in threading.enumerate())
                    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
                    signal.setitimer(signal.ITIMER_REAL, 0.25)
                    deadline = time.monotonic() + 0.75
                    try:
                        while time.monotonic() < deadline:
                            time.sleep(0.02)
                    except Fired:
                        os._exit(1)
                    finally:
                        signal.setitimer(signal.ITIMER_REAL, 0)
                    try:
                        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
                        time.sleep(0.05)
                    except Fired:
                        os._exit(0)
                    os._exit(2)
                except BaseException:
                    os._exit(3)
            _, status = os.waitpid(pid, 0)
            assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status
        """)
        subprocess.run([sys.executable, "-c", program], check=True, timeout=15)

    @unittest.skipUnless(_POSIX_EXACT_MASK_PROBE,
                         "Requires POSIX SIGALRM/SIGUSR1/SIGUSR2 signal masks")
    def test_pool_worker_blocks_only_sigalrm_and_preserves_exact_mask(self):
        program = textwrap.dedent("""
            import signal
            from packages.domain.sync_bounds import BoundedCallPool

            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM, signal.SIGUSR2})
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
            creator_mask = set(signal.pthread_sigmask(signal.SIG_BLOCK, set()))

            def observed_mask():
                return set(signal.pthread_sigmask(signal.SIG_BLOCK, set()))

            pool = BoundedCallPool("exact-mask-test", max_workers=1)
            worker_mask = pool.run(observed_mask, 2)
            expected = creator_mask | {signal.SIGALRM}
            assert worker_mask == expected, (
                sorted(int(s) for s in worker_mask),
                sorted(int(s) for s in expected))
            assert signal.SIGALRM in worker_mask
            assert signal.SIGUSR1 in worker_mask
            assert signal.SIGUSR2 not in worker_mask
            for number in signal.valid_signals():
                if number in {signal.SIGKILL, signal.SIGSTOP}:
                    continue
                if number == signal.SIGALRM:
                    assert number in worker_mask
                else:
                    assert (number in worker_mask) == (number in creator_mask), number
            assert pool.run(observed_mask, 2) == expected
        """)
        subprocess.run([sys.executable, "-c", program], check=True, timeout=15)


class DispatcherDatabaseLockTests(unittest.TestCase):
    def test_dispatch_pending_holds_database_lock_for_recovery_and_enqueue_transaction(self):
        lock = dispatch.DISPATCH_DATABASE_LOCK
        state = {"recovered": False, "transaction": False}

        def check_recovery(_store):
            self.assertFalse(lock.acquire(blocking=False), "recovery ran without database lock")
            state["recovered"] = True

        @contextmanager
        def begin():
            self.assertFalse(lock.acquire(blocking=False), "transaction ran without database lock")
            state["transaction"] = True
            yield Mock()

        store = Mock()
        store.engine.begin = begin
        with patch.object(dispatch, "recover_expired", side_effect=check_recovery), \
                patch.object(dispatch, "_pending_operations", return_value=[]), \
                patch.object(dispatch.Redis, "from_url", return_value=Mock()):
            result = dispatch.dispatch_pending(store, "redis://unused/0")

        self.assertEqual(result, {"status": "DISPATCHED", "count": 0})
        self.assertEqual(state, {"recovered": True, "transaction": True})
        self.assertTrue(lock.acquire(blocking=False), "database lock was not released")
        lock.release()

    def test_work_horse_fork_waits_for_database_transaction(self):
        lock = threading.Lock()
        attempting = threading.Event()
        entered = threading.Event()
        results = []

        class Worker:
            def fork_work_horse(self, job, queue):
                entered.set()
                return ("forked", job, queue)

        worker = Worker()
        worker_main._serialize_work_horse_fork(worker, lock)
        self.assertTrue(lock.acquire(blocking=False))

        def fork():
            attempting.set()
            results.append(worker.fork_work_horse("job", "queue"))

        thread = threading.Thread(target=fork)
        thread.start()
        self.assertTrue(attempting.wait(1))
        self.assertFalse(entered.wait(0.05), "fork ran during a dispatcher transaction")
        lock.release()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertTrue(entered.is_set())
        self.assertEqual(results, [("forked", "job", "queue")])


if __name__ == "__main__":
    unittest.main()
