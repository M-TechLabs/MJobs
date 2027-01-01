"""Bounded daemon worker calls for synchronous operations that may block.

The caller always returns within its monotonic timeout.  A worker stuck inside a
native syscall cannot be force-killed in-process, so abandoned work is tracked
by the caller and any late result is handed to an optional callback on the
worker thread. Ordinary jobs that expire before starting invoke that
callback with (None, BoundedCallTimeout). Callers must fail closed and not reuse
state that the late operation still owns.
"""
from __future__ import annotations

from collections import deque
import math
import os
import signal
import threading
from weakref import WeakSet


_pools = WeakSet()


def _reset_child_pools():
    # RQ forks after the dispatcher has already warmed the database pool.
    # Never take a lock that could be held by a vanished parent thread.
    for pool in _pools:
        pool._reset_after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_child_pools)


def _block_worker_sigalrm():
    """Keep RQ's process-directed SIGALRM on the caller's main thread.

    POSIX can deliver a process-directed signal to any thread that does not
    block it. RQ's bounded hard-timeout monitor depends on SIGALRM reaching the
    main thread (or remaining pending there while the main thread blocks it), so
    persistent daemon pool threads must not become an alternate SIGALRM target.
    Only SIGALRM is added to the worker's inherited mask; all unrelated signal
    masks and dispositions stay untouched.
    """
    pthread_sigmask = getattr(signal, "pthread_sigmask", None)
    sigalrm = getattr(signal, "SIGALRM", None)
    if pthread_sigmask is None or sigalrm is None:
        return
    pthread_sigmask(signal.SIG_BLOCK, {sigalrm})


class BoundedCallTimeout(TimeoutError):
    """The bounded synchronous call did not finish inside its deadline."""


class _Job:
    __slots__ = ("fn", "on_late", "done", "lock", "abandoned", "result", "error", "run_if_abandoned")

    def __init__(self, fn, on_late, run_if_abandoned, completion):
        self.fn = fn
        self.on_late = on_late
        self.run_if_abandoned = run_if_abandoned
        self.done = threading.Event() if completion is None else completion
        self.lock = threading.Lock()
        self.abandoned = False
        self.result = None
        self.error = None


class BoundedCallPool:
    """Small daemon pool with caller-side deadlines and late-result cleanup."""

    def __init__(self, name, *, max_workers=32):
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("Bounded worker limit must be a positive integer")
        self._name = name
        self._max_workers = max_workers
        self._reset_after_fork()
        _pools.add(self)

    def _reset_after_fork(self):
        """Start empty without replaying the parent's queued operations."""
        self._condition = threading.Condition()
        self._jobs = deque()
        self._idle = 0
        self._workers = 0

    def run(self, fn, timeout, *, on_late=None, on_timeout=None, run_if_abandoned=False,
            completion=None):
        """Allow an Event-compatible completion to enforce earlier, changing deadlines.

        A completion with try_set() can reject publication at its deadline.
        Use run_if_abandoned only for mandatory cleanup of owned resources.
        """
        if not callable(fn):
            raise TypeError("Bounded call target must be callable")
        if on_timeout is not None and not callable(on_timeout):
            raise TypeError("Bounded timeout callback must be callable")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout < 0):
            raise ValueError("Bounded call timeout must be finite and non-negative")
        if timeout == 0:
            raise BoundedCallTimeout("BOUNDED_CALL_TIMEOUT")
        job = _Job(fn, on_late, run_if_abandoned, completion)
        with self._condition:
            self._jobs.append(job)
            if len(self._jobs) > self._idle and self._workers < self._max_workers:
                self._workers += 1
                worker = threading.Thread(
                    target=self._worker_loop,
                    name=f"{self._name}-{self._workers}",
                    daemon=True,
                )
                worker.start()
            self._condition.notify()
        def abandon():
            with job.lock:
                if job.done.is_set():
                    return False
                job.abandoned = True
            if on_timeout is not None:
                try:
                    on_timeout()
                except BaseException:
                    pass
            return True

        try:
            completed = job.done.wait(timeout)
        except BaseException:
            if completion is not None:
                # The completion owner can be waiting for abandonment after
                # its dynamic deadline. Release it even if the caller exits.
                abandon()
            raise
        if not completed and abandon():
            fn = on_late = on_timeout = job = None
            raise BoundedCallTimeout("BOUNDED_CALL_TIMEOUT")
        result = job.result
        error = job.error
        fn = on_late = on_timeout = job = None
        if error is not None:
            try:
                raise error
            finally:
                error = None
        return result

    def _worker_loop(self):
        _block_worker_sigalrm()
        while True:
            with self._condition:
                while not self._jobs:
                    self._idle += 1
                    try:
                        self._condition.wait()
                    finally:
                        self._idle -= 1
                job = self._jobs.popleft()
            try:
                self._execute(job)
            finally:
                # A completed job can carry a raw DBAPI cursor or connection.
                # Drop it before the worker waits so idle workers never retain
                # result resources (including Windows SQLite file handles).
                job = None

    @staticmethod
    def _execute(job):
        result = None
        failure = None
        try:
            with job.lock:
                skipped = job.abandoned and not job.run_if_abandoned
            if skipped:
                # Never start expired work (especially a commit), but release
                # resources already owned by the caller when it queued the job.
                failure = BoundedCallTimeout("BOUNDED_CALL_TIMEOUT")
            else:
                try:
                    result = job.fn()
                except BaseException as error:  # propagate control signals unchanged
                    result = None
                    failure = error
            with job.lock:
                late = job.abandoned
                if not late:
                    job.result = result
                    job.error = failure
                    try_set = getattr(job.done, "try_set", None)
                    if try_set is None:
                        job.done.set()
                    elif not try_set():
                        # The waiter still owns the timeout callback. Keep
                        # the result available only to late cleanup.
                        job.result = None
                        job.error = None
                        late = True
            if late and job.on_late is not None:
                try:
                    job.on_late(result, failure)
                except BaseException:
                    pass
        finally:
            # Clear frame locals retained by exception tracebacks so a failed
            # or late job cannot pin resources while the worker waits.
            result = None
            failure = None
            job = None
