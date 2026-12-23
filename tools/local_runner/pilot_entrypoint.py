"""Single fail-closed orchestration entry point for an approved B1 pilot window.

No Docker or GitHub adapter, journal, or pinned-auth handle is created until the
owner receipt has been checked against the local HEAD, exact documents, and time.
The owner Approval argument must come from the separately controlled store.
"""
from __future__ import annotations

import argparse
import base64
import os
import ctypes
import hashlib
import json
import stat
from pathlib import Path
from typing import Callable

from tools.local_runner import pilot_adapters as adapters
from tools.local_runner import pilot_supervisor as supervisor
from tools.local_runner import pilot_qualification as qualification
from tools.local_runner import activation_receipts as core
from tools.local_runner.activation_receipts import ReceiptRefused


def _read_bounded(fd: int, limit: int) -> bytes:
    """Read one opened regular file through EOF, failing if it exceeds limit."""
    result = bytearray()
    while True:
        chunk = os.read(fd, min(65536, limit + 1 - len(result)))
        if not chunk:
            return bytes(result)
        result.extend(chunk)
        if len(result) > limit:
            raise ReceiptRefused("protected file size refused")


def _current_head() -> str:
    """Read the immutable source pin from the protected sealed install record."""
    loader = WindowsAdminApprovalLoader()
    loader.check_directories()
    path = loader.ROOT / "install-record.json"
    loader._checked(path, directory=False)
    fd = adapters._secure_open(path, os.O_RDONLY)
    try:
        raw = _read_bounded(fd, 8192)
    finally:
        os.close(fd)
    record = core.load_receipt(raw)
    head = record.get("source_commit")
    if not isinstance(head, str) or len(head) != 40 or any(c not in "0123456789abcdef" for c in head):
        raise ReceiptRefused("sealed source pin unavailable")
    return head


