"""Serialize RQ work-horse forks with the worker's dispatcher DB transactions."""
from contextlib import contextmanager
import threading
import unittest
from unittest.mock import Mock, patch

from workers import dispatch
from workers import main as worker_main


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
