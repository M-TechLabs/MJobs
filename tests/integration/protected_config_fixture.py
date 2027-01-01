"""Disposable protected-config roots with trusted Windows ancestor DACLs."""
from __future__ import annotations

import os
import shutil
import tempfile
import uuid
from pathlib import Path

from services.documents.private_storage import create_private_directory


def private_temp_candidates() -> tuple[Path, ...]:
    """Return candidate bases in deterministic priority order.

    On Windows, the inherited Temp tree can contain non-trusted modify ACEs on
    ancestors, so the normal temp location is tried first and ProgramData is
    the standard fallback. Existing ancestor ACLs are never changed.
    """
    values = [tempfile.gettempdir()]
    if os.name == "nt":
        program_data = os.environ.get("ProgramData")
        if not program_data:
            program_data = os.path.join(os.environ.get("SystemDrive", "C:"), "ProgramData")
        values.append(program_data)
    unique: list[Path] = []
    for value in values:
        path = Path(value)
        if path not in unique:
            unique.append(path)
    return tuple(unique)


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _remove_owned_tree(path: Path) -> None:
    if path.exists() and not _is_link(path):
        shutil.rmtree(path)


class ProtectedConfigTemporaryDirectory:
    """Create a private subtree accepted by require_private_parent().

    The leaf is created once with an explicit protected DACL on Windows (or
    0700 mode on POSIX). Existing paths are never repaired or changed. If the
    first candidate is rejected by the real product ancestor check, the probe
    is removed and the next standard candidate is tried. If none passes, the
    fixture raises instead of skipping or weakening product verification.
    """

    def __init__(self, *, prefix: str = "mjobs-protected-config-"):
        if not isinstance(prefix, str) or not prefix:
            raise ValueError("prefix must be a non-empty string")
        self._basename = f"{prefix}{uuid.uuid4().hex}"
        self._base: Path | None = None
        self.path: Path | None = None
        from cli.migration_precondition import require_private_parent

        last_error = None
        for base in private_temp_candidates():
            if not base.is_dir() or _is_link(base):
                continue
            path = base / self._basename
            try:
                create_private_directory(path, create_only=True)
            except (OSError, ValueError) as error:
                last_error = error
                continue
            try:
                require_private_parent(path)
            except (OSError, ValueError) as error:
                last_error = error
                _remove_owned_tree(path)
                continue
            self._base = base
            self.path = path
            self.name = str(path)
            return
        raise RuntimeError(
            "No secure private temporary subtree with trusted ancestors is available"
        ) from last_error

    def cleanup(self) -> None:
        path = self.path
        if (path is None or self._base is None
                or path.parent.resolve() != self._base.resolve()
                or path.name != self._basename or _is_link(path) or _is_link(self._base)):
            raise RuntimeError("protected-config fixture cleanup refused")
        if path.exists():
            shutil.rmtree(path)