def _verified_tools() -> tuple[dict[str, str], dict[str, str]]:
    paths = {
        "git": Path(r"C:\Program Files\Git\cmd\git.exe"),
        "docker": Path(r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"),
        "gh": Path(r"C:\Program Files\GitHub CLI\gh.exe"),
    }
    loader = WindowsAdminApprovalLoader()
    loader.check_directories()
    _verify_protected_tree(loader.ROOT / "gh-config", loader)
    _verify_protected_tree(loader.ROOT / "docker-config", loader)
    manifest_path = loader.ROOT / "tool-hashes.json"
    loader._checked(manifest_path, directory=False)
    fd = adapters._secure_open(manifest_path, os.O_RDONLY)
    try:
        data = _read_bounded(fd, 8192)
    finally:
        os.close(fd)
    manifest = core.load_receipt(data)
    if set(manifest) != set(paths) or any(not isinstance(v, str) or len(v) != 64
                                          or any(c not in "0123456789abcdef" for c in v)
                                          for v in manifest.values()):
        raise ReceiptRefused("sealed tool manifest refused")
    digests = {}
    for name, path in paths.items():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ReceiptRefused("sealed tool path refused")
        fd = adapters._secure_open(path, os.O_RDONLY)
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise ReceiptRefused("sealed tool path changed")
            digest_state = hashlib.sha256()
            while chunk := os.read(fd, 1024 * 1024):
                digest_state.update(chunk)
            digest = digest_state.hexdigest()
        finally:
            os.close(fd)
        if digest != manifest[name]:
            raise ReceiptRefused("sealed tool hash changed")
        digests[name] = str(path)
    safe_path = os.pathsep.join([str(Path(r"C:\Windows\System32")),
                                 str(Path(r"C:\Windows")),
                                 str(Path(r"C:\Program Files\Git\cmd")),
                                 str(Path(r"C:\Program Files\Docker\Docker\resources\bin")),
                                 str(Path(r"C:\Program Files\GitHub CLI"))])
    env = {"PATH": safe_path, "SYSTEMROOT": r"C:\Windows", "WINDIR": r"C:\Windows",
           "DOCKER_CONFIG": str(loader.ROOT / "docker-config"),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "NUL",
           "GIT_TERMINAL_PROMPT": "0"}
    return digests, env


def _verify_protected_tree(root: Path, loader: "WindowsAdminApprovalLoader") -> None:
    loader._checked(root, directory=True)
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            raise ReceiptRefused("protected config unavailable") from None
        for entry in entries:
            child = Path(entry.path)
            is_directory = entry.is_dir(follow_symlinks=False)
            loader._checked(child, directory=is_directory)
            if is_directory:
                pending.append(child)


def _make_adapters(auth_config: Path, journal_path: Path,
                   verified: tuple[dict[str, str], dict[str, str]] | None = None):
    tools, env = verified or _verified_tools()
    return (adapters.Docker(executable=tools["docker"], env=env),
            adapters.RootWriter(executable=tools["docker"], env=env),
            adapters.GitHub(auth_config=auth_config, executable=tools["gh"], env=env),
            adapters.Journal(journal_path), adapters.Clock())


class WindowsAdminApprovalLoader:
    """Single-use owner approval from the fixed admin-owned install tree.

    ACL inspection uses the Windows security descriptor API. If it cannot prove
    the owner and write principals for the install directories and files, it refuses.
    """
    ROOT = Path(r"C:\Program Files\M-TechLabs\MJobs\B1Pilot\sealed")
    APPROVAL = ROOT / "approval.json"
    CONSUMED = ROOT / "consumed"
    _TRUSTED_SIDS = {"S-1-5-18", "S-1-5-32-544"}  # SYSTEM, built-in Administrators
    _TRUSTED_INSTALLER = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
    _WRITE_MASK = 0x000D0156 | 0x40000000 | 0x10000000

    def _acl_ok(self, path: Path, *, windows_servicing_parent: bool = False) -> bool:
        """Reject non-admin owners and any non-admin allow ACE with write rights."""
        if os.name != "nt":
            return False
        import ctypes
        from ctypes import wintypes
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        descriptor = ctypes.c_void_p()
        owner = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        get_info = advapi.GetNamedSecurityInfoW
        get_info.argtypes = [wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
                             ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                             ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                             ctypes.POINTER(ctypes.c_void_p)]
        get_info.restype = wintypes.DWORD
        try:
            status = get_info(str(path), 1, 0x1 | 0x4, ctypes.byref(owner), None,
                              ctypes.byref(dacl), None, ctypes.byref(descriptor))
            if status != 0 or not owner.value or not dacl.value:
                return False
            sid_text = wintypes.LPWSTR()
            if not advapi.ConvertSidToStringSidW(owner, ctypes.byref(sid_text)):
                return False
            try:
                owners = self._TRUSTED_SIDS | ({self._TRUSTED_INSTALLER}
                                                if windows_servicing_parent else set())
                if sid_text.value not in owners:
                    return False
            finally:
                kernel.LocalFree(sid_text)
            present, defaulted = wintypes.BOOL(), wintypes.BOOL()
            acl = ctypes.c_void_p()
            if not advapi.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present),
                                                     ctypes.byref(acl), ctypes.byref(defaulted)):
                return False
            if not present.value or not acl.value:
                return False
            class AclInfo(ctypes.Structure):
                _fields_ = [("AceCount", wintypes.DWORD), ("AclBytesInUse", wintypes.DWORD),
                            ("AclBytesFree", wintypes.DWORD)]
            count = AclInfo()
            if not advapi.GetAclInformation(acl, ctypes.byref(count), ctypes.sizeof(count), 2):
                return False
            for index in range(count.AceCount):
                ace = ctypes.c_void_p()
                if not advapi.GetAce(acl, index, ctypes.byref(ace)):
                    return False
                header = ctypes.string_at(ace, 8)
                ace_type, _flags, _size, mask = header[0], header[1], int.from_bytes(header[2:4], "little"), int.from_bytes(header[4:8], "little")
                if ace_type not in (0, 5, 9, 11) or not (mask & self._WRITE_MASK):
                    continue
                sid_ptr = ace.value + 8
                if ace_type in (5, 11):  # object ACEs have GUID fields before SID
                    object_flags = int.from_bytes(ctypes.string_at(ace.value + 8, 4), "little")
                    sid_ptr += 4 + (16 if object_flags & 1 else 0) + (16 if object_flags & 2 else 0)
                sid = ctypes.c_void_p(sid_ptr)
                text_sid = wintypes.LPWSTR()
                if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(text_sid)):
                    return False
                try:
                    writers = self._TRUSTED_SIDS | ({self._TRUSTED_INSTALLER}
                                                    if windows_servicing_parent else set())
                    if text_sid.value not in writers:
                        return False
                finally:
                    kernel.LocalFree(text_sid)
            return True
        except (AttributeError, OSError, ValueError):
            return False
        finally:
            if descriptor.value:
                kernel.LocalFree(descriptor)

    def _checked(self, path: Path, *, directory: bool,
                 windows_servicing_parent: bool = False) -> os.stat_result:
        info = path.lstat()
        attrs = getattr(info, "st_file_attributes", 0)
        if attrs & 0x400 or stat.S_ISLNK(info.st_mode):
            raise ReceiptRefused("approval path link refused")
        if directory != stat.S_ISDIR(info.st_mode) or (not directory and not stat.S_ISREG(info.st_mode)):
            raise ReceiptRefused("approval path type refused")
        if not self._acl_ok(path, windows_servicing_parent=windows_servicing_parent):
            raise ReceiptRefused("approval ACL refused")
        return info

    def check_directories(self) -> None:
        self._checked(Path(r"C:\Program Files"), directory=True,
                      windows_servicing_parent=True)
        for folder in (self.ROOT.parent.parent.parent, self.ROOT.parent.parent,
                       self.ROOT.parent, self.ROOT, self.CONSUMED):
            self._checked(folder, directory=True)

    def consume(self, *, current_head: str, run_id: int, documents_sha256: str,
                now: float) -> tuple[bytes, core.Approval]:
        if os.name != "nt":
            raise ReceiptRefused("Windows owner approval store required")
        try:
            self.check_directories()
            before = self._checked(self.APPROVAL, directory=False)
            fd = adapters._secure_open(self.APPROVAL, os.O_RDONLY)
            try:
                opened = os.fstat(fd)
                if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                    raise ReceiptRefused("approval file changed")
                raw = _read_bounded(fd, 65536)
            finally:
                os.close(fd)
            if len(raw) > 65536:
                raise ReceiptRefused("approval size refused")
            record = core.load_receipt(raw)
            if set(record) != {"approval_receipt", "approval"}:
                raise ReceiptRefused("owner approval schema refused")
            receipt_bytes = json.dumps(record["approval_receipt"], sort_keys=True,
                                       separators=(",", ":")).encode("ascii")
            approval_row = record["approval"]
            approval = core.Approval(approval_row["kind"], approval_row["receipt_sha256"])
            target = self.CONSUMED / (hashlib.sha256(raw).hexdigest() + ".consumed")
            if target.exists() or target.is_symlink():
                raise ReceiptRefused("owner approval already consumed")
            self._checked(self.APPROVAL, directory=False)
            self._checked(self.CONSUMED, directory=True)
            move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
            move.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
            move.restype = ctypes.c_int
            if not move(str(self.APPROVAL), str(target), 0x8):  # MOVEFILE_WRITE_THROUGH, no replace
                raise ReceiptRefused("durable approval consume failed")
            self._checked(target, directory=False)
            return receipt_bytes, approval
        except ReceiptRefused:
            raise
        except (OSError, KeyError, TypeError, ValueError):
            raise ReceiptRefused("owner approval store unavailable") from None


