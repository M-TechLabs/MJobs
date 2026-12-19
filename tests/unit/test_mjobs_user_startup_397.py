"""Synthetic-sandbox tests for the per-user MJobs startup opt-in (MJ-REF-027 / issue 397).

Every child process, including the bad-root probes, is routed through _spawn(), which asserts
containment before the process starts: an isolated APPDATA, LOCALAPPDATA, USERPROFILE and TEMP
inside the pytest sandbox, an explicit synthetic StartupRoot, and an explicit synthetic StateRoot.
No real Startup folder, registry key, scheduled task, service, ACL, or launcher process is touched.
Crash states are written by hand as exact on-disk records, so recovery is tested deterministically.
Runtime remains NOT_RUN until an independent review admits a guarded synthetic run.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import uuid
from pathlib import Path, PureWindowsPath

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "Set-MJobsUserStartup.ps1"
ENTRY = "MJobs-Mission-Control-Startup.cmd"
MARKER = "MJOBS-USER-STARTUP-397"
RECORD_RE = re.compile(r"^ownership-\d{10}\.json$")
TOMB_RE = re.compile(r"^\.[0-9a-fA-F]{32}\.owned-tomb$")
TEMP_RE = re.compile(r"^\.[0-9a-fA-F]{32}\.tmp$")

# These tests run Set-MJobsUserStartup.ps1, whose handle layer is kernel32 P/Invoke (CreateFileW, ReadFile,
# SetFileInformationByHandle, ...). Non-Windows PowerShell has no kernel32, so they can only run on Windows.
_REQUIRES_WIN32 = pytest.mark.skipif(
    sys.platform != "win32",
    reason="runs Set-MJobsUserStartup.ps1, whose handle operations are kernel32 P/Invoke (no kernel32 on non-Windows)",
)


def _shell() -> str:
    for name in ("pwsh", "powershell"):
        found = shutil.which(name)
        if found:
            return found
    pytest.skip("no PowerShell available")


def _contained(path: Path, sandbox: Path) -> bool:
    resolved = path.resolve()
    return resolved == sandbox.resolve() or sandbox.resolve() in resolved.parents


def _isolated_env(sandbox: Path) -> dict[str, str]:
    dirs = {name: sandbox / "env" / name for name in ("appdata", "localappdata", "userprofile", "temp", "systemroot")}
    for directory in dirs.values():
        directory.mkdir(parents=True, exist_ok=True)
    env = {
        "APPDATA": str(dirs["appdata"]),
        "LOCALAPPDATA": str(dirs["localappdata"]),
        "USERPROFILE": str(dirs["userprofile"]),
        "TEMP": str(dirs["temp"]),
        "TMP": str(dirs["temp"]),
        "PATH": os.environ.get("PATH", ""),
        # Windows keeps the real SystemRoot. Elsewhere the script's Join-Path needs a resolvable synthetic root.
        "SystemRoot": os.environ.get("SystemRoot") or str(dirs["systemroot"]),
    }
    if "PSModulePath" in os.environ:
        env["PSModulePath"] = os.environ["PSModulePath"]
    real_profile_values = {os.environ.get(k, "") for k in ("APPDATA", "LOCALAPPDATA", "USERPROFILE")} - {""}
    assert not real_profile_values & set(env.values()), "child env must not reuse real profile paths"
    return env


def _spawn(sandbox: Path, root: Path, state: Path, repo_arg: str, *extra: str, action: str | None = None) -> subprocess.CompletedProcess:
    """The only place a child process is started. Containment is asserted before spawn."""
    argv = [_shell(), "-NoProfile", "-NonInteractive", "-File", str(SCRIPT)]
    if action is not None:
        argv += ["-Action", action]
    argv += ["-StartupRoot", str(root), "-StateRoot", str(state), "-RepoRoot", repo_arg, *extra]
    env = _isolated_env(sandbox)
    # Pre-spawn containment assertions.
    assert _contained(root, sandbox), f"StartupRoot escapes the sandbox: {root}"
    assert _contained(state, sandbox), f"StateRoot escapes the sandbox: {state}"
    assert "-StartupRoot" in argv and argv[argv.index("-StartupRoot") + 1] == str(root)
    assert "-StateRoot" in argv and argv[argv.index("-StateRoot") + 1] == str(state)
    repo_path = Path(repo_arg)
    # Bad-root probes name Windows drive paths; PureWindowsPath keeps them absolute on every host, so the same
    # nonexistent-probe exemption applies on Linux as on Windows.
    if not (PureWindowsPath(repo_arg).is_absolute() and not repo_path.exists()):
        # A bad-root probe must not name a real location; every other RepoRoot must be inside the sandbox.
        assert _contained(repo_path, sandbox), f"RepoRoot escapes the sandbox: {repo_arg}"
    for key in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "TEMP", "TMP"):
        assert _contained(Path(env[key]), sandbox), (key, env[key])
    assert "ExecutionPolicy" not in " ".join(argv)
    return subprocess.run(argv, capture_output=True, text=True, timeout=180, env=env)


@pytest.fixture()
def sandbox(tmp_path: Path) -> Path:
    return tmp_path


@pytest.fixture()
def root(sandbox: Path) -> Path:
    startup = sandbox / "Startup"
    startup.mkdir()
    return startup


@pytest.fixture()
def state(sandbox: Path) -> Path:
    return sandbox / "state"


def _make_checkout(path: Path) -> Path:
    (path / ".git").mkdir(parents=True)
    (path / "Start-MJobs.ps1").write_bytes(b"# synthetic launcher stub, never executed\r\n")
    return path


@pytest.fixture()
def checkout(sandbox: Path) -> Path:
    return _make_checkout(sandbox / "checkout")


@pytest.fixture()
def other_checkout(sandbox: Path) -> Path:
    return _make_checkout(sandbox / "other-checkout")


def _run(action: str, sandbox: Path, root: Path, state: Path, checkout: Path, *extra: str) -> subprocess.CompletedProcess:
    return _spawn(sandbox, root, state, str(checkout), *extra, action=action)


def _names(folder: Path) -> set[str]:
    return {p.name for p in folder.iterdir()} if folder.exists() else set()


def _records(state: Path) -> list[str]:
    return sorted(n for n in _names(state) if RECORD_RE.match(n))


class _FileIdInfo(ctypes.Structure):
    # Independent declaration of FILE_ID_INFO (winbase.h): 64-bit volume serial, 128-bit file identifier.
    _fields_ = [("VolumeSerialNumber", ctypes.c_uint64), ("FileId", ctypes.c_ubyte * 16)]


_KERNEL32 = None


def _kernel32():
    global _KERNEL32
    if _KERNEL32 is None:
        if not hasattr(ctypes, "WinDLL"):
            pytest.skip("handle-bound identity needs Windows")
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = ctypes.c_void_p
        k32.CreateFileW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ]
        k32.GetFileInformationByHandleEx.restype = ctypes.c_int
        k32.GetFileInformationByHandleEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        k32.CloseHandle.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.DeviceIoControl.restype = ctypes.c_int
        k32.DeviceIoControl.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p,
        ]
        k32.SetFileInformationByHandle.restype = ctypes.c_int
        k32.SetFileInformationByHandle.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        _KERNEL32 = k32
    return _KERNEL32


def _identity(path: Path) -> str:
    """The product's contract, declared here independently: a no-follow handle, then FILE_ID_INFO (class 18).

    Returns the same text as the script: decimal volume serial, colon, 32 lowercase hex digits of the file ID.
    Raises when the identity is unavailable, so a fixture can never compare against a guessed value.
    """
    k32 = _kernel32()
    file_read_attributes = 0x00000080
    share_read_write_delete = 0x00000001 | 0x00000002 | 0x00000004
    open_existing = 3
    flag_open_reparse_point = 0x00200000
    invalid_handle = ctypes.c_void_p(-1).value
    handle = k32.CreateFileW(str(path), file_read_attributes, share_read_write_delete, None,
                             open_existing, flag_open_reparse_point, None)
    if handle in (None, 0, invalid_handle):
        raise OSError(ctypes.get_last_error(), f"cannot open for identity: {path}")
    try:
        info = _FileIdInfo()
        ok = k32.GetFileInformationByHandleEx(handle, 18, ctypes.byref(info), ctypes.sizeof(info))
        if not ok:
            raise OSError(ctypes.get_last_error(), f"identity unavailable: {path}")
    finally:
        k32.CloseHandle(handle)
    file_id = bytes(info.FileId)
    if not any(file_id):
        raise OSError(f"zero file id, identity unavailable: {path}")
    return f"{info.VolumeSerialNumber}:{file_id.hex()}"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_gen(state: Path, gen: int, body: dict, checkout: Path) -> Path:
    state.mkdir(parents=True, exist_ok=True)
    record = dict(body, v=1, gen=gen, entry=ENTRY, repo=str(checkout))
    path = state / f"ownership-{gen:010d}.json"
    with open(path, "x", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")))
    return path


def _latest_record(state: Path) -> dict:
    names = _records(state)
    return json.loads((state / names[-1]).read_text(encoding="utf-8"))


def test_default_absence_status_reports_absent_and_writes_nothing(sandbox, root, state, checkout):
    result = _run("Status", sandbox, root, state, checkout)
    assert result.returncode == 0, result.stderr
    assert "ABSENT" in result.stdout
    assert list(root.iterdir()) == []
    assert not state.exists() or list(state.iterdir()) == []


@_REQUIRES_WIN32
def test_opt_in_creates_owned_entry_bound_by_record_outside_startup(sandbox, root, state, checkout):
    result = _run("OptIn", sandbox, root, state, checkout)
    assert result.returncode == 0, result.stderr
    body = (root / ENTRY).read_text(encoding="ascii")
    assert MARKER in body
    assert str(checkout / "Start-MJobs.ps1") in body
    assert "-File" in body
    assert "ExecutionPolicy" not in body
    assert _names(root) == {ENTRY}
    assert len(_records(state)) == 1
    record = _latest_record(state)
    assert record["state"] == "committed" and record["repo"] == str(checkout)
    assert record["committed"]["id"] == _identity(root / ENTRY)
    assert record["committed"]["sha"] == _sha((root / ENTRY).read_bytes())
    assert "PRESENT_OWNED" in _run("Status", sandbox, root, state, checkout).stdout


@_REQUIRES_WIN32
def test_opt_in_is_idempotent_and_writes_no_new_generation(sandbox, root, state, checkout):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    first = (root / ENTRY).read_bytes()
    records_before = _records(state)
    result = _run("OptIn", sandbox, root, state, checkout)
    assert result.returncode == 0, result.stderr
    assert "UNCHANGED" in result.stdout
    assert (root / ENTRY).read_bytes() == first
    assert _records(state) == records_before


@_REQUIRES_WIN32
def test_opt_in_and_opt_out_preserve_unrelated_caller_entries_and_leave_no_artifacts(sandbox, root, state, checkout):
    caller = root / "caller-shortcut.lnk"
    caller.write_bytes(b"caller shortcut bytes")
    other_cmd = root / "other.cmd"
    other_cmd.write_bytes(b"@echo off\r\necho mine\r\n")

    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    assert _run("OptOut", sandbox, root, state, checkout).returncode == 0
    assert _names(root) == {"caller-shortcut.lnk", "other.cmd"}
    assert caller.read_bytes() == b"caller shortcut bytes"
    assert other_cmd.read_bytes() == b"@echo off\r\necho mine\r\n"
    assert _records(state) == []


@_REQUIRES_WIN32
def test_opt_out_removes_owned_entry_and_its_record_and_is_safe_when_absent(sandbox, root, state, checkout):
    assert _run("OptOut", sandbox, root, state, checkout).returncode == 0  # absent: no-op
    assert list(root.iterdir()) == []

    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    opt_out = _run("OptOut", sandbox, root, state, checkout)
    assert opt_out.returncode == 0, opt_out.stderr
    assert "REMOVED" in opt_out.stdout
    assert list(root.iterdir()) == []
    assert _records(state) == []

    again = _run("OptOut", sandbox, root, state, checkout)
    assert again.returncode == 0
    assert "ABSENT" in again.stdout


@_REQUIRES_WIN32
def test_foreign_file_at_owned_name_is_never_overwritten_or_removed(sandbox, root, state, checkout):
    foreign = root / ENTRY
    foreign.write_bytes(b"@echo off\r\necho caller owns this\r\n")
    before = foreign.read_bytes()

    assert "PRESENT_FOREIGN" in _run("Status", sandbox, root, state, checkout).stdout
    assert _run("OptIn", sandbox, root, state, checkout).returncode != 0
    assert foreign.read_bytes() == before
    assert _run("OptOut", sandbox, root, state, checkout).returncode != 0
    assert foreign.read_bytes() == before
    assert _names(root) == {ENTRY}
    assert _records(state) == []


# --- copied marker, mismatched identity and record-binding cases -----------------------------------

@_REQUIRES_WIN32
def test_copied_marker_without_record_is_neither_adopted_nor_removed(sandbox, root, state, checkout):
    copied = root / ENTRY
    # Explicit CRLF bytes: text-mode write_text would translate each \r\n into \r\r\n on Windows.
    payload = (
        f"@echo off\r\nREM {MARKER} owned entry; remove with Set-MJobsUserStartup.ps1 -Action OptOut\r\n"
        "\"C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe\" -File \"x\" -NoOpen\r\n"
    )
    copied.write_bytes(payload.encode("ascii"))
    before = copied.read_bytes()
    assert "PRESENT_UNVERIFIED" in _run("Status", sandbox, root, state, checkout).stdout
    opt_in = _run("OptIn", sandbox, root, state, checkout)
    assert opt_in.returncode != 0
    assert "without a valid ownership record" in opt_in.stderr
    opt_out = _run("OptOut", sandbox, root, state, checkout)
    assert opt_out.returncode != 0
    assert copied.read_bytes() == before
    assert _records(state) == []


@_REQUIRES_WIN32
def test_replaced_entry_with_copied_bytes_fails_identity_check_and_is_preserved(sandbox, root, state, checkout):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    entry = root / ENTRY
    data = entry.read_bytes()
    aside = sandbox / "set-aside.cmd"
    os.rename(entry, aside)              # the owned object leaves the Startup name ...
    entry.write_bytes(data)              # ... and a byte-identical copy takes its place (new identity)
    assert _identity(entry) != _identity(aside)
    record_before = _records(state)

    assert "PRESENT_UNVERIFIED" in _run("Status", sandbox, root, state, checkout).stdout
    opt_out = _run("OptOut", sandbox, root, state, checkout)
    assert opt_out.returncode != 0
    assert "does not match its ownership record" in opt_out.stderr
    assert entry.read_bytes() == data
    assert _records(state) == record_before
    opt_in = _run("OptIn", sandbox, root, state, checkout)
    assert opt_in.returncode != 0
    assert entry.read_bytes() == data
    assert _records(state) == record_before


@_REQUIRES_WIN32
def test_record_for_another_checkout_is_refused_and_nothing_is_removed(sandbox, root, state, checkout, other_checkout):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    record = state / _records(state)[-1]
    body = json.loads(record.read_text(encoding="utf-8"))
    body["repo"] = str(other_checkout)
    record.write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
    before = (root / ENTRY).read_bytes()
    result = _run("OptOut", sandbox, root, state, checkout)
    assert result.returncode != 0
    assert "another canonical checkout" in result.stderr
    assert (root / ENTRY).read_bytes() == before


@_REQUIRES_WIN32
def test_truncated_newer_generation_is_ignored_and_superseded_record_still_governs(sandbox, root, state, checkout):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    committed = _records(state)
    assert len(committed) == 1
    partial = state / "ownership-0000000099.json"
    partial.write_bytes(b'{"v":1,"gen":99,"entry":')  # a write interrupted before completion
    result = _run("OptOut", sandbox, root, state, checkout)
    assert result.returncode == 0, result.stderr
    assert "REMOVED" in result.stdout
    assert list(root.iterdir()) == []
    assert partial.exists()  # unverifiable residue is reported, never deleted by pattern


# --- interrupted two-phase states --------------------------------------------------------------------

def test_interrupted_install_before_rename_is_rolled_back_then_installed_cleanly(sandbox, root, state, checkout):
    stage_name = "stage-0123456789abcdef0123456789abcdef.tmp"
    stage_bytes = b"staged bytes that never reached the entry name\r\n"
    state.mkdir(parents=True)
    (state / stage_name).write_bytes(stage_bytes)
    _write_gen(state, 1, {
        "state": "pending", "op": "install", "committed": None, "retired": None,
        "next": {"id": _identity(state / stage_name), "sha": _sha(stage_bytes), "stage": stage_name},
    }, checkout)
    result = _run("OptIn", sandbox, root, state, checkout)
    assert result.returncode == 0, result.stderr
    assert "CREATED" in result.stdout
    assert not (state / stage_name).exists()
    assert _names(root) == {ENTRY}
    assert len(_records(state)) == 1
    assert _latest_record(state)["state"] == "committed"


@_REQUIRES_WIN32
def test_interrupted_install_after_rename_before_commit_is_completed_without_rewrite(sandbox, root, state, checkout):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    entry = root / ENTRY
    gen = int(_records(state)[-1][len("ownership-"):-len(".json")])
    _write_gen(state, gen + 1, {
        "state": "pending", "op": "install", "committed": None, "retired": None,
        "next": {"id": _identity(entry), "sha": _sha(entry.read_bytes()), "stage": "stage-none.tmp"},
    }, checkout)
    result = _run("OptIn", sandbox, root, state, checkout)
    assert result.returncode == 0, result.stderr
    assert "UNCHANGED" in result.stdout
    assert _latest_record(state)["state"] == "committed"
    assert _names(root) == {ENTRY}


@_REQUIRES_WIN32
def test_interrupted_removal_is_completed_by_opt_out_and_leaves_no_record(sandbox, root, state, checkout):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    entry = root / ENTRY
    gen = int(_records(state)[-1][len("ownership-"):-len(".json")])
    _write_gen(state, gen + 1, {
        "state": "pending", "op": "remove", "retired": None, "next": None,
        "committed": {"id": _identity(entry), "sha": _sha(entry.read_bytes())},
    }, checkout)
    result = _run("OptOut", sandbox, root, state, checkout)
    assert result.returncode == 0, result.stderr
    assert list(root.iterdir()) == []
    assert _records(state) == []


@_REQUIRES_WIN32
def test_interrupted_removal_with_entry_already_gone_clears_record(sandbox, root, state, checkout):
    state.mkdir(parents=True)
    _write_gen(state, 1, {
        "state": "pending", "op": "remove", "retired": None, "next": None,
        "committed": {"id": "1:2", "sha": "0" * 64},
    }, checkout)
    result = _run("OptOut", sandbox, root, state, checkout)
    assert result.returncode == 0, result.stderr
    assert "ABSENT" in result.stdout
    assert _records(state) == []


@_REQUIRES_WIN32
def test_interrupted_update_with_prior_object_retired_is_restored_then_removed(sandbox, root, state, checkout):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    entry = root / ENTRY
    data = entry.read_bytes()
    retired_name = "retired-0123456789abcdef0123456789abcdef.bak"
    state.mkdir(exist_ok=True)
    os.rename(entry, state / retired_name)  # the prior object was moved aside, the new one never installed
    gen = int(_records(state)[-1][len("ownership-"):-len(".json")])
    _write_gen(state, gen + 1, {
        "state": "pending", "op": "update", "retired": retired_name,
        "committed": {"id": _identity(state / retired_name), "sha": _sha(data)},
        "next": {"id": "9:9", "sha": "1" * 64, "stage": "stage-none.tmp"},
    }, checkout)
    result = _run("OptOut", sandbox, root, state, checkout)
    assert result.returncode == 0, result.stderr
    assert "REMOVED" in result.stdout
    assert list(root.iterdir()) == []
    assert _records(state) == []


@_REQUIRES_WIN32
def test_pending_update_with_retired_and_staged_objects_restores_exact_pair_and_preserves_survivor(
    sandbox, root, state, checkout,
):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    entry = root / ENTRY
    prior_bytes = entry.read_bytes()
    prior_id = _identity(entry)
    survivor = root / "caller-survivor.txt"
    survivor_bytes = b"caller-owned Startup entry\r\n"
    survivor.write_bytes(survivor_bytes)

    retired = state / f"{ENTRY}.retired"
    stage = state / f"{ENTRY}.stage"
    os.rename(entry, retired)
    next_bytes = b"record-bound update stage that must be rolled back\r\n"
    stage.write_bytes(next_bytes)
    gen = int(_records(state)[-1][len("ownership-"):-len(".json")])
    _write_gen(state, gen + 1, {
        "state": "pending", "op": "update",
        "committed": {"id": prior_id, "sha": _sha(prior_bytes)},
        "retired": retired.name,
        "next": {"id": _identity(stage), "sha": _sha(next_bytes), "stage": stage.name},
    }, checkout)

    result = _run("OptIn", sandbox, root, state, checkout)

    assert result.returncode == 0, result.stderr
    assert entry.read_bytes() == prior_bytes
    assert _identity(entry) == prior_id
    assert not retired.exists()
    assert not stage.exists()
    assert survivor.read_bytes() == survivor_bytes
    assert _names(root) == {ENTRY, survivor.name}
    assert _names(state) == {_records(state)[-1]}
    committed = _latest_record(state)
    assert committed["state"] == "committed"
    assert committed["committed"] == {"id": prior_id, "sha": _sha(prior_bytes)}
    assert committed["pending"] is None


@_REQUIRES_WIN32
def test_interrupted_update_with_unknown_identity_is_refused_and_nothing_is_touched(sandbox, root, state, checkout):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    entry = root / ENTRY
    before = entry.read_bytes()
    records_before = _records(state)
    gen = int(records_before[-1][len("ownership-"):-len(".json")])
    _write_gen(state, gen + 1, {
        "state": "pending", "op": "update", "retired": "retired-none.bak",
        "committed": {"id": "7:7", "sha": "2" * 64},
        "next": {"id": "9:9", "sha": "1" * 64, "stage": "stage-none.tmp"},
    }, checkout)
    result = _run("OptOut", sandbox, root, state, checkout)
    assert result.returncode != 0
    assert entry.read_bytes() == before
    assert _names(root) == {ENTRY}


PRIOR_PAYLOAD = (
    "@echo off\r\n"
    f"REM {MARKER} owned entry; remove with Set-MJobsUserStartup.ps1 -Action OptOut\r\n"
    "\"C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe\" -File \"older-launcher.ps1\" -NoOpen\r\n"
).encode("ascii")


def _install_prior_version(sandbox, root, state, checkout):
    """Leaves an owned entry of an earlier payload, bound by a committed record of the same checkout.

    The record is the only proof of ownership, so the object is moved aside by the test and replaced by the
    earlier payload, and a new committed generation names that new object's identity and hash.
    """
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    entry = root / ENTRY
    next_gen = int(_records(state)[-1][len("ownership-"):len("ownership-") + 10]) + 1
    # A fresh name per call: the same test calls this helper once per loop iteration in the same sandbox.
    entry.rename(sandbox / f"set-aside-{uuid.uuid4().hex}.cmd")
    entry.write_bytes(PRIOR_PAYLOAD)
    _write_gen(state, next_gen, {
        "state": "committed",
        "committed": {"id": _identity(entry), "sha": _sha(PRIOR_PAYLOAD)},
        "pending": None,
    }, checkout)


@_REQUIRES_WIN32
def test_repeated_cycles_never_accumulate_artifacts_or_touch_foreign_files(sandbox, root, state, checkout, other_checkout):
    caller = root / "caller-shortcut.lnk"
    caller.write_bytes(b"caller shortcut bytes")
    for _ in range(3):
        _install_prior_version(sandbox, root, state, checkout)
        update = _run("OptIn", sandbox, root, state, checkout)
        assert update.returncode == 0, update.stderr
        assert "UPDATED" in update.stdout
        assert _names(root) == {ENTRY, "caller-shortcut.lnk"}
        assert str(checkout / "Start-MJobs.ps1") in (root / ENTRY).read_text(encoding="ascii")
        assert len(_records(state)) == 1
        # A record bound to this checkout is never taken over by another checkout: refused, nothing written.
        records_before = _records(state)
        entry_before = (root / ENTRY).read_bytes()
        probe = _run("OptIn", sandbox, root, state, other_checkout)
        assert probe.returncode != 0
        assert "another canonical checkout" in probe.stderr
        assert _records(state) == records_before
        assert (root / ENTRY).read_bytes() == entry_before
        assert _run("OptOut", sandbox, root, state, checkout).returncode == 0
        assert _names(root) == {"caller-shortcut.lnk"}
        assert _records(state) == []
    assert caller.read_bytes() == b"caller shortcut bytes"


@_REQUIRES_WIN32
def test_no_tombstone_temp_or_stage_pattern_is_left_in_startup_after_a_normal_run(sandbox, root, state, checkout):
    _install_prior_version(sandbox, root, state, checkout)
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    assert _run("OptOut", sandbox, root, state, checkout).returncode == 0
    assert not [n for n in _names(root) if TOMB_RE.match(n) or TEMP_RE.match(n)]
    assert not [n for n in _names(state) if n.startswith(("stage-", "retired-"))]


@_REQUIRES_WIN32
def test_status_reports_pending_state_without_mutating(sandbox, root, state, checkout):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    gen = int(_records(state)[-1][len("ownership-"):-len(".json")])
    _write_gen(state, gen + 1, {
        "state": "pending", "op": "remove", "retired": None, "next": None,
        "committed": {"id": _identity(root / ENTRY), "sha": _sha((root / ENTRY).read_bytes())},
    }, checkout)
    before = sorted(_names(state))
    assert "PENDING" in _run("Status", sandbox, root, state, checkout).stdout
    assert sorted(_names(state)) == before


# --- argument, path and fault cases -----------------------------------------------------------------

@pytest.mark.parametrize("bad", ['C:\\x"y', "C:\\x%PATH%", "C:\\x&calc", "C:\\x^y"])
def test_unsafe_repo_root_characters_are_rejected_before_writing(sandbox, root, state, bad):
    result = _spawn(sandbox, root, state, bad, action="OptIn")
    assert result.returncode != 0
    assert "refused" in result.stderr
    assert list(root.iterdir()) == []
    assert not state.exists() or list(state.iterdir()) == []


def test_linked_worktree_checkout_is_refused_before_writing(sandbox, root, state, checkout):
    (checkout / ".git").rmdir()
    (checkout / ".git").write_text("gitdir: synthetic-worktree-pointer\n", encoding="ascii")
    result = _run("OptIn", sandbox, root, state, checkout)
    assert result.returncode != 0
    assert "canonical checkout" in result.stderr
    assert list(root.iterdir()) == []


@_REQUIRES_WIN32
def test_second_owned_entry_under_another_name_is_refused(sandbox, root, state, checkout):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    other = _run("OptIn", sandbox, root, state, checkout, "-EntryName", "Other-Startup.cmd")
    assert other.returncode != 0
    assert "already registered" in other.stderr
    assert _names(root) == {ENTRY}


def test_directory_at_entry_is_foreign_and_never_receives_moved_file(sandbox, root, state, checkout):
    (root / ENTRY).mkdir()
    (root / ENTRY / "keep.txt").write_bytes(b"caller data")
    assert "PRESENT_FOREIGN" in _run("Status", sandbox, root, state, checkout).stdout
    assert _run("OptIn", sandbox, root, state, checkout).returncode != 0
    assert (root / ENTRY / "keep.txt").read_bytes() == b"caller data"
    assert _names(root) == {ENTRY}
    assert _run("OptOut", sandbox, root, state, checkout).returncode != 0
    assert (root / ENTRY / "keep.txt").read_bytes() == b"caller data"


@_REQUIRES_WIN32
def test_loose_marker_substring_without_exact_owned_line_is_foreign(sandbox, root, state, checkout):
    foreign = root / ENTRY
    foreign.write_bytes(b"@echo off\r\necho see " + MARKER.encode("ascii") + b" in a comment only\r\n")
    before = foreign.read_bytes()
    assert "PRESENT_FOREIGN" in _run("Status", sandbox, root, state, checkout).stdout
    assert _run("OptIn", sandbox, root, state, checkout).returncode != 0
    assert _run("OptOut", sandbox, root, state, checkout).returncode != 0
    assert foreign.read_bytes() == before


def _make_link(link: Path, target: Path) -> bool:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
        return True
    except OSError:
        return False


def test_symlink_at_entry_is_foreign_and_target_untouched(sandbox, root, state, checkout):
    target = sandbox / "outside.cmd"
    target.write_bytes(b"outside file")
    if not _make_link(root / ENTRY, target):
        pytest.skip("symlink creation needs privilege on this host")
    assert "PRESENT_FOREIGN" in _run("Status", sandbox, root, state, checkout).stdout
    assert _run("OptIn", sandbox, root, state, checkout).returncode != 0
    assert _run("OptOut", sandbox, root, state, checkout).returncode != 0
    assert target.read_bytes() == b"outside file"
    assert (root / ENTRY).is_symlink()


@pytest.mark.parametrize("action", ["Status", "OptIn", "OptOut"])
@_REQUIRES_WIN32
def test_injected_lookup_fault_is_not_absence_and_mutates_nothing(sandbox, root, state, checkout, action):
    owned = root / ENTRY
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    before = owned.read_bytes()
    records_before = _records(state)
    result = _run(action, sandbox, root, state, checkout, "-InjectLookupFault")
    assert result.returncode != 0
    assert "ABSENT" not in result.stdout
    assert "CREATED" not in result.stdout and "REMOVED" not in result.stdout
    assert owned.read_bytes() == before
    assert _names(root) == {ENTRY}
    assert _records(state) == records_before


@pytest.mark.parametrize("action", ["Status", "OptIn", "OptOut"])
def test_injected_lookup_fault_on_absent_entry_does_not_create(sandbox, root, state, checkout, action):
    result = _run(action, sandbox, root, state, checkout, "-InjectLookupFault")
    assert result.returncode != 0
    assert "ABSENT" not in result.stdout
    assert list(root.iterdir()) == []
    assert not state.exists() or list(state.iterdir()) == []


def test_startup_root_that_is_a_file_is_refused_not_reported_absent(sandbox, state, checkout):
    fake_root = sandbox / "not-a-folder"
    fake_root.write_bytes(b"file")
    for action in ("Status", "OptIn", "OptOut"):
        result = _run(action, sandbox, fake_root, state, checkout)
        assert result.returncode != 0
        assert "ABSENT" not in result.stdout
    assert fake_root.read_bytes() == b"file"


@_REQUIRES_WIN32
def test_owned_opt_out_with_entry_pinned_by_foreign_handle_fails_closed_without_delete(sandbox, root, state, checkout):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    before = (root / ENTRY).read_bytes()
    records_before = _records(state)
    with open(root / ENTRY, "rb"):
        result = _run("OptOut", sandbox, root, state, checkout)
    assert result.returncode != 0
    assert (root / ENTRY).read_bytes() == before
    assert _names(root) == {ENTRY}
    assert _records(state) == records_before


@_REQUIRES_WIN32
def test_owned_update_with_entry_pinned_by_foreign_handle_refuses_before_any_mutation(sandbox, root, state, checkout):
    # Same checkout, so the update path itself is reached. The foreign handle (no FILE_SHARE_DELETE) must
    # make the handle claim with DELETE fail before any record is written or any object is moved.
    _install_prior_version(sandbox, root, state, checkout)
    before = (root / ENTRY).read_bytes()
    records_before = _records(state)
    with open(root / ENTRY, "rb"):
        result = _run("OptIn", sandbox, root, state, checkout)
    assert result.returncode != 0
    assert (root / ENTRY).read_bytes() == before
    assert _names(root) == {ENTRY}
    assert _records(state) == records_before


# --- crash residue, foreign stage and bounded repetition -----------------------------------------------

@_REQUIRES_WIN32
def test_unreferenced_stage_and_unverifiable_record_are_left_untouched_and_never_adopted(sandbox, root, state, checkout):
    state.mkdir(parents=True)
    foreign_stage = state / "stage-ffffffffffffffffffffffffffffffff.tmp"
    foreign_stage.write_bytes(b"foreign bytes with no record\r\n")
    foreign_record = state / "ownership-0000000005.json"
    foreign_record.write_bytes(b"not json at all")
    before = {p.name: p.read_bytes() for p in state.iterdir()}

    result = _run("OptIn", sandbox, root, state, checkout)
    assert result.returncode == 0, result.stderr
    assert "CREATED" in result.stdout
    for name, data in before.items():
        assert (state / name).read_bytes() == data, name
    # The unverifiable generation 5 is still there; the new record is generation 7 (6 was pending, then superseded).
    assert _records(state) == ["ownership-0000000005.json", "ownership-0000000007.json"]
    assert _latest_record(state)["state"] == "committed"
    assert _latest_record(state)["gen"] == 7
    assert _names(root) == {ENTRY}


@_REQUIRES_WIN32
def test_pending_install_whose_stage_did_not_survive_a_crash_rolls_back_then_creates(sandbox, root, state, checkout):
    state.mkdir(parents=True)
    _write_gen(state, 1, {
        "state": "pending", "op": "install", "committed": None, "retired": None,
        "next": {"id": "3:4", "sha": "5" * 64, "stage": "stage-0123456789abcdef0123456789abcdef.tmp"},
    }, checkout)
    result = _run("OptIn", sandbox, root, state, checkout)
    assert result.returncode == 0, result.stderr
    assert "CREATED" in result.stdout
    assert not [n for n in _names(state) if n.startswith("stage-")]
    assert _names(root) == {ENTRY}
    assert _latest_record(state)["state"] == "committed"


@_REQUIRES_WIN32
def test_pending_install_with_a_foreign_object_at_the_stage_name_is_refused_and_untouched(sandbox, root, state, checkout):
    state.mkdir(parents=True)
    stage_name = "stage-abcdefabcdefabcdefabcdefabcdefab.tmp"
    foreign = state / stage_name
    foreign.write_bytes(b"caller content placed at the recorded stage name\r\n")
    before = foreign.read_bytes()
    _write_gen(state, 1, {
        "state": "pending", "op": "install", "committed": None, "retired": None,
        "next": {"id": "3:4", "sha": "5" * 64, "stage": stage_name},
    }, checkout)
    result = _run("OptIn", sandbox, root, state, checkout)
    assert result.returncode != 0
    assert "does not match" in result.stderr or "identity" in result.stderr or "neither" in result.stderr
    assert foreign.read_bytes() == before
    assert _names(root) == set()


@_REQUIRES_WIN32
def test_repeated_interruptions_do_not_accumulate_records_or_stages(sandbox, root, state, checkout):
    for _ in range(3):
        gen = 1 + max([int(n[len("ownership-"):-len(".json")]) for n in _records(state)] or [0])
        if not state.exists():
            state.mkdir(parents=True)
        _write_gen(state, gen, {
            "state": "pending", "op": "install", "committed": None, "retired": None,
            "next": {"id": "3:4", "sha": "5" * 64, "stage": "stage-00000000000000000000000000000000.tmp"},
        }, checkout)
        assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
        assert len(_records(state)) == 1
        assert _run("OptOut", sandbox, root, state, checkout).returncode == 0
        assert _records(state) == []
        assert _names(root) == set()
    assert not [n for n in _names(state) if n.startswith(("stage-", "retired-"))]


@_REQUIRES_WIN32
def test_redirected_startup_folder_through_a_symlink_is_used_and_contained(sandbox, state, checkout):
    real = sandbox / "Startup-real"
    real.mkdir()
    link = sandbox / "startup-link"
    if not _make_link(link, real):
        pytest.skip("symlink creation needs privilege on this host")
    result = _spawn(sandbox, link, state, str(checkout), action="OptIn")
    assert result.returncode == 0, result.stderr
    assert _names(real) == {ENTRY}


def test_redirected_state_folder_is_refused_before_any_write(sandbox, root, checkout):
    real_state = sandbox / "state-real"
    real_state.mkdir()
    link_state = sandbox / "state-link"
    if not _make_link(link_state, real_state):
        pytest.skip("symlink creation needs privilege on this host")
    result = _spawn(sandbox, root, link_state, str(checkout), action="OptIn")
    assert result.returncode != 0
    assert "reparse point" in result.stderr
    assert list(real_state.iterdir()) == []
    assert list(root.iterdir()) == []


# --- directory-junction witnesses (additional coverage; symlink tests above remain unchanged) -----------
#
# A directory junction (mount point) needs no symbolic-link privilege or Developer Mode, so these run
# where the symlink tests skip. Each one reaches the same production branch as its symlink counterpart:
# - Startup as a junction: no ReparsePoint check is made on StartupRoot, so the entry is created through
#   it, exactly as through a symlink.
# - StateRoot as a junction: the OptIn guard "GetAttributes(StateRoot) -band ReparsePoint" refuses it before
#   any write. A junction carries the same ReparsePoint attribute as a symlink.
# - Entry as a directory junction: Read-EntryAt returns PRESENT_FOREIGN for any directory or reparse point
#   before any handle is opened. A directory junction has both Directory and ReparsePoint attributes, and
#   that branch is the same one a file symlink reaches.
#
# Fixture safety. Creation validates the sandbox, every ancestor of the link and of the target (each must be
# a real directory with no reparse point), that the link and target are distinct and not nested, and that the
# link does not yet exist. The new directory is then held by one no-follow handle from creation to removal,
# and the mount-point data is written through that handle. Removal re-checks the held object (reparse
# attribute, mount tag, substitute name and identity) and deletes it through the same handle. No step removes
# or reopens anything by pathname, so a foreign replacement at the name is never followed or deleted.
# Residual window: between os.mkdir and the handle open, a process running as the same user could swap in a
# different directory. The handle then fails the plain-directory check and nothing is removed.

IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
FSCTL_SET_REPARSE_POINT = 0x000900A4
FSCTL_GET_REPARSE_POINT = 0x000900A8
GENERIC_WRITE = 0x40000000
DELETE_ACCESS = 0x00010000
READ_ATTRIBUTES_ACCESS = 0x00000080
SHARE_READ_WRITE_DELETE = 0x00000001 | 0x00000002 | 0x00000004
OPEN_EXISTING = 3
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
CLASS_DISPOSITION_INFO = 4
CLASS_ATTRIBUTE_TAG_INFO = 9
CLASS_FILE_ID_INFO = 18


def _is_inside(child: str, parent: str) -> bool:
    c = os.path.normcase(child)
    p = os.path.normcase(parent)
    return c == p or c.startswith(p.rstrip("\\/") + os.sep)


def _require_plain_chain(path: str, sandbox: str) -> None:
    """Fails closed unless path lies strictly under the sandbox and every ancestor is a real directory."""
    if not _is_inside(path, sandbox) or os.path.normcase(path) == os.path.normcase(sandbox):
        pytest.fail(f"path is not strictly inside the sandbox: {path}")
    current = os.path.dirname(path)
    while True:
        st = os.lstat(current)
        if not stat.S_ISDIR(st.st_mode) or st.st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT:
            pytest.fail(f"ancestor is not a plain directory; refusing to create a junction: {current}")
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent


def _require_distinct(a: str, b: str) -> None:
    if _is_inside(a, b) or _is_inside(b, a):
        pytest.fail(f"junction link and target must be distinct and not nested: {a} / {b}")


def _open_held(k32, path: str):
    invalid = ctypes.c_void_p(-1).value
    handle = k32.CreateFileW(
        path, GENERIC_WRITE | DELETE_ACCESS | READ_ATTRIBUTES_ACCESS, SHARE_READ_WRITE_DELETE, None,
        OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS, None,
    )
    if handle in (None, 0, invalid):
        return None
    return handle


def _attr_and_tag(k32, handle) -> tuple[int, int]:
    buf = ctypes.create_string_buffer(8)
    if not k32.GetFileInformationByHandleEx(handle, CLASS_ATTRIBUTE_TAG_INFO, ctypes.addressof(buf), 8):
        raise OSError(ctypes.get_last_error(), "attribute information unavailable")
    attributes, tag = struct.unpack("<II", buf.raw)
    return attributes, tag


def _identity_of_handle(k32, handle) -> str:
    info = _FileIdInfo()
    if not k32.GetFileInformationByHandleEx(handle, CLASS_FILE_ID_INFO, ctypes.addressof(info), ctypes.sizeof(info)):
        raise OSError(ctypes.get_last_error(), "identity unavailable")
    file_id = bytes(info.FileId)
    if not any(file_id):
        raise OSError("zero file id, identity unavailable")
    return f"{info.VolumeSerialNumber}:{file_id.hex()}"


def _reparse_of_handle(k32, handle) -> tuple[int, bytes]:
    size = 16384
    out = ctypes.create_string_buffer(size)
    returned = ctypes.c_uint32(0)
    if not k32.DeviceIoControl(handle, FSCTL_GET_REPARSE_POINT, None, 0,
                               ctypes.addressof(out), size, ctypes.addressof(returned), None):
        raise OSError(ctypes.get_last_error(), "reparse data unavailable")
    raw = out.raw[: returned.value]
    tag, length, _reserved = struct.unpack_from("<IHH", raw, 0)
    sub_offset, sub_length, _print_offset, _print_length = struct.unpack_from("<HHHH", raw, 8)
    path_buffer = raw[16: 8 + length]
    return tag, path_buffer[sub_offset: sub_offset + sub_length]


def _delete_through_handle(k32, handle, label: str) -> None:
    disposition = ctypes.create_string_buffer(b"\x01", 1)
    try:
        if not k32.SetFileInformationByHandle(handle, CLASS_DISPOSITION_INFO, ctypes.addressof(disposition), 1):
            raise OSError(ctypes.get_last_error(), f"cannot mark for deletion: {label}")
    finally:
        k32.CloseHandle(handle)


class _Junction:
    """A directory junction whose object is held by one no-follow handle from creation until removal."""

    def __init__(self, k32, handle, link: str, substitute: bytes, identity: str):
        self._k32 = k32
        self._handle = handle
        self.link = link
        self._substitute = substitute
        self._identity = identity

    def remove(self) -> None:
        """Deletes the junction object through the held handle, only after re-checking that same object."""
        if self._handle is None:
            return
        handle, self._handle = self._handle, None
        try:
            attributes, tag = _attr_and_tag(self._k32, handle)
            seen_tag, substitute = _reparse_of_handle(self._k32, handle)
            if (not attributes & FILE_ATTRIBUTE_REPARSE_POINT or tag != IO_REPARSE_TAG_MOUNT_POINT
                    or seen_tag != IO_REPARSE_TAG_MOUNT_POINT or substitute != self._substitute
                    or _identity_of_handle(self._k32, handle) != self._identity):
                raise AssertionError(f"held junction object changed; refusing to delete it: {self.link}")
        except BaseException:
            self._k32.CloseHandle(handle)
            raise
        _delete_through_handle(self._k32, handle, self.link)


def _make_junction(link: Path, target: Path, sandbox: Path) -> _Junction:
    """Creates a directory junction at link to the plain directory target, without any privilege.

    Every check runs before the link is created. A failure after creation deletes only through the held handle.
    """
    k32 = _kernel32()
    link_abs = os.path.abspath(str(link))
    target_abs = os.path.abspath(str(target))
    sandbox_abs = os.path.abspath(str(sandbox))
    _require_plain_chain(link_abs, sandbox_abs)
    _require_plain_chain(target_abs, sandbox_abs)
    _require_distinct(link_abs, target_abs)
    target_st = os.lstat(target_abs)
    if not stat.S_ISDIR(target_st.st_mode) or target_st.st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT:
        pytest.fail(f"junction target must be a plain directory: {target_abs}")
    if os.path.lexists(link_abs):
        pytest.fail(f"junction link already exists: {link_abs}")
    try:
        os.mkdir(link_abs)
    except OSError as exc:
        pytest.skip(f"junction directory unavailable: {exc}")
    handle = _open_held(k32, link_abs)
    if handle is None:
        pytest.fail(f"could not hold the new directory; left in place and not removed by name: {link_abs}")
    attributes, _tag = _attr_and_tag(k32, handle)
    if not attributes & FILE_ATTRIBUTE_DIRECTORY or attributes & FILE_ATTRIBUTE_REPARSE_POINT:
        k32.CloseHandle(handle)
        pytest.fail(f"created object is not a plain directory; left in place: {link_abs}")
    substitute = ("\\??\\" + target_abs).encode("utf-16-le")
    substitute_nul = substitute + b"\x00\x00"
    printed = target_abs.encode("utf-16-le") + b"\x00\x00"
    mount = struct.pack("<HHHH", 0, len(substitute), len(substitute_nul), len(printed) - 2) + substitute_nul + printed
    data = struct.pack("<IHH", IO_REPARSE_TAG_MOUNT_POINT, len(mount), 0) + mount
    buf = ctypes.create_string_buffer(data, len(data))
    returned = ctypes.c_uint32(0)
    set_ok = k32.DeviceIoControl(handle, FSCTL_SET_REPARSE_POINT, ctypes.addressof(buf), len(data),
                                 None, 0, ctypes.addressof(returned), None)
    if not set_ok:
        err = ctypes.get_last_error()
        _delete_through_handle(k32, handle, link_abs)  # our own empty plain directory, held by this handle
        pytest.skip(f"junction reparse point unavailable (win32 {err})")
    junction = _Junction(k32, handle, link_abs, substitute, _identity_of_handle(k32, handle))
    attributes, _tag = _attr_and_tag(k32, handle)
    seen_tag, seen_sub = _reparse_of_handle(k32, handle)
    if not attributes & FILE_ATTRIBUTE_REPARSE_POINT or seen_tag != IO_REPARSE_TAG_MOUNT_POINT or seen_sub != substitute:
        junction.remove()
        pytest.fail(f"junction did not read back as the expected mount point; removed through its handle: {link_abs}")
    return junction


def test_redirected_startup_junction_is_used_and_contained(sandbox, state, checkout):
    real = sandbox / "Startup-junction-real"
    real.mkdir()
    junction = _make_junction(sandbox / "startup-junction", real, sandbox)
    try:
        result = _spawn(sandbox, Path(junction.link), state, str(checkout), action="OptIn")
        assert result.returncode == 0, result.stderr
        assert _names(real) == {ENTRY}
    finally:
        junction.remove()


def test_redirected_state_junction_is_refused_before_any_write(sandbox, root, checkout):
    real_state = sandbox / "state-junction-real"
    real_state.mkdir()
    junction = _make_junction(sandbox / "state-junction", real_state, sandbox)
    try:
        result = _spawn(sandbox, root, Path(junction.link), str(checkout), action="OptIn")
        assert result.returncode != 0
        assert "reparse point" in result.stderr
        assert list(real_state.iterdir()) == []
        assert list(root.iterdir()) == []
    finally:
        junction.remove()


def test_entry_directory_junction_is_foreign_and_target_untouched(sandbox, root, state, checkout):
    target = sandbox / "outside-junction-target"
    target.mkdir()
    (target / "keep.txt").write_bytes(b"outside file")
    junction = _make_junction(root / ENTRY, target, sandbox)
    try:
        assert "PRESENT_FOREIGN" in _run("Status", sandbox, root, state, checkout).stdout
        assert _run("OptIn", sandbox, root, state, checkout).returncode != 0
        assert _run("OptOut", sandbox, root, state, checkout).returncode != 0
        assert (target / "keep.txt").read_bytes() == b"outside file"
        assert _names(target) == {"keep.txt"}
        assert _names(root) == {ENTRY}
    finally:
        junction.remove()


# --- creation-handle close, fixed stage and retired names, and explicit limits ------------------------

@_REQUIRES_WIN32
def test_record_and_installed_entry_survive_creation_handle_close_with_matching_identities(sandbox, root, state, checkout):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    entry = root / ENTRY
    # The creating handle is closed when the script exits. Both objects must still be there, and the record
    # must name exactly the object now at the entry name (rename preserves the file index).
    assert entry.exists()
    records = _records(state)
    assert len(records) == 1
    record = json.loads((state / records[0]).read_text(encoding="utf-8"))
    assert record["state"] == "committed"
    assert record["committed"]["id"] == _identity(entry)
    assert record["committed"]["sha"] == _sha(entry.read_bytes())
    assert not [n for n in _names(state) if n.startswith(("stage", "retired"))]


@_REQUIRES_WIN32
def test_repeated_pre_pending_interruptions_cannot_accumulate_or_delete_a_foreign_entry(sandbox, root, state, checkout):
    # The residue of a crash after the fixed stage was created but before its pending record is written.
    state.mkdir(parents=True)
    stage = state / f"{ENTRY}.stage"
    stage.write_bytes(b"stage bytes with no record\r\n")
    foreign = root / ENTRY
    foreign.write_bytes(b"@echo off\r\ncaller entry, not ours\r\n")
    foreign_before = foreign.read_bytes()
    stage_before = stage.read_bytes()
    for _ in range(3):
        for action in ("OptIn", "OptOut"):
            result = _run(action, sandbox, root, state, checkout)
            assert result.returncode != 0
            assert "unattributed stage" in result.stderr
            assert stage.read_bytes() == stage_before
            assert foreign.read_bytes() == foreign_before
    assert _names(state) == {f"{ENTRY}.stage"}
    assert _records(state) == []


def test_unattributed_retired_object_at_fixed_name_fails_closed_and_is_untouched(sandbox, root, state, checkout):
    state.mkdir(parents=True)
    retired = state / f"{ENTRY}.retired"
    retired.write_bytes(b"prior object moved aside with no record\r\n")
    before = retired.read_bytes()
    result = _run("OptIn", sandbox, root, state, checkout)
    assert result.returncode != 0
    assert "unattributed retired object" in result.stderr
    assert retired.read_bytes() == before
    assert _names(root) == set()
    assert _names(state) == {f"{ENTRY}.retired"}


def test_fixed_stage_positively_owned_by_pending_identity_is_rolled_back_by_handle(sandbox, root, state, checkout):
    state.mkdir(parents=True)
    stage = state / f"{ENTRY}.stage"
    data = b"staged exactly as recorded\r\n"
    stage.write_bytes(data)
    _write_gen(state, 1, {
        "state": "pending", "op": "install", "committed": None, "retired": None,
        "next": {"id": _identity(stage), "sha": _sha(data), "stage": f"{ENTRY}.stage"},
    }, checkout)
    result = _run("OptIn", sandbox, root, state, checkout)
    assert result.returncode == 0, result.stderr
    assert "CREATED" in result.stdout
    assert not stage.exists()
    assert _names(root) == {ENTRY}


@_REQUIRES_WIN32
def test_fixed_stage_with_identity_mismatch_is_refused_and_untouched(sandbox, root, state, checkout):
    state.mkdir(parents=True)
    stage = state / f"{ENTRY}.stage"
    data = b"a different object than the record names\r\n"
    stage.write_bytes(data)
    _write_gen(state, 1, {
        "state": "pending", "op": "install", "committed": None, "retired": None,
        "next": {"id": "1:1", "sha": _sha(data), "stage": f"{ENTRY}.stage"},
    }, checkout)
    result = _run("OptIn", sandbox, root, state, checkout)
    assert result.returncode != 0
    assert stage.read_bytes() == data
    assert _names(root) == set()


@_REQUIRES_WIN32
def test_more_unverifiable_generation_files_than_the_limit_fail_closed(sandbox, root, state, checkout):
    state.mkdir(parents=True)
    for gen in range(1, 6):  # the limit is four
        (state / f"ownership-{gen:010d}.json").write_bytes(b"unverifiable")
    before = sorted(_names(state))
    result = _run("OptIn", sandbox, root, state, checkout)
    assert result.returncode != 0
    assert "unverifiable files" in result.stderr
    assert sorted(_names(state)) == before
    assert _names(root) == set()


def test_script_source_is_record_bound_ordered_and_has_no_pathname_mutation_or_bypass():
    """Static, deterministic: the record model, mutation order and Win32 surface are fixed by source text.

    - Install, update and removal each write a pending record before changing the Startup object.
    - Update claims the existing entry before any stage object is created or any record is written.
    - Deletion, rename and cleanup use handles, never pathnames; there is no overwrite or replace flag.
    - The Win32 surface is exactly six kernel32 calls, and there is no execution-policy, registry, task,
      service, or process surface.
    """
    text = SCRIPT.read_text(encoding="utf-8")
    assert "GetFolderPath('Startup')" in text
    assert "APPDATA" not in text
    assert "ExecutionPolicy" not in text
    assert not re.search(r"Remove-Item|Move-Item|\.Delete\(|\[IO\.File\]::Move|\[IO\.File\]::Delete|File\.Move|-Force|DeleteFile|MoveFileEx|ReplaceIfExists\s*=\s*(1|true)", text, re.IGNORECASE)
    externs = re.findall(r"extern\s+[\w\[\]]+\s+(\w+)\(", text)
    assert sorted(externs) == sorted([
        "CreateFileW", "ReadFile", "WriteFile", "FlushFileBuffers",
        "SetFileInformationByHandle", "GetFileInformationByHandleEx",
    ]), externs
    # Identity is FILE_ID_INFO (class 18) read through GetFileInformationByHandleEx. The legacy
    # BY_HANDLE_FILE_INFORMATION layout (FILETIME fields and a 64-bit index) is not used.
    assert "BY_HANDLE_FILE_INFORMATION" not in text
    assert "const int FileIdInfo = 18" in text
    # No object is ever created with delete-on-close: the OS flag cannot be cleared through
    # FILE_DISPOSITION_INFO, so every object that must persist is created without it.
    assert "FILE_FLAG_DELETE_ON_CLOSE" not in text
    assert "ClearDeleteOnClose" not in text
    creations = re.findall(r"CreateExclusive\(([^\n]*)", text)
    creations = [c for c in creations if "string path" not in c]  # skip the C# method signature
    assert len(creations) == 3, creations
    for call in creations:
        assert not call.rstrip().endswith(",$true)"), call
    # Fixed names: one stage and one retired object per entry, so repetition cannot accumulate them.
    assert '$StageName="$EntryName.stage"' in text
    assert '$RetiredName="$EntryName.retired"' in text
    update = text.index("function Update-Owned")
    claim = text.index("[MJobsStartupNative]::OpenObject($entry,$true)", update)
    stage = text.index("CreateExclusive($StagePath)", claim)
    pending = text.index("op='update'", stage)
    move_out = text.index("RenameTo($eh,$RetiredPath)", pending)
    stage_in = text.index("RenameTo($sh,$entry)", move_out)
    retired_mark = text.index("MarkDeleteOnClose($eh)", stage_in)
    assert update < claim < stage < pending < move_out < stage_in < retired_mark
    install = text.index("function Install-Owned")
    install_stage = text.index("CreateExclusive($StagePath)", install)
    install_pending = text.index("op='install'", install_stage)
    install_rename = text.index("RenameTo($sh,$entry)", install_pending)
    assert install < install_stage < install_pending < install_rename
    record_write = text.index("function Write-Record")
    assert text.index("CreateExclusive($path)", record_write) < text.index("MarkDeleteOnClose($h)", record_write)
    removal = text.index("op='remove'", text.index("'OptOut'"))
    removal_mark = text.index("MarkDeleteOnClose($eh)", removal)
    assert removal < removal_mark
    for banned in ("HKCU", "HKLM", "schtasks", "Register-ScheduledTask", "Start-Process", "Invoke-Item",
                   "New-Service", "Set-ItemProperty", "WScript.Shell"):
        assert not re.search(re.escape(banned), text, re.IGNORECASE), banned


# MJ-REF-027: optional per-user desktop watchdog line (default OFF).
@_REQUIRES_WIN32
def test_default_opt_in_has_no_watchdog_line(sandbox, root, state, checkout):
    assert _run("OptIn", sandbox, root, state, checkout).returncode == 0
    assert "desktop_watchdog" not in (root / ENTRY).read_text(encoding="ascii")


@_REQUIRES_WIN32
def test_include_watchdog_adds_user_session_line_and_opt_out_removes_it(sandbox, root, state, checkout):
    py = Path(sys.executable)
    result = _run("OptIn", sandbox, root, state, checkout, "-IncludeWatchdog", "-WatchdogPython", str(py))
    assert result.returncode == 0, result.stderr
    body = (root / ENTRY).read_text(encoding="ascii")
    lines = body.splitlines()
    assert "tools.maintenance.desktop_watchdog run --project mjobs --port 18700" in body
    assert str(py) in body and str(checkout) in body
    assert body.index("Start-MJobs.ps1") < body.index("desktop_watchdog")
    assert "ExecutionPolicy" not in body and "runas" not in body.lower() and "schtasks" not in body.lower()
    assert len(lines) == 4 and lines[-1].startswith('start "" /D ')
    assert _names(root) == {ENTRY}
    assert _latest_record(state)["committed"]["sha"] == _sha((root / ENTRY).read_bytes())
    assert _run("OptOut", sandbox, root, state, checkout).returncode == 0
    assert _names(root) == set()


@_REQUIRES_WIN32
@pytest.mark.parametrize("bad", ["relative-python.exe", "C:/nope/missing-python.exe", "C:/x&calc/python.exe"])
def test_include_watchdog_refuses_unsafe_or_missing_python_and_writes_nothing(sandbox, root, state, checkout, bad):
    result = _run("OptIn", sandbox, root, state, checkout, "-IncludeWatchdog", "-WatchdogPython", bad)
    assert result.returncode != 0
    assert list(root.iterdir()) == []


@_REQUIRES_WIN32
def test_include_watchdog_rejects_invalid_project_and_port(sandbox, root, state, checkout):
    py = str(Path(sys.executable))
    for extra in (("-WatchdogProject", "Bad;Project"), ("-WatchdogPort", "80")):
        result = _run("OptIn", sandbox, root, state, checkout, "-IncludeWatchdog", "-WatchdogPython", py, *extra)
        assert result.returncode != 0
    assert list(root.iterdir()) == []
