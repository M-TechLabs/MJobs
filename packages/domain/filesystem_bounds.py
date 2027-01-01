"""Bounded synchronous filesystem calls for MJ-REQ-004.

Local document, OCR, upload and export paths perform synchronous OS/filesystem
work that can block on a stalled disk, filter driver or network share.  These
helpers run the blocking callable in a shared daemon worker with a finite
monotonic deadline and a fixed, safe timeout classification.

The caller always returns within its deadline.  A filesystem syscall blocked in
a native call may continue in the background; callers can pass ``on_late`` to
remove any artifact the abandoned operation eventually produces.
"""
from __future__ import annotations

import math
import time

from packages.domain.sync_bounds import BoundedCallPool, BoundedCallTimeout

DEFAULT_FILESYSTEM_TIMEOUT_SECONDS = 2.0
DEFAULT_FILESYSTEM_CLEANUP_TIMEOUT_SECONDS = 0.25
_FILESYSTEM_POOL = BoundedCallPool("mjobs-filesystem-bounds", max_workers=32)


class FilesystemOperationTimeout(TimeoutError):
    """A bounded synchronous filesystem operation exceeded its limit."""

    def __init__(self, code="FILESYSTEM_TIMEOUT"):
        self.code = code
        super().__init__(code)


def bounded_filesystem_call(fn, *, timeout=None, deadline=None, on_late=None,
                            timeout_code="FILESYSTEM_TIMEOUT"):
    """Run ``fn`` in the bounded filesystem worker and fail closed on timeout."""
    if not callable(fn):
        raise TypeError("Bounded filesystem target must be callable")
    limit = DEFAULT_FILESYSTEM_TIMEOUT_SECONDS if timeout is None else timeout
    if deadline is not None:
        limit = min(limit, deadline - time.monotonic())
    if (isinstance(limit, bool) or not isinstance(limit, (int, float))
            or not math.isfinite(limit) or limit <= 0):
        raise FilesystemOperationTimeout(timeout_code)
    try:
        return _FILESYSTEM_POOL.run(fn, limit, on_late=on_late)
    except BoundedCallTimeout:
        raise FilesystemOperationTimeout(timeout_code) from None


def bounded_filesystem_cleanup(fn, *, timeout=None, on_late=None):
    """Best-effort bounded cleanup; an abandoned worker stays tracked daemon."""
    if not callable(fn):
        raise TypeError("Bounded filesystem cleanup target must be callable")
    limit = (DEFAULT_FILESYSTEM_CLEANUP_TIMEOUT_SECONDS
             if timeout is None else timeout)
    if (isinstance(limit, bool) or not isinstance(limit, (int, float))
            or not math.isfinite(limit) or limit <= 0):
        return
    try:
        _FILESYSTEM_POOL.run(fn, limit, on_late=on_late, run_if_abandoned=True)
    except BoundedCallTimeout:
        return
