"""Sanitizer-limited fixed-code ACL diagnostics for one synthetic mock dry-run."""
import os
import subprocess
import sys
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect

from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.applications.preflight import latest_preflight
from tests.browser.test_mock_run_controls import MockRunBrowserHarness, ROOT
from tests.integration.test_spine import PROFILE
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


_WORKER = r'''
import contextlib, ctypes, io, json, os, stat, sys
from pathlib import Path
from services.applications import browser_profiles as profiles
from services.documents import private_storage as storage

APP_ROOT = Path(sys.argv[2]).resolve()
COOKIE_NAMES = ("Cookies", "Cookies-journal", "Cookies-shm", "Cookies-wal")

# Finite names from Chromium's GetLPACCapabilityNameForNetworkService at
# a52f3ba050d68f3815222129226d96b3a62da48c. This upstream comparison does not
# establish the capability name in the separately pinned Playwright binary;
# the coordinator's runtime manifest records Chromium 153.0.8010.12, rev 1243.
CHROMIUM_NETWORK_CAPABILITIES = {
    "lpacChromeCanaryNetworkSandbox": "FOREIGN_CHROMIUM_CHANNEL",
    "lpacChromeBetaNetworkSandbox": "FOREIGN_CHROMIUM_CHANNEL",
    "lpacChromeDevNetworkSandbox": "FOREIGN_CHROMIUM_CHANNEL",
    "lpacChromeStableNetworkSandbox": "FOREIGN_CHROMIUM_CHANNEL",
    "lpacChromeNetworkSandbox": "EXPECTED_CHROMIUM_UNKNOWN_CHANNEL",
    # ContentBrowserClient's upstream default, distinct from Chrome channel names.
    "lpacContentNetworkService": "CONTENT_DEFAULT",
}
CHROMIUM_CAPABILITY_SOURCE = (
    "https://chromium.googlesource.com/chromium/src/+/"
    "a52f3ba050d68f3815222129226d96b3a62da48c/chrome/browser/"
    "chrome_content_browser_client.cc"
)
CHROMIUM_CONTENT_DEFAULT_SOURCE = (
    "https://chromium.googlesource.com/chromium/src/+/"
    "8ca162103ebd3a969f2a2fa708701951be27b2e0/content/public/browser/"
    "content_browser_client.cc"
)

def derive_chromium_capability_sids():
    """Derive only Chromium's six published network names; never expose SIDs."""
    if os.name != "nt":
        return {}, "UNAVAILABLE"
    from ctypes import wintypes
    try:
        security = ctypes.WinDLL("kernelbase", use_last_error=True)
        derive = security.DeriveCapabilitySidsFromName
        derive.argtypes = [
            wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)),
            ctypes.POINTER(wintypes.DWORD),
        ]
        derive.restype = wintypes.BOOL
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        local_free = kernel.LocalFree
        local_free.argtypes = [wintypes.HLOCAL]
        local_free.restype = wintypes.HLOCAL
    except (AttributeError, OSError):
        return {}, "UNAVAILABLE"

    derived = {}
    for name, label in CHROMIUM_NETWORK_CAPABILITIES.items():
        groups = ctypes.POINTER(ctypes.c_void_p)()
        group_count = wintypes.DWORD()
        capabilities = ctypes.POINTER(ctypes.c_void_p)()
        capability_count = wintypes.DWORD()
        ok = False
        try:
            ok = bool(derive(name, ctypes.byref(groups), ctypes.byref(group_count),
                             ctypes.byref(capabilities), ctypes.byref(capability_count)))
            if not ok or group_count.value > 64 or capability_count.value > 64:
                continue
            for index in range(capability_count.value):
                address = capabilities[index]
                if not address:
                    continue
                header = ctypes.string_at(address, 2)
                count = header[1]
                if header[0] == 1 and count <= 15:
                    derived[ctypes.string_at(address, 8 + 4 * count)] = label
        except (OSError, ValueError, ctypes.ArgumentError):
            continue
        finally:
            # Microsoft documents LocalFree for each returned SID and each array.
            if group_count.value <= 64:
                for index in range(group_count.value):
                    if groups and groups[index]:
                        local_free(groups[index])
            if capability_count.value <= 64:
                for index in range(capability_count.value):
                    if capabilities and capabilities[index]:
                        local_free(capabilities[index])
            if groups:
                local_free(groups)
            if capabilities:
                local_free(capabilities)
    return derived, "AVAILABLE" if derived else "UNAVAILABLE"

CHROMIUM_CAPABILITY_SIDS, CAPABILITY_DERIVATION = derive_chromium_capability_sids()
last_ace_metadata = []

def classify_observed_identity(sid):
    known = CHROMIUM_CAPABILITY_SIDS.get(sid)
    if known:
        return known
    if classify_sid(sid) == "CAPABILITY":
        return "UNKNOWN_CAPABILITY"
    return classify_sid(sid)

def classify_rights(mask):
    if mask == 0xF0000100:  # GENERIC_READ|WRITE|EXECUTE|DELETE from upstream grant.
        return "CHROMIUM_NETWORK_GRANT"
    if mask == 0x10000000:
        return "GENERIC_ALL"
    if mask == 0x001F01FF:
        return "FILE_ALL_ACCESS"
    if mask == 0x80000000:
        return "GENERIC_READ"
    if mask == 0x40000000:
        return "GENERIC_WRITE"
    return "OTHER_MASK"

def classify_path(raw_path):
    if raw_path is None:
        return "UNKNOWN_PATH"
    try:
        target = Path(raw_path).absolute()
        root = APP_ROOT.absolute()
        rel = target.relative_to(root)
    except (OSError, ValueError):
        return "OUTSIDE_APP_ROOT"
    parts = rel.parts
    if not parts:
        return "APP_ROOT"
    if parts == ("browser-profile-selection.json",):
        return "SELECTION_FILE"
    if parts[0] != "browser-profile":
        return "OTHER_APP_PATH"
    if len(parts) == 1:
        return "PICKED_PROFILE"
    tail = parts[1:]
    if tail[0] != "Default":
        if len(tail) == 1:
            return "PICKED_PROFILE"
        tail = tail[1:]
    if tail == ("Default",):
        return "DEFAULT_DIR"
    if tail == ("Default", "Network"):
        return "DEFAULT_NETWORK_DIR"
    if ((len(tail) == 3 and tail[:2] == ("Default", "Network") and tail[2] in COOKIE_NAMES)
            or (len(tail) == 2 and tail[0] == "Default" and tail[1] in COOKIE_NAMES)):
        return "KNOWN_COOKIE_FILE"
    return "OTHER_PROFILE_PATH"

def classify_sid(sid):
    if not isinstance(sid, (bytes, bytearray)) or len(sid) < 8 or sid[0] != 1:
        return "INVALID_SID"
    count = sid[1]
    if count > 15 or len(sid) != 8 + 4 * count:
        return "INVALID_SID"
    authority = int.from_bytes(sid[2:8], "big")
    subs = [int.from_bytes(sid[8 + 4 * i:12 + 4 * i], "little") for i in range(count)]
    if authority == 1:
        return "BUILTIN_WORLD"
    if authority == 3:
        return "CREATOR_AUTHORITY"
    if authority == 5:
        if subs == [18]:
            return "NT_SYSTEM"
        if subs == [32, 544]:
            return "BUILTIN_ADMIN"
        if (subs and subs[0] == 32) or subs in ([1], [2], [4], [11]):
            return "USER_GROUP"
        if subs and subs[0] in (12, 33):
            return "RESTRICTED_NT"
        if subs and subs[0] == 80:
            return "NT_SERVICE"
        if subs and subs[0] == 21:
            return "LOCAL_OR_DOMAIN_ACCOUNT"
        return "OTHER_NT_SID"
    if authority == 15:
        if subs and subs[0] == 2:
            return "APPLICATION_PACKAGE"
        if subs and subs[0] == 3:
            return "CAPABILITY"
        return "OTHER_APP_PKG_SID"
    return "OTHER_SID"

def inherit_tag(flags):
    tags = []
    if flags & 0x01:
        tags.append("OI")
    if flags & 0x02:
        tags.append("CI")
    if flags & 0x04:
        tags.append("NP")
    if flags & 0x08:
        tags.append("IO")
    return "_".join(tags) if tags else "NON_INHERITING"

def probe_handle_rejection(raw_path, *, expected_dir):
    target = Path(raw_path).absolute()
    if os.name != "nt":
        if target.is_symlink():
            return "REPARSE_OR_NO_FOLLOW"
        try:
            st = target.lstat()
        except PermissionError:
            return "ACCESS_DENIAL"
        except OSError:
            return "OPEN_FAILED"
        if bool(stat.S_ISDIR(st.st_mode)) != expected_dir:
            return "WRONG_ENTRY_TYPE"
        return "POSIX_MODE_OR_TYPE"
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    invalid = ctypes.c_void_p(-1).value
    flags = 0x00200000 | (0x02000000 if expected_dir else 0)
    handle = create_file(str(target), 0x00020080, 0x7, None, 3, flags, None)
    handle_value = getattr(handle, "value", handle)
    if handle_value is None or handle_value == invalid:
        err = ctypes.get_last_error()
        if err in (5, 1314):
            return "ACCESS_DENIAL"
        if err == 32:
            return "SHARING_VIOLATION"
        if err in (2, 3):
            return "PATH_NOT_FOUND"
        return "OPEN_FAILED"
    try:
        class ATTR_TAG(ctypes.Structure):
            _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]
        info = ATTR_TAG()
        get_info = kernel.GetFileInformationByHandleEx
        get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        get_info.restype = wintypes.BOOL
        if not get_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            return "ACCESS_DENIAL"
        if info.attributes & 0x400:
            return "REPARSE_OR_NO_FOLLOW"
        if bool(info.attributes & 0x10) != expected_dir:
            return "WRONG_ENTRY_TYPE"
        return "REPARSE_OR_CONFINEMENT"
    finally:
        close_handle = kernel.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        close_handle(handle)

def policy_diagnose(owner, trustees, *, current_user_sid, system_sid,
                    administrators_sid, creator_owner_sid, directory):
    allowed = {current_user_sid, system_sid, administrators_sid}
    sid_classes = []
    ace_details = []
    def add_sid(label):
        if label not in sid_classes:
            sid_classes.append(label)
    owner_cls = classify_sid(owner)
    owner_ok = bool(owner and owner in allowed)
    if not owner_ok:
        add_sid(owner_cls)
    user_granted = False
    reasons = []
    for ace_index, (ace_type, flags, sid) in enumerate(trustees):
        inherited = bool(flags & 0x10)
        scope = "INHERITED" if inherited else "EXPLICIT"
        inh = inherit_tag(flags)
        scls = classify_observed_identity(sid)
        metadata = last_ace_metadata[ace_index] if ace_index < len(last_ace_metadata) else {}
        rights = metadata.get("rights", "UNKNOWN_MASK")
        ace_kind = metadata.get("ace_kind", "UNKNOWN_ACE")
        object_kind = "DIRECTORY" if directory else "FILE"
        if ace_type == 1:
            add_sid(scls)
            reasons.append(f"{scope}_DENY_ACE")
            ace_details.append(f"{scope}-{inh}-{scls}-{rights}-DENY-{ace_kind}-{object_kind}")
            continue
        inherit_only = bool(flags & 0x08)
        if (directory and ace_type == 0 and inherit_only
                and sid == creator_owner_sid and flags & 0x03):
            continue
        if ace_type != 0 or sid not in allowed:
            add_sid(scls)
            reasons.append(f"{scope}_UNTRUSTED_ACE")
            ace_details.append(f"{scope}-{inh}-{scls}-{rights}-ALLOW-{ace_kind}-{object_kind}")
            continue
        if not inherit_only and sid == current_user_sid:
            user_granted = True
    if not owner_ok:
        primary = f"NON_PRIVATE_OWNER-{owner_cls}"
    elif reasons:
        primary = reasons[0]
    elif not user_granted:
        primary = "CURRENT_USER_ALLOW_MISSING"
    else:
        primary = "PRIVATE_OK"
    return primary, owner_cls, sid_classes, ace_details

def new_phase_state():
    return {
        "events": [],
        "failed_path": None,
        "reason": None,
        "owner_cls": None,
        "sid_classes": [],
        "ace_details": [],
        "acl_entered": False,
        "outcome": "NOT_RUN",
    }

phases = {
    "BEFORE_LAUNCH": new_phase_state(),
    "AFTER_CLOSE": new_phase_state(),
    "POST_CLOSE_TREE": new_phase_state(),
}
current_phase = None

def mark(code):
    if current_phase is None:
        return
    ev = phases[current_phase]["events"]
    if len(ev) < 64:
        ev.append(code)

def record_failure(path_class, reason, sid_classes=(), owner_cls=None, ace_details=()):
    if current_phase is None:
        return
    state = phases[current_phase]
    if state["failed_path"] is None and path_class is not None:
        state["failed_path"] = path_class
    if state["reason"] is None and reason is not None:
        state["reason"] = reason
    if state["owner_cls"] is None and owner_cls is not None:
        state["owner_cls"] = owner_cls
    for label in sid_classes:
        if label not in state["sid_classes"]:
            state["sid_classes"].append(label)
    for detail in ace_details:
        if detail not in state["ace_details"] and len(state["ace_details"]) < 8:
            state["ace_details"].append(detail)

orig_unalias = profiles._unalias
def obs_unalias(path):
    try:
        return orig_unalias(path)
    except BaseException:
        pcls = classify_path(path)
        mark(f"UNALIAS_REJECTED-{pcls}")
        record_failure(pcls, "REPARSE_OR_NO_FOLLOW")
        raise
profiles._unalias = obs_unalias

orig_dacl = storage._dacl_sid_sets
def obs_dacl(handle):
    try:
        return orig_dacl(handle)
    except BaseException:
        mark("DACL_READ_REJECTED")
        record_failure(None, "ACCESS_DENIAL_OR_QUERY")
        raise
storage._dacl_sid_sets = obs_dacl

orig_desc = storage._parse_self_relative_descriptor
def obs_desc(descriptor):
    try:
        return orig_desc(descriptor)
    except BaseException:
        mark("DESCRIPTOR_LAYOUT_REJECTED")
        record_failure(None, "DESCRIPTOR_LAYOUT_REJECTED")
        raise
storage._parse_self_relative_descriptor = obs_desc

orig_aces = storage._parse_acl_ace_sids
def obs_aces(*args, **kwargs):
    global last_ace_metadata
    try:
        trustees = orig_aces(*args, **kwargs)
        read_range = kwargs.get("read_range")
        if read_range is None and len(args) > 4:
            read_range = args[4]
        metadata = []
        offset = 8
        for ace_type, flags, _sid in trustees:
            header = read_range(offset, 4)
            size = int.from_bytes(header[2:4], "little")
            mask = int.from_bytes(read_range(offset + 4, 4), "little")
            metadata.append({
                "rights": classify_rights(mask),
                "ace_kind": "ALLOW" if ace_type == 0 else "DENY",
            })
            offset += size
        last_ace_metadata = metadata
        return trustees
    except BaseException:
        last_ace_metadata = []
        mark("ACE_SHAPE_REJECTED")
        record_failure(None, "ACE_SHAPE_OR_BOUNDS_REJECTED")
        raise
storage._parse_acl_ace_sids = obs_aces

orig_policy = storage.verify_acl_policy
def obs_policy(owner, trustees, **kwargs):
    ok = orig_policy(owner, trustees, **kwargs)
    if ok:
        mark("POLICY_OK")
        return True
    reason, owner_cls, sids, details = policy_diagnose(owner, trustees, **kwargs)
    mark(f"POLICY_{reason}")
    record_failure(None, reason, sids, owner_cls=owner_cls, ace_details=details)
    return False
storage.verify_acl_policy = obs_policy

orig_check_acl = storage._check_acl
def obs_check_acl(*args, **kwargs):
    if current_phase is not None:
        phases[current_phase]["acl_entered"] = True
    try:
        return orig_check_acl(*args, **kwargs)
    except BaseException:
        mark("ACL_CHECK_REJECTED")
        raise
storage._check_acl = obs_check_acl

orig_req_dir = storage.require_private_directory
def obs_req_dir(path):
    pcls = classify_path(path)
    if current_phase is not None:
        phases[current_phase]["acl_entered"] = False
    try:
        return orig_req_dir(path)
    except BaseException:
        reason = None
        if current_phase is not None and not phases[current_phase]["acl_entered"]:
            reason = probe_handle_rejection(path, expected_dir=True)
        mark(f"DIR_REJECTED-{pcls}")
        record_failure(pcls, reason or "DIR_ACL_REJECTED")
        raise
storage.require_private_directory = obs_req_dir

orig_req_file = storage.require_private_file_path
def obs_req_file(path, *, expected_root):
    pcls = classify_path(path)
    if current_phase is not None:
        phases[current_phase]["acl_entered"] = False
    try:
        return orig_req_file(path, expected_root=expected_root)
    except BaseException:
        reason = None
        if current_phase is not None and not phases[current_phase]["acl_entered"]:
            reason = probe_handle_rejection(path, expected_dir=False)
        mark(f"FILE_REJECTED-{pcls}")
        record_failure(pcls, reason or "FILE_ACL_REJECTED")
        raise
storage.require_private_file_path = obs_req_file

orig_profile_path = profiles.browser_profile_path
def obs_profile_path(root, *, initialize=False):
    global current_phase
    phase = "BEFORE_LAUNCH" if initialize else "AFTER_CLOSE"
    current_phase = phase
    mark(f"{phase}_ENTER")
    try:
        res = orig_profile_path(root, initialize=initialize)
    except BaseException:
        phases[phase]["outcome"] = "REJECTED"
        mark(f"{phase}_REJECTED")
        raise
    phases[phase]["outcome"] = "PRIVATE_OK"
    mark(f"{phase}_OK")
    return res
profiles.browser_profile_path = obs_profile_path

def inspect_post_close_tree():
    global current_phase
    profile_root = APP_ROOT / "browser-profile"
    sel_file = APP_ROOT / "browser-profile-selection.json"
    picked = profile_root
    if sel_file.is_file():
        try:
            name = json.loads(sel_file.read_text(encoding="utf-8")).get("name")
            if isinstance(name, str) and name != "default":
                picked = profile_root / name
        except (OSError, ValueError):
            pass
    entries = []
    targets = [
        ("PICKED_PROFILE", picked, True),
        ("DEFAULT_DIR", picked / "Default", True),
        ("DEFAULT_NETWORK_DIR", picked / "Default" / "Network", True),
    ]
    for base in (picked / "Default" / "Network", picked / "Default"):
        for cname in COOKIE_NAMES:
            targets.append(("KNOWN_COOKIE_FILE", base / cname, False))
    for label, target, is_dir in targets:
        try:
            target.lstat()
        except FileNotFoundError:
            if label != "KNOWN_COOKIE_FILE":
                entries.append(f"{label}-ABSENT")
            continue
        except OSError:
            entries.append(f"{label}-LSTAT_ERR")
            continue
        phases["POST_CLOSE_TREE"] = new_phase_state()
        current_phase = "POST_CLOSE_TREE"
        try:
            if is_dir:
                obs_req_dir(target)
            else:
                obs_req_file(target, expected_root=picked)
            entries.append(f"{label}-PRIVATE_OK")
        except (OSError, ValueError):
            st = phases["POST_CLOSE_TREE"]
            owner = st["owner_cls"] or "UNKNOWN_OWNER"
            reason = st["reason"] or "REJECTED"
            aces = "|".join(st["ace_details"]) or "NONE"
            entries.append(f"{label}-REJECTED-{owner}-{reason}-{aces}")
    return entries or ["NONE"]

from workers.tasks import execute_operation
op_status = "OPERATION_EXCEPTION"
try:
    with contextlib.redirect_stdout(io.StringIO()):
        res = execute_operation(sys.argv[1])
    if isinstance(res, dict) and res.get("status") == "COMPLETED":
        op_status = "OPERATION_COMPLETED"
    elif isinstance(res, dict) and res.get("status") == "BLOCKED":
        op_status = "OPERATION_BLOCKED"
    else:
        op_status = "OPERATION_OTHER"
except BaseException:
    pass

tree_summary = ["NOT_RUN"]
if op_status == "OPERATION_COMPLETED":
    try:
        obs_profile_path(APP_ROOT, initialize=False)
    except (OSError, ValueError):
        pass
    tree_summary = inspect_post_close_tree()

def fmt_phase(name):
    s = phases[name]
    path = s["failed_path"] or "NONE"
    reason = s["reason"] or ("PRIVATE_OK" if s["outcome"] == "PRIVATE_OK" else "NONE")
    owner = s["owner_cls"] or "NONE"
    sids = ",".join(s["sid_classes"]) or "NONE"
    aces = "|".join(s["ace_details"]) or "NONE"
    return f"{name}={s['outcome']}:{path}:{reason}:{owner}:{sids}:{aces}"

all_events = phases["BEFORE_LAUNCH"]["events"] + phases["AFTER_CLOSE"]["events"]
print(
    "PROFILE_ACL_DIAG="
    + fmt_phase("BEFORE_LAUNCH")
    + ";"
    + fmt_phase("AFTER_CLOSE")
    + ";POST_CLOSE_TREE="
    + ",".join(tree_summary[:12])
    + ";OPERATION="
    + op_status
    + ";CAPABILITY_DERIVATION="
    + CAPABILITY_DERIVATION
    + ";EVENTS="
    + (",".join(all_events[:48]) or "NONE")
)
'''


