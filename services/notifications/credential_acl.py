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


def warn_if_broad_windows_acl(descriptor: int, *, label: str) -> None:
    """Log one advisory if an open Windows credential file is not owner-private."""
    if not _WINDOWS:
        return
    try:
        import msvcrt

        verdict = file_handle_acl_verdict(msvcrt.get_osfhandle(descriptor))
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
        return
