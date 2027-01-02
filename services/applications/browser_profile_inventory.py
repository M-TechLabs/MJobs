"""Closed metadata-only inventory for the pinned headless Chromium layout."""
from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterator
from pathlib import Path

_SUBPROFILE = re.compile(
    r"(?:Default|Profile [1-9][0-9]{0,8}|Guest Profile|System Profile)",
    re.IGNORECASE | re.ASCII,
)
_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_LEVEL_FILE = re.compile(r"(?:MANIFEST-[0-9]{6}|[0-9]{6}\.(?:log|ldb))")


def _sqlite(*names: str) -> set[str]:
    return {name + suffix for name in names for suffix in ("", "-journal", "-wal", "-shm")}


# Each edge consumes exactly one component. No generic recursive directory,
# extension wildcard, or origin-derived filename is accepted.
_DIRECTORIES = {
    "profile": {
        "Network": "network", "Cache": "cache", "Shared Dictionary": "dictionary",
        "Code Cache": "code", "GPUCache": "block", "DawnGraphiteCache": "block",
        "DawnWebGPUCache": "block", "Local Storage": "local", "Session Storage": "level",
        "shared_proto_db": "proto", "PersistentOriginTrials": "level", "blob_storage": "blob",
    },
    "cache": {"Cache_Data": "block", "No_Vary_Search": "vary"},
    "dictionary": {"cache": "simple"},
    "code": {"js": "simple", "wasm": "simple"},
    "simple": {"index-dir": "index"},
    "local": {"leveldb": "level"},
    "proto": {"metadata": "level"},
}
_FILES = {
    "root": {"mjobs-profile-metadata.json"},
    "profile": _sqlite("Cookies", "Login Data", "Login Data For Account", "Web Data",
                       "History", "DIPS", "declarative_performance_observer.db"),
    "network": _sqlite("Cookies") | {"NetworkDataMigrated"},
    "block": {"index", "data_0", "data_1", "data_2", "data_3"},
    "vary": {"journal.baj", "snapshot.baf"},
    "dictionary": _sqlite("db"),
    "simple": {"index"},
    "index": {"the-real-index"},
    "level": {"LOCK", "LOG", "LOG.old", "CURRENT"},
}


def _classify(parent: str, name: str) -> str:
    # The metadata writer rechecks admission with its private mkstemp file in place.
    if parent == "root" and re.fullmatch(r"\.mjobs-profile-metadata-[a-z0-9_]{8}\.tmp", name):
        return "file"
    if parent == "root" and _SUBPROFILE.fullmatch(name):
        return "profile"
    if parent == "blob" and _UUID.fullmatch(name):
        return "empty"
    directory = _DIRECTORIES.get(parent, {}).get(name)
    if directory:
        return directory
    if parent == "proto":
        parent = "level"
    if name in _FILES.get(parent, ()) or (parent == "level" and _LEVEL_FILE.fullmatch(name)):
        return "file"
    raise OSError()


def check_type(info: os.stat_result, *, directory: bool) -> None:
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError()
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise OSError()
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError()


def inventory(path: Path, kind: str, *,
              control_files: tuple[str, ...] = (),
              selected: str | None = None) -> Iterator[tuple[Path, os.stat_result, bool]]:
    """Yield a directory for privacy checks before opening it for enumeration."""
    with os.scandir(path) as entries:
        for entry in entries:
            if entry.name in control_files or (
                kind == "profile" and path.name == "Default" and entry.name == "chrome_debug.log"
            ):
                child = "file"
            elif entry.name == selected:
                child = "root"
            else:
                child = _classify(kind, entry.name)
            target = Path(entry.path)
            info = target.lstat()
            directory = child != "file"
            check_type(info, directory=directory)
            yield target, info, directory
            if directory:
                yield from inventory(target, child)


def attribution_objects(profile: Path) -> tuple[Path, ...]:
    """Validate descendants before Windows propagates an inherited DACL change."""
    objects = []
    for name in ("Network", "Cache", "Shared Dictionary"):
        path = profile / "Default" / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        check_type(info, directory=True)
        objects.append(path)
        for target, _, _ in inventory(path, _DIRECTORIES["profile"][name]):
            if name == "Network":
                objects.append(target)
    return tuple(objects)
