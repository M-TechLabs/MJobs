"""Warn-only Windows DACL advisory for notification credential files.

The credential is still read exactly as before; this module never refuses, never
changes an ACL, and never logs a secret, a path, or an ACL principal. Non-Windows
platforms do nothing. Each file identity is reported at most once per process.
"""
from __future__ import annotations

import logging
import os
import threading

from services.documents.private_storage import file_handle_acl_verdict

_LOGGER = logging.getLogger(__name__)
_WINDOWS = os.name == "nt"
_REPORTED: set[tuple[int, int]] = set()
_LOCK = threading.Lock()


def _native_handle(descriptor: int):
    """Return the Win32 handle for a CRT descriptor; imports msvcrt only on Windows."""
    import msvcrt

    return msvcrt.get_osfhandle(descriptor)


def warn_if_broad_windows_acl(descriptor: int, *, label: str) -> None:
    """Log one advisory if an open Windows credential file is not owner-private.

    A broad verdict logs a warning. An unknown verdict, or a failure to run the
    check at all, logs only a debug record with no detail.
    """
    if not _WINDOWS:
        return
    try:
        verdict = file_handle_acl_verdict(_native_handle(descriptor))
        if verdict == "unknown":
            _LOGGER.debug("NOTIFICATION_CREDENTIAL_ACL_UNCHECKED label=%s", label)
            return
        if verdict != "broad":
            return
        info = os.fstat(descriptor)
        key = (info.st_dev, info.st_ino)
        with _LOCK:
            if key in _REPORTED:
                return
            _REPORTED.add(key)
        _LOGGER.warning(
            "NOTIFICATION_CREDENTIAL_ACL_BROAD label=%s: the Windows permissions "
            "(including inherited grants) are broader than owner-only; the file is "
            "still used. Restrict it to your account, SYSTEM and Administrators.",
            label,
        )
    except Exception:
        # The advisory must never change credential handling or leak detail.
        _LOGGER.debug("NOTIFICATION_CREDENTIAL_ACL_UNCHECKED label=%s", label)
        return
