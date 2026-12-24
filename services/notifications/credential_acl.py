"""Restrict Windows notification credential files to the running user account.

Before the credential bytes are read, an open Windows credential file handle is
given a protected DACL that grants access only to the current token user. A
failure logs one fixed warning naming only the credential role (never a path,
principal or secret) and refuses the credential. Non-Windows platforms do
nothing here: their existing POSIX mode checks remain unchanged.
"""
from __future__ import annotations

import logging
import os

from services.documents import private_storage

_LOGGER = logging.getLogger(__name__)
_WINDOWS = os.name == "nt"


class CredentialFileACLError(RuntimeError):
    """Fixed, value-free error when a Windows credential file ACL cannot be set."""


def restrict_windows_credential_file(descriptor: int, *, label: str) -> None:
    """Restrict an open Windows credential file to the current token user.

    On Windows the already-open file is given a protected owner-only DACL; if
    that cannot be done the credential is not read. Non-Windows callers are a
    no-op and keep the existing POSIX permission behavior.
    """
    if not _WINDOWS:
        return
    try:
        private_storage.restrict_file_descriptor_to_current_user(descriptor)
    except Exception:
        _LOGGER.warning(
            "NOTIFICATION_CREDENTIAL_ACL_FAILED label=%s: the Windows permissions "
            "could not be restricted to the current user account; the credential "
            "was not read.",
            label,
        )
        raise CredentialFileACLError(
            "NOTIFICATION_CREDENTIAL_ACL_FAILED: the Windows permissions for the "
            "credential file could not be restricted to the current user account"
        ) from None