class MockProfileAclDiagnostic156(MockRunBrowserHarness):
    """Run one fixture-only dry-run and expose sanitized ACL/path/SID codes."""

    def seed_workflow(self):
        discover(self.store, self.fixture, "fixture")
        self.job = next(row for row in self.store.jobs("fixture")
                        if row.get("requisition") == "B")
        self.app_id = prepare(self.store, self.job["id"], "fixture", self.root)

    def test_one_mock_dry_run_reports_sanitized_profile_acl_stage(self):
        if urlsplit(self.fixture).hostname != "127.0.0.1":
            self.fail("PROFILE_ACL_DIAG_FIXTURE_NOT_LOOPBACK")

        button = self.panel.get_by_role("button", name="Run dry-run", exact=True)
        expect(button).to_be_enabled()
        endpoint = f"{self.origin}/profiles/fixture/applications/{self.app_id}/mock-run"
        with self.page.expect_response(
                lambda response: response.request.method == "POST"
                and response.url == endpoint) as response_info:
            button.click()
        response = response_info.value
        if response.status != 202:
            self.fail("PROFILE_ACL_DIAG_QUEUE_REJECTED")
        operation_id = response.json().get("operation_id")
        if not isinstance(operation_id, str) or not operation_id:
            self.fail("PROFILE_ACL_DIAG_OPERATION_ID_MISSING")

        env = {
            **os.environ,
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.fixture,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "PYTHONUTF8": "1",
        }
        try:
            child = subprocess.run(
                [sys.executable, "-c", _WORKER, operation_id, str(self.root / self.app_id)],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=90,
            )
        except (OSError, subprocess.TimeoutExpired):
            self.fail("PROFILE_ACL_DIAG_WORKER_UNAVAILABLE")
        if child.returncode != 0:
            self.fail("PROFILE_ACL_DIAG_WORKER_EXIT_INVALID")
        lines = [line for line in child.stdout.splitlines()
                 if line.startswith("PROFILE_ACL_DIAG=")]
        if len(lines) != 1 or len(lines[0]) > 4096:
            self.fail("PROFILE_ACL_DIAG_MARKER_INVALID")
        marker = lines[0]
        self.assertRegex(marker, r"\APROFILE_ACL_DIAG=[A-Z0-9_:=,;|-]+\Z")
        for forbidden in (
            str(self.root),
            self.root.name,
            self.app_id,
            "S-1-",
            PROFILE["email"],
            PROFILE["name"],
            *(row["text"] for row in PROFILE["answers"] if len(row["text"]) > 4),
        ):
            self.assertNotIn(forbidden, marker)
        print(marker)

        posts = [row for row in self.posts if isinstance(row, dict)]
        if (len(posts) != 1 or posts[0].get("submit") is not False
                or self.counts().get("submit") != 0):
            self.fail("PROFILE_ACL_DIAG_SUBMIT_GUARD_FAILED")
        if self.external:
            self.fail("PROFILE_ACL_DIAG_EXTERNAL_ROUTE_BLOCKED")
        if ";OPERATION=OPERATION_BLOCKED;" not in marker:
            self.fail("PROFILE_ACL_DIAG_DRY_RUN_NOT_REVIEW_BLOCKED")
        application = self.store.application(self.app_id)
        if application["state"] != "REVIEW_REQUIRED":
            self.fail("PROFILE_ACL_DIAG_REVIEW_STATE_UNEXPECTED")
        preflight = latest_preflight(self.store, self.app_id)
        if (preflight["result"] != "UNKNOWN"
                or preflight["reason"] != "ANSWER_REVIEW_UNKNOWN_ANSWER"
                or preflight["answer_review"][0]["review_required"] is not True):
            self.fail("PROFILE_ACL_DIAG_REVIEW_GATE_MISSING")


if __name__ == "__main__":
    unittest.main()