def _run_approved_window(*, documents: supervisor.Documents, run_id: int,
                         approval_loader: supervisor.WindowApprovalLoader,
                         consumed_directory: Path, auth_config: Path,
                         journal_path: Path, adapter_factory: Callable | None = None,
                         head_provider: Callable[[], str] | None = None,
                         clock=None, elevated_check=supervisor.process_is_elevated) -> dict:
    """Dependency-injected test seam; production callers use run_approved_window."""
    if not elevated_check():
        raise ReceiptRefused("elevated administrator process required")
    active_clock = clock or adapters.Clock()
    head = (head_provider or _current_head)()
    return supervisor.run_window(
        documents, run_id=run_id, approval_loader=approval_loader, current_head=head,
        adapter_factory=lambda: (adapter_factory or _make_adapters)(auth_config, journal_path),
        clock=active_clock, consumed_directory=consumed_directory,
        elevated_check=elevated_check)


def run_approved_window(documents: supervisor.Documents, run_id: int) -> dict:
    """Production route uses only fixed install paths and the Windows trust root."""
    if not supervisor.process_is_elevated():
        raise ReceiptRefused("elevated administrator process required")
    root = WindowsAdminApprovalLoader.ROOT
    verified = _verified_tools()
    return _run_approved_window(
        documents=documents, run_id=run_id, approval_loader=WindowsAdminApprovalLoader(),
        consumed_directory=root / "consumed", auth_config=root / "gh-config",
        journal_path=root / "pilot-journal.jsonl",
        head_provider=_current_head,
        adapter_factory=lambda _auth, _journal: _make_adapters(_auth, _journal, verified))


