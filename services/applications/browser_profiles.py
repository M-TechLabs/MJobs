"""Named, application-isolated browser profiles with restart-stable selection.

Only a short nonsecret label is configurable. Callers cannot select a host path,
reuse another application's cookies, or change an existing application's profile
by changing the process environment. Legacy sessions retain their original path.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat

from services.applications.browser_profile_acl import (
    BrowserProfileACLError, begin_session, recover_pending_restore, session_blocked,
)
from services.documents.private_storage import (
    PrivateStorageError,
    create_private_directory,
    require_private_directory,
    require_private_file_path,
)


_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
_SELECTION = "browser-profile-selection.json"
_COOKIE_DATABASES = (
    # Playwright passes this selected directory as Chromium's user-data-dir;
    # Chromium's default profile is Default. The first path is current, the
    # second is the legacy pre-Network layout. MJobs default and named legacy
    # selections each pass their selected directory as the same user-data-dir.
    # No --profile-directory is supplied; Chromium may retain another internal
    # last-used profile, so existing sibling Chromium profile directories
    # (see _CHROMIUM_SUBPROFILE) receive the same admission checks.
    ("Default", "Network", "Cookies"),
    ("Default", "Cookies"),
)
# Chromium's other per-profile directory names inside one user-data-dir.
_CHROMIUM_SUBPROFILE = re.compile(
    r"(?:profile [1-9][0-9]{0,8}|guest profile|system profile)\Z", re.IGNORECASE)
_COOKIE_DATABASE_SUFFIXES = ("", "-journal", "-shm", "-wal")
# Other SQLite stores that sit directly in a Chromium profile directory and hold
# stored passwords, autofill contact details/addresses and browsing history.
_PROFILE_PRIVATE_DATABASES = ("Login Data", "Login Data For Account", "Web Data", "History")
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
             *(f"lpt{i}" for i in range(1, 10))}


class BrowserProfileUnsafe(ValueError):
    """A value-free refusal to use a browser profile with unsafe storage."""

    code = "BROWSER_PROFILE_UNSAFE"

    def __init__(self):
        super().__init__(self.code)


def validate_browser_profile_name(value: object) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value) or value in _RESERVED:
        raise ValueError("MJOBS_BROWSER_PROFILE_INVALID")
    return value


def configured_browser_profile() -> str:
    return validate_browser_profile_name(os.environ.get("MJOBS_BROWSER_PROFILE", "default"))


def _unalias(path: Path) -> None:
    # Check lexical components before resolving, including Windows junctions.
    absolute = path.absolute()
    for candidate in (absolute, *absolute.parents):
        if (candidate.is_symlink()
                or (hasattr(candidate, "is_junction") and candidate.is_junction())):
            raise BrowserProfileUnsafe() from None


def _read_selection(path: Path) -> str:
    _unalias(path)
    try:
        # Reject special files both before and after open. NONBLOCK prevents a
        # raced FIFO from wedging a worker; NOFOLLOW also protects the leaf.
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError()
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 256:
                raise ValueError()
            raw = stream.read(257)
        if len(raw) > 256:
            raise ValueError()
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError()
                result[key] = value
            return result
        value = json.loads(raw, object_pairs_hook=unique)
        if (not isinstance(value, dict) or set(value) != {"schema_version", "name"}
                or type(value["schema_version"]) is not int or value["schema_version"] != 1):
            raise ValueError()
        return validate_browser_profile_name(value["name"])
    except (OSError, ValueError, TypeError, UnicodeError):
        raise ValueError("BROWSER_PROFILE_SELECTION_INVALID") from None


def _profile_directory(path: Path, *, initialize: bool = False) -> bool:
    """Admit only real, private session directories; never chmod old state."""
    _unalias(path)
    if initialize:
        # Create each session-bearing level explicitly. With parents=True, only
        # the final named child would receive this mode.
        if os.name == "nt":
            try:
                create_private_directory(path)
            except PrivateStorageError:
                raise BrowserProfileUnsafe() from None
        else:
            path.mkdir(mode=0o700, exist_ok=True)
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        if initialize:
            raise BrowserProfileUnsafe() from None
        return False
    if (not stat.S_ISDIR(metadata.st_mode)
            or (os.name == "posix" and stat.S_IMODE(metadata.st_mode) & 0o077)):
        raise BrowserProfileUnsafe() from None
    _unalias(path)
    if os.name == "nt":
        try:
            require_private_directory(path)
        except PrivateStorageError:
            raise BrowserProfileUnsafe() from None
    return True


def _chromium_profile_names(path: Path) -> tuple[str, ...]:
    """Default plus every existing sibling Chromium profile directory name.

    Names come from a closed pattern, so an unrelated user-controlled directory
    is never opened. Each entry is later checked for aliases before any I/O.
    """
    names = set()
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if _CHROMIUM_SUBPROFILE.fullmatch(entry.name):
                    names.add(entry.name)
    except FileNotFoundError:
        pass
    return ("Default", *sorted(names, key=str.casefold))


def _check_cookie_database_acls(path: Path) -> None:
    """Refuse existing Windows Chromium cookie databases with broad ACLs."""
    if os.name != "nt":
        return
    for profile_name in _chromium_profile_names(path):
        # If a Chromium profile directory already exists, it controls creation
        # and replacement of the cookie store even before its DB exists.
        for parts in ((profile_name,), (profile_name, "Network")):
            directory = path.joinpath(*parts)
            _unalias(directory)
            try:
                directory.lstat()
            except FileNotFoundError:
                continue
            _profile_directory(directory)
        databases = [path.joinpath(profile_name, *layout[1:]) for layout in _COOKIE_DATABASES]
        databases += [path.joinpath(profile_name, name) for name in _PROFILE_PRIVATE_DATABASES]
        for database in databases:
            for suffix in _COOKIE_DATABASE_SUFFIXES:
                candidate = database.with_name(database.name + suffix)
                _unalias(candidate)
                try:
                    metadata = candidate.lstat()
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(metadata.st_mode):
                    raise BrowserProfileUnsafe() from None
                try:
                    require_private_file_path(candidate, expected_root=path)
                except PrivateStorageError:
                    raise BrowserProfileUnsafe() from None
                _unalias(candidate)


def browser_profile_path(application_root: Path, *, initialize: bool = False) -> Path:
    """Resolve a pinned selection; initialize only before an authorized launch.

    The exclusive small manifest never contains credentials. A malformed or
    partial manifest fails closed; it is never replaced with a different session
    selection. Every cookie directory remains below the backup exclusion root.
    Existing session directories require private POSIX modes or a current
    Windows ACL check on each exact directory handle; mode bits alone do not
    establish Windows isolation. Initialization creates Windows profile
    directories with a private DACL. Read-only lookup never creates missing
    state.
    """
    try:
        root = Path(application_root).absolute()
        selection = root / _SELECTION
        profile_root = root / "browser-profile"
        for path in (root, selection):
            _unalias(path)
        existing_profile = _profile_directory(profile_root)
        if selection.exists():
            name = _read_selection(selection)
        elif initialize:
            # An existing unlabelled session predates selection support.
            name = "default" if existing_profile else configured_browser_profile()
            root.mkdir(parents=True, exist_ok=True)
            try:
                descriptor = os.open(selection, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                name = _read_selection(selection)
            else:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    json.dump({"schema_version": 1, "name": name}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
        else:
            name = "default"
        profile = profile_root if name == "default" else profile_root / name
        _profile_directory(profile_root, initialize=initialize)
        if profile != profile_root:
            _profile_directory(profile, initialize=initialize)
        if initialize and session_blocked(profile_root):
            # Another owned session holds the lock, or a previous browser exit was
            # not attributed. Launch admission stays closed until that clears.
            # Read-only lookups are not refused here. On Windows the cookie-store
            # ACL check below can still refuse them while a browser is live.
            raise BrowserProfileUnsafe()
        if os.name == "nt" and initialize:
            # Chromium creates these known cookie directories before writing its
            # database. Provision them inside the proven-owned selected profile
            # with the app's private DACL so Chromium-created grants cannot make
            # a newly launched session fail readmission. _profile_directory
            # refuses existing unsafe/reparse state without repairing it, and
            # read-only lookup remains strictly no-create.
            default_profile = profile / "Default"
            _profile_directory(default_profile, initialize=True)
            _profile_directory(default_profile / "Network", initialize=True)
        _check_cookie_database_acls(profile)
        return profile
    except OSError:
        # OS errors can contain private local paths. Consumers already handle
        # the fixed unsafe-profile refusal; preserve that public boundary.
        raise BrowserProfileUnsafe() from None


def begin_owned_browser_session(profile: Path, *, store=None):
    """Start the attribution session for a profile this process is about to launch.

    The profile must be the one the reuse gate resolves for its application root,
    so a caller cannot pass a path outside the owned profile root. The lock and
    baseline are taken here, before launch. The caller must call ``end`` or
    ``abandon`` on the returned session.
    """
    candidate = Path(profile).absolute()
    for profile_root in (candidate, candidate.parent):
        if profile_root.name != "browser-profile":
            continue
        root = profile_root.parent
        expected = browser_profile_path(root)
        if os.path.normcase(str(expected.absolute())) == os.path.normcase(str(candidate)):
            try:
                return begin_session(profile_root, candidate, store=store)
            except BrowserProfileACLError:
                raise BrowserProfileUnsafe() from None
    raise BrowserProfileUnsafe()


def recover_browser_profile(application_root: Path) -> bool:
    """Operator recovery for an unresolved profile. Returns True only when the
    profile was verified clean against its recorded baseline and cleared.

    Confirm first that no Chromium process is using the profile. Otherwise the
    result may describe a moving target. Command line:
    ``python -m services.applications.browser_profile_acl <application-root>``.
    """
    return recover_pending_restore(Path(application_root).absolute() / "browser-profile")