def run_readiness(documents: supervisor.Documents, run_id: int) -> dict:
    """Read-only readiness observation. Consumes no approval and registers nothing."""
    if not supervisor.process_is_elevated():
        raise ReceiptRefused("elevated administrator process required")
    root = WindowsAdminApprovalLoader.ROOT
    tools, env = _verified_tools()
    docker = adapters.Docker(executable=tools["docker"], env=env)
    github = adapters.GitHub(auth_config=root / "gh-config", executable=tools["gh"], env=env)
    return qualification.check_readiness(
        documents, run_id=run_id, docker=docker, github=github,
        consumed_directory=root / "consumed")


def _load_installed_documents() -> supervisor.Documents:
    loader = WindowsAdminApprovalLoader()
    loader.check_directories()
    path = loader.ROOT / "documents.json"
    before = loader._checked(path, directory=False)
    fd = adapters._secure_open(path, os.O_RDONLY)
    try:
        current = os.fstat(fd)
        if (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino):
            raise ReceiptRefused("installed documents changed")
        raw = _read_bounded(fd, 1024 * 1024)
    finally:
        os.close(fd)
    if len(raw) > 1024 * 1024:
        raise ReceiptRefused("installed documents size refused")
    row = core.load_receipt(raw)
    byte_fields = ("binding", "ownership", "release", "config", "input_receipt")
    approval_fields = ("binding_approval", "ownership_approval", "release_approval", "config_approval")
    if set(row) != set(byte_fields) | set(approval_fields) | {"input_result"}:
        raise ReceiptRefused("installed documents schema refused")
    try:
        values = {name: base64.b64decode(row[name], validate=True) for name in byte_fields}
        approvals = {name: core.Approval(row[name]["kind"], row[name]["receipt_sha256"])
                     for name in approval_fields}
        if not isinstance(row["input_result"], dict):
            raise ValueError
        return supervisor.Documents(**values, **approvals, input_result=row["input_result"])
    except (TypeError, KeyError, ValueError):
        raise ReceiptRefused("installed documents malformed") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one owner-approved B1 pilot window")
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--readiness-only", action="store_true",
                        help="read-only readiness check; consumes no approval")
    args = parser.parse_args(argv)
    documents = _load_installed_documents()
    if args.readiness_only:
        result = run_readiness(documents, args.run_id)
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
        return 0 if result.get("status") == qualification.STATUS else 1
    result = run_approved_window(documents, args.run_id)
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0 if result.get("status") == "COMPLETED_UNPROVEN" else 1


if __name__ == "__main__":
    raise SystemExit(main())
