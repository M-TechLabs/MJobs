"""Bounded, content-minimizing browser failure diagnostics for local automation."""
import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import inspect
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import time
from urllib.parse import urlsplit, urlunsplit

from packages.domain.sync_bounds import BoundedCallPool, BoundedCallTimeout
from services.applications.browser_capture import capture_redacted_screenshot
from services.documents.private_storage import (
    create_private_directory,
    require_private_directory,
    restrict_directory_path_to_current_user,
    restrict_file_descriptor_to_current_user,
)


CAPTURE_RETENTION_DAYS = 30
MAX_CAPTURES_PER_APPLICATION = 20
MAX_DIAGNOSTIC_EVENTS = 50
MAX_SCREENSHOT_BYTES = 5 * 1024 * 1024
SCREENSHOT_TIMEOUT_MS = 2000
DOM_TIMEOUT_MS = 300
FILESYSTEM_OPERATION_TIMEOUT_SECONDS = 2.0
FILESYSTEM_CLEANUP_TIMEOUT_SECONDS = 0.25
MAX_FILESYSTEM_TREE_ENTRIES = 1024
MAX_PRUNE_SCAN_ENTRIES = 1024
MAX_PRUNE_REMOVALS = 256
_FILESYSTEM_POOL = BoundedCallPool("mjobs-debug-capture-fs", max_workers=16)
MAX_DOM_NODES = 160
MAX_DOM_DEPTH = 8
MAX_DOM_BYTES = 8192
# Bound the document-derived CDP value before it crosses into the driver. This
# is separate from the retained JSON cap and does not bound all CDP metadata.
MAX_DOM_REPLY_BYTES = 32768
_ATTEMPT_RE = re.compile(r"^[a-f0-9]{32}$")
_SAFE_ERROR_TYPE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_FINGERPRINT_KEY = secrets.token_bytes(32)
_MAX_MESSAGE_BYTES = 65536
_ALLOWED_STEPS = {
    "NAVIGATE", "DETECT_FORM", "FILL_CONTACT", "FILL_LOCATION", "UPLOAD_RESUME",
    "ANSWER_STANDARD", "ANSWER_CUSTOM", "VALIDATE", "UPLOAD_SUPPORTING_DOCUMENTS",
    "MANUAL_AUTH_NAVIGATE", "MANUAL_AUTH_WAIT",
    "STOP_BEFORE_SUBMIT", "POLICY_GATE", "SUBMIT", "VERIFY_CONFIRMATION",
    "RECONCILE_CONFIRMATION", "CHALLENGE_DETECTED", "UNKNOWN",
}
_ALLOWED_SOURCES = {"console", "pageerror", "requestfailed"}
_ALLOWED_ELEMENTS = frozenset((
    "html", "head", "body", "main", "header", "footer", "nav", "section", "article",
    "aside", "div", "span", "p", "h1", "h2", "h3", "h4", "h5", "h6", "form",
    "fieldset", "legend", "label", "input", "textarea", "select", "option", "optgroup",
    "button", "a", "ul", "ol", "li", "table", "thead", "tbody", "tr", "th", "td",
    "details", "summary", "dialog", "iframe", "img", "canvas", "svg", "video",
))
_ALLOWED_ROLES = frozenset((
    "alert", "alertdialog", "button", "checkbox", "combobox", "dialog", "document",
    "form", "group", "heading", "link", "list", "listbox", "listitem", "main",
    "navigation", "option", "progressbar", "radio", "radiogroup", "region", "search",
    "searchbox", "slider", "spinbutton", "status", "switch", "tab", "table", "tablist",
    "tabpanel", "textbox", "tree", "treeitem",
))


# Execute only in a fresh Chromium isolated world: page scripts must not be
# able to replace DOM getters, Set/JSON, or array methods used by diagnostics.
# Visit a fixed prefix through sibling pointers, never materialize children,
# text, HTML, values, arbitrary attributes, subframes, or shadow roots.
_DOM_CAPTURE_SCRIPT = """(() => {
  const tags = new Set(TAGS);
  const roles = new Set(ROLES);
  const root = {nodeType: 9, children: []};
  const stack = [{next: document.firstChild, depth: 0, children: root.children}];
  let visited = 1;
  let truncated = false;
  while (stack.length && visited < NODE_LIMIT) {
    const level = stack[stack.length - 1];
    const node = level.next;
    if (!node) { stack.pop(); continue; }
    level.next = node.nextSibling;
    visited += 1;
    if (node.nodeType !== 1) continue;
    const name = node.nodeName;
    const tag = typeof name === 'string' && name.length <= 16 ? name.toLowerCase() : 'other';
    const item = {nodeType: 1, nodeName: tags.has(tag) ? tag : 'other'};
    const role = node.getAttribute('role');
    if (typeof role === 'string' && role.length <= 16 && roles.has(role)) item.attributes = ['role', role];
    level.children.push(item);
    if (node.firstChild) {
      if (level.depth < DEPTH_LIMIT) {
        item.children = [];
        stack.push({next: node.firstChild, depth: level.depth + 1, children: item.children});
      } else {
        item.childNodeCount = 1;
        truncated = true;
      }
    }
  }
  if (stack.length || truncated) root.childNodeCount = root.children.length + 1;
  // Every emitted string is fixed ASCII, so length equals UTF-8 byte length.
  const result = JSON.stringify({root});
  return result.length <= REPLY_LIMIT ? result : '';
})()""".replace("TAGS", json.dumps(sorted(_ALLOWED_ELEMENTS))).replace(
    "ROLES", json.dumps(sorted(_ALLOWED_ROLES))).replace(
    "NODE_LIMIT", str(MAX_DOM_NODES)).replace("DEPTH_LIMIT", str(MAX_DOM_DEPTH - 1)).replace(
    "REPLY_LIMIT", str(MAX_DOM_REPLY_BYTES))


class DebugCaptureFilesystemTimeout(TimeoutError):
    """Synchronous diagnostic filesystem work exceeded its deadline."""

    def __init__(self, message="DEBUG_CAPTURE_FILESYSTEM_TIMEOUT"):
        super().__init__(message)


class DebugCaptureFilesystemLimit(RuntimeError):
    """Existing capture tree work exceeded the bounded entry budget."""


class _DomDeadlineExpired(TimeoutError):
    pass


class _DomCancellationFailed(Exception):
    """The installed transport did not honor its verified cancellation contract."""


class _CaptureControlSignal(Exception):
    """Keep a caller checkpoint failure outside the best-effort DOM boundary."""


def sanitize_debug_url(value):
    """Keep only scheme/host and path shape; discard credentials and URL data."""
    try:
        parsed = urlsplit(str(value or "")[:2048])
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return ""
        port = parsed.port
    except (TypeError, ValueError):
        return ""
    host = parsed.hostname.lower()
    netloc = host + (f":{port}" if port else "")
    segments = [segment for segment in parsed.path.split("/") if segment]
    path = "/" + "/".join(":redacted" for _ in segments[:16]) if segments else "/"
    return urlunsplit((parsed.scheme, netloc, path, "", ""))


def append_diagnostic_event(events, source, url, message):
    """Append a bounded fingerprint record; never retain the browser message."""
    if source not in _ALLOWED_SOURCES:
        source = "unknown"
    raw = str(message or "").encode("utf-8", errors="replace")[:_MAX_MESSAGE_BYTES]
    event = {
        "source": source,
        "url": sanitize_debug_url(url),
        "message_fingerprint": hmac.new(_FINGERPRINT_KEY, raw, hashlib.sha256).hexdigest(),
        "message_length": len(raw),
    }
    events.append(event)
    del events[:-MAX_DIAGNOSTIC_EVENTS]
    return event


def append_console_error(events, message, url):
    """Keep only error-level console records, never ordinary page logging."""
    if getattr(message, "type", None) != "error":
        return None
    return append_diagnostic_event(events, "console", url, getattr(message, "text", ""))


def subscribe_debug_events(page, events):
    """Observe errors only; diagnostics must never fail the owning browser task."""
    def console(message):
        try:
            append_console_error(events, message,
                getattr(message, "location", {}).get("url", page.url))
        except Exception:
            pass

    def pageerror(error):
        try:
            append_diagnostic_event(events, "pageerror", page.url, error)
        except Exception:
            pass

    def requestfailed(request):
        try:
            append_diagnostic_event(events, "requestfailed", request.url,
                                    getattr(request, "failure", None) or "REQUEST_FAILED")
        except Exception:
            pass

    for name, callback in (("console", console), ("pageerror", pageerror),
                           ("requestfailed", requestfailed)):
        try:
            page.on(name, callback)
        except Exception:
            pass


def _run_filesystem_step(fn, deadline, *, on_late=None, timeout=None):
    """Run one synchronous filesystem phase in a bounded daemon worker."""
    remaining = deadline - time.monotonic()
    if timeout is not None:
        remaining = min(remaining, timeout)
    if not math.isfinite(remaining) or remaining <= 0:
        raise DebugCaptureFilesystemTimeout()
    try:
        return _FILESYSTEM_POOL.run(fn, remaining, on_late=on_late)
    except BoundedCallTimeout:
        raise DebugCaptureFilesystemTimeout() from None


def _run_filesystem_cleanup(fn, *, on_late=None):
    """Best-effort bounded cleanup; abandoned filesystem work stays daemon."""
    try:
        _FILESYSTEM_POOL.run(fn, FILESYSTEM_CLEANUP_TIMEOUT_SECONDS, on_late=on_late)
    except BoundedCallTimeout:
        pass


def _unlink_quietly(path):
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def _remove_attempt_quietly(target):
    try:
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
    except OSError:
        pass


def _remove_empty_attempt_quietly(target):
    try:
        if target.is_dir() and not target.is_symlink() and not any(target.iterdir()):
            target.rmdir()
    except OSError:
        pass


def _late_unpublish_metadata(target):
    _unlink_quietly(target / "metadata.json")
    _remove_empty_attempt_quietly(target)


def _bounded_atomic_json(path, value, deadline):
    """Diagnostic publication that refuses late completion past its budget."""
    if time.monotonic() >= deadline:
        raise DebugCaptureFilesystemTimeout()
    _atomic_json(path, value)
    if time.monotonic() >= deadline:
        raise DebugCaptureFilesystemTimeout()


def _atomic_json(path, value):
    _atomic_artifact(path, (json.dumps(value, indent=2) + "\n").encode("utf-8"))


def _write_screenshot(path, data):
    _atomic_artifact(path, data)


def _atomic_artifact(path, data):
    """Restrict the temporary descriptor before writing any artifact bytes."""
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    descriptor = None
    temporary_created = False
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        descriptor = os.open(temporary, flags, 0o600)
        temporary_created = True
        _restrict_capture_descriptor(descriptor)
        stream = os.fdopen(descriptor, "wb")
        descriptor = None
        with stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary_created:
            temporary.unlink(missing_ok=True)


def _restrict_capture_descriptor(descriptor):
    """Set the open artifact to owner-only access before publishing bytes."""
    if os.name == "nt":
        restrict_file_descriptor_to_current_user(descriptor)
    else:
        os.fchmod(descriptor, 0o600)


def _restrict_capture_file(path):
    """Restrict a browser-created artifact through its open file descriptor."""
    path = Path(path)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise OSError("Diagnostic artifact is not a regular file")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        if (not stat.S_ISREG(opened.st_mode)
                or opened.st_nlink != 1
                or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)):
            raise OSError("Diagnostic artifact changed during permission check")
        _restrict_capture_descriptor(descriptor)
        if os.name != "nt" and stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o600:
            raise OSError("Diagnostic artifact permissions are not private")
    finally:
        os.close(descriptor)


def _restrict_capture_directory(path):
    """Tighten one non-link directory without traversing outside its root."""
    path = Path(path)
    if os.name == "nt":
        restrict_directory_path_to_current_user(path)
        require_private_directory(path)
        return
    flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISDIR(opened.st_mode):
            raise OSError("Diagnostic path is not a directory")
        os.fchmod(descriptor, 0o700)
        if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o700:
            raise OSError("Diagnostic directory permissions are not private")
    finally:
        os.close(descriptor)


def _restrict_existing_capture_tree(root, checkpoint=None):
    """Restrict existing artifacts below this capture root, preserving all data.

    Traversal is capped so an adversarial or huge existing tree cannot make the
    synchronous migration unbounded; exceeding the cap fails the capture closed.
    """
    pending = [Path(root)]
    visited = 0
    while pending:
        directory = pending.pop()
        if checkpoint is not None:
            checkpoint()
        visited += 1
        if visited > MAX_FILESYSTEM_TREE_ENTRIES:
            raise DebugCaptureFilesystemLimit("DEBUG_CAPTURE_TREE_LIMIT")
        _restrict_capture_directory(directory)
        with os.scandir(directory) as entries:
            for child in entries:
                if checkpoint is not None:
                    checkpoint()
                visited += 1
                if visited > MAX_FILESYSTEM_TREE_ENTRIES:
                    raise DebugCaptureFilesystemLimit("DEBUG_CAPTURE_TREE_LIMIT")
                if child.is_symlink():
                    continue
                if child.is_dir(follow_symlinks=False):
                    pending.append(Path(child.path))
                elif child.is_file(follow_symlinks=False):
                    _restrict_capture_file(child.path)


def _ensure_capture_root(path, checkpoint=None):
    """Create a private root or migrate existing descendants in place."""
    path = Path(path)
    if path.is_symlink():
        raise OSError("Diagnostic root is not a directory")
    if os.name == "nt":
        if path.exists():
            _restrict_existing_capture_tree(path, checkpoint=checkpoint)
        else:
            create_private_directory(path, create_parents=True)
    else:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.is_symlink() or not path.is_dir():
            raise OSError("Diagnostic root is not a directory")
        _restrict_existing_capture_tree(path, checkpoint=checkpoint)


def _create_capture_attempt(path):
    """Create an attempt directory with private permissions at creation."""
    if os.name == "nt":
        create_private_directory(path, create_only=True)
    else:
        Path(path).mkdir(mode=0o700, exist_ok=False)
        if stat.S_IMODE(Path(path).stat().st_mode) != 0o700:
            raise OSError("Diagnostic attempt permissions are not private")


def _omitted_dom(status):
    return {
        "status": status,
        "element_counts": {},
        "role_counts": {},
        "text_omitted": True,
        "attributes_omitted": True,
        "control_values_omitted": True,
    }


def _sanitize_dom(root, checkpoint):
    """Retain topology and fixed tag/role enums, never raw CDP content."""
    if not isinstance(root, dict) or root.get("nodeType") != 9:
        raise ValueError("Invalid diagnostic document")
    nodes = []
    pending = [(iter((root,)), None, 0)]
    visited = 0
    truncated = False
    while pending and visited < MAX_DOM_NODES:
        checkpoint()
        siblings, parent, depth = pending[-1]
        try:
            node = next(siblings)
        except StopIteration:
            pending.pop()
            continue
        visited += 1
        if not isinstance(node, dict):
            raise ValueError("Invalid diagnostic node")
        child_parent = parent
        if node.get("nodeType") == 1:
            name = node.get("nodeName")
            tag = name.lower() if isinstance(name, str) and len(name) <= 16 else "other"
            if tag not in _ALLOWED_ELEMENTS:
                tag = "other"
            item = {"parent": parent, "tag": tag}
            attributes = node.get("attributes", [])
            if isinstance(attributes, list):
                # Attribute names/values may be arbitrarily large or numerous.
                # Inspect only a bounded prefix and retain an exact fixed role.
                for offset in range(0, min(len(attributes) - 1, 64), 2):
                    if attributes[offset] == "role":
                        role = attributes[offset + 1]
                        if isinstance(role, str) and len(role) <= 16 and role in _ALLOWED_ROLES:
                            item["role"] = role
                        break
            child_parent = len(nodes)
            nodes.append(item)
        children = node.get("children", [])
        if not isinstance(children, list):
            raise ValueError("Invalid diagnostic children")
        child_count = node.get("childNodeCount", 0)
        if type(child_count) is int and child_count > len(children):
            truncated = True
        if children:
            if depth < MAX_DOM_DEPTH:
                pending.append((iter(children), child_parent, depth + 1))
            else:
                truncated = True
    truncated = truncated or bool(pending)
    snapshot = {
        **_omitted_dom("CAPTURED"),
        "nodes": nodes,
        "truncated": truncated,
        "node_limit": MAX_DOM_NODES,
        "byte_limit": MAX_DOM_BYTES,
        "depth_limit": MAX_DOM_DEPTH,
        "subframes_omitted": True,
        "shadow_roots_omitted": True,
    }
    while True:
        checkpoint()
        elements, roles = {}, {}
        for node in nodes:
            elements[node["tag"]] = elements.get(node["tag"], 0) + 1
            if "role" in node:
                roles[node["role"]] = roles.get(node["role"], 0) + 1
        snapshot.update(element_counts=elements, role_counts=roles)
        # Match _atomic_json's actual on-disk encoding, including whitespace.
        if len((json.dumps(snapshot, indent=2) + "\n").encode("utf-8")) <= MAX_DOM_BYTES:
            return snapshot
        if not nodes:
            raise ValueError("Diagnostic envelope exceeds its byte limit")
        nodes.pop()
        snapshot["truncated"] = True


def _dom_snapshot(page, *, deadline, checkpoint):
    """Bound all native CDP awaits, including session creation and cleanup.

    Sync CDP calls expose no timeout. Use Playwright's guarded sync-to-async
    bridge with finite waits for both work and cancellation. Each native
    protocol phase has its own 300 ms stall budget inside the caller's shared
    capture deadline, so host-load latency across healthy sequential roundtrips
    is not mistaken for a frozen renderer while a stalled phase is still
    cancelled promptly. Playwright's first cancellation waits for an abort
    acknowledgement, so a second, delivered cancellation must terminate that
    wait. An unexpected nonterminal task stops publication. The owner still
    closes its browser context after failure, including any session whose
    creation was interrupted.
    Document content is reduced inside a fresh isolated world before the CDP
    value is serialized. Only bounded fixed-enum topology crosses the driver.
    This does not impose a transport byte cap on target metadata, unsolicited
    events, or the protocol envelope. Filesystem and browser-owner cleanup have
    their separate existing contracts; this helper does not establish them.
    """
    if page is None:
        return _omitted_dom("UNAVAILABLE")
    sync = getattr(page, "_sync", None)
    implementation = getattr(page, "_impl_obj", None)
    context = getattr(implementation, "context", None)
    create_session = getattr(context, "new_cdp_session", None)
    if not callable(sync) or not callable(create_session):
        return _omitted_dom("OMITTED_UNSUPPORTED_TRANSPORT")
    dom_deadline = deadline
    # Reserve a slice for detach; both work and cleanup share the caller's
    # overall capture deadline, and every phase also has its own stall bound.
    work_deadline = dom_deadline - min(.025, max(0, dom_deadline - time.monotonic()) / 10)

    def phase_deadline():
        return min(work_deadline, time.monotonic() + DOM_TIMEOUT_MS / 1000)

    def detach_deadline():
        return min(dom_deadline, time.monotonic() + DOM_TIMEOUT_MS / 1000)

    def check_owner():
        try:
            checkpoint()
        except Exception as error:
            raise _CaptureControlSignal() from error

    def check_dom():
        if time.monotonic() >= dom_deadline:
            raise _DomDeadlineExpired()

    def consume_terminal(task):
        if not task.done():
            raise _DomCancellationFailed()
        try:
            task.result()
        except (asyncio.CancelledError, Exception):
            pass

    async def cancel_owned(task, limit):
        task.cancel("MJobs diagnostic deadline")
        # Deliver the first cancellation into Channel._abort before a second
        # cancellation. Two immediate cancel() calls can coalesce and hang.
        await asyncio.wait({task}, timeout=min(.005, max(0, limit - time.monotonic()) / 2))
        if not task.done():
            task.cancel("MJobs diagnostic abort deadline")
            # Even timeout=0 yields one scheduler turn to deliver cancellation.
            # Never replace this with await task or wait_for(task, ...).
            await asyncio.wait({task}, timeout=max(0, limit - time.monotonic()))
        if not task.done():
            task.add_done_callback(consume_terminal)
            raise _DomCancellationFailed()
        consume_terminal(task)

    async def bounded_call(factory, limit):
        check_owner()
        remaining = limit - time.monotonic()
        if remaining < .001:
            raise _DomDeadlineExpired()
        # Leave cancellation time inside this call's existing absolute limit.
        cancel_reserve = min(.01, remaining / 4)
        task = asyncio.create_task(factory(), name="mjobs-debug-dom-operation")
        try:
            done, _ = await asyncio.wait({task}, timeout=remaining - cancel_reserve)
        except BaseException:
            await cancel_owned(task, limit)
            raise
        if not done:
            await cancel_owned(task, limit)
            raise _DomDeadlineExpired()
        if time.monotonic() >= limit:
            consume_terminal(task)
            raise _DomDeadlineExpired()
        value = task.result()
        check_owner()
        if time.monotonic() >= limit:
            raise _DomDeadlineExpired()
        return value

    async def capture():
        session = None
        interrupted = False
        try:
            session = await bounded_call(lambda: create_session(implementation), phase_deadline())
            target = await bounded_call(lambda: session.send("Target.getTargetInfo", {}), phase_deadline())
            info = target.get("targetInfo") if isinstance(target, dict) else None
            target_id = info.get("targetId") if isinstance(info, dict) else None
            if (not isinstance(info, dict) or info.get("type") != "page"
                    or not isinstance(target_id, str)
                    or not re.fullmatch(r"[a-fA-F0-9]{32}", target_id)):
                raise ValueError("Unsupported diagnostic target")
            # Chromium's top-level frame uses its page target ID. Avoid
            # Page.getFrameTree: it would transfer an arbitrarily wide tree
            # with raw URLs. Unsupported targets fail closed at world creation.
            world = await bounded_call(lambda: session.send("Page.createIsolatedWorld", {
                "frameId": target_id,
                "worldName": "mjobs-debug-dom-" + secrets.token_hex(16),
            }), phase_deadline())
            context_id = world.get("executionContextId") if isinstance(world, dict) else None
            if type(context_id) is not int or not 0 < context_id < 2**53:
                raise ValueError("Invalid diagnostic world")
            send_deadline = phase_deadline()
            result = await bounded_call(lambda: session.send("Runtime.evaluate", {
                "expression": _DOM_CAPTURE_SCRIPT,
                "contextId": context_id,
                "returnByValue": True,
                "generatePreview": False,
                "silent": True,
                "disableBreaks": True,
                "timeout": max(1, min(
                    DOM_TIMEOUT_MS, int((send_deadline - time.monotonic()) * 1000))),
            }), send_deadline)
        except (_CaptureControlSignal, _DomCancellationFailed):
            interrupted = True
            raise
        finally:
            if session is not None and not interrupted:
                await bounded_call(session.detach, detach_deadline())
        return result

    coroutine = capture()
    try:
        try:
            result = sync(coroutine)
        finally:
            # The bridge can reject before taking ownership of the coroutine.
            # Close only an unstarted capture; running work keeps its existing
            # bounded cancellation and cleanup path.
            if inspect.getcoroutinestate(coroutine) == inspect.CORO_CREATED:
                coroutine.close()
        check_dom()
        if not isinstance(result, dict) or "exceptionDetails" in result:
            raise ValueError("Diagnostic evaluation failed")
        remote_value = result.get("result")
        encoded = remote_value.get("value") if isinstance(remote_value, dict) else None
        if (not isinstance(remote_value, dict) or remote_value.get("type") != "string"
                or not isinstance(encoded, str) or not encoded
                or len(encoded) > MAX_DOM_REPLY_BYTES or not encoded.isascii()):
            raise ValueError("Invalid diagnostic value")
        value = json.loads(encoded)
        check_dom()
        if not isinstance(value, dict) or set(value) != {"root"}:
            raise ValueError("Invalid diagnostic envelope")
        # Owner checks may execute multiple durable database reads. Keep
        # them around every native phase and before returning the snapshot,
        # while local traversal checks the same deadline on every node.
        snapshot = _sanitize_dom(value["root"], check_dom)
        check_owner()
        check_dom()
        return snapshot
    except _CaptureControlSignal:
        raise
    except _DomCancellationFailed as error:
        raise _CaptureControlSignal() from error
    except _DomDeadlineExpired:
        return _omitted_dom("OMITTED_TIMEOUT")
    except (asyncio.CancelledError, Exception):
        return _omitted_dom("OMITTED_CAPTURE_FAILED")


def _prune_debug_captures_impl(capture_root, *, now, checkpoint, deadline):
    root = Path(capture_root)

    def tick():
        if checkpoint is not None:
            checkpoint()
        if time.monotonic() >= deadline:
            raise DebugCaptureFilesystemTimeout()

    tick()
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        return []
    if not root.exists():
        _ensure_capture_root(root, checkpoint=tick)
    elif os.name == "nt":
        try:
            require_private_directory(root)
        except (OSError, ValueError):
            _ensure_capture_root(root, checkpoint=tick)
    else:
        try:
            info = os.lstat(root)
            private_root = (stat.S_ISDIR(info.st_mode)
                            and stat.S_IMODE(info.st_mode) == 0o700)
        except OSError:
            private_root = False
        if not private_root:
            _ensure_capture_root(root, checkpoint=tick)
    try:
        resolved_root = root.resolve(strict=True)
    except OSError:
        return []
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("Debug capture retention clock must include a timezone")
    managed = []
    scanned = 0
    with os.scandir(root) as entries:
        for entry in entries:
            child = Path(entry.path)
            tick()
            scanned += 1
            if scanned > MAX_PRUNE_SCAN_ENTRIES:
                break
            if not _ATTEMPT_RE.fullmatch(child.name) or child.is_symlink() or not child.is_dir():
                continue
            try:
                if child.resolve(strict=True).parent != resolved_root:
                    continue
                modified = datetime.fromtimestamp(child.stat().st_mtime, timezone.utc)
            except OSError:
                continue
            managed.append((modified, child))
    removed = []
    cutoff = current.astimezone(timezone.utc) - timedelta(days=CAPTURE_RETENTION_DAYS)
    keep = []
    for modified, child in managed:
        tick()
        if modified < cutoff:
            if len(removed) >= MAX_PRUNE_REMOVALS:
                break
            shutil.rmtree(child)
            removed.append(child.name)
        else:
            keep.append((modified, child))
    keep.sort(key=lambda item: item[0], reverse=True)
    for _, child in keep[MAX_CAPTURES_PER_APPLICATION:]:
        if len(removed) >= MAX_PRUNE_REMOVALS:
            break
        tick()
        shutil.rmtree(child)
        removed.append(child.name)
    return removed


def prune_debug_captures(capture_root, *, now=None, checkpoint=None, deadline=None):
    """Delete only owned attempt directories by age/count; preserve unknown paths.

    The bounded worker and explicit deadline cap retention filesystem work even
    when a filesystem call stalls; a late worker stops at its next tick.
    """
    started = time.monotonic()
    if deadline is None:
        deadline = started + FILESYSTEM_OPERATION_TIMEOUT_SECONDS
    elif (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
            or not math.isfinite(deadline)):
        raise ValueError("Debug capture filesystem deadline must be finite")
    remaining = deadline - started
    if not math.isfinite(remaining) or remaining <= 0:
        raise DebugCaptureFilesystemTimeout()
    try:
        return _FILESYSTEM_POOL.run(
            lambda: _prune_debug_captures_impl(
                capture_root, now=now, checkpoint=checkpoint, deadline=deadline,
            ),
            remaining,
        )
    except BoundedCallTimeout:
        raise DebugCaptureFilesystemTimeout() from None


def capture_browser_failure(page, capture_root, *, attempt_id, step, configured_url, error,
                            events=(), now=None, check=None):
    """Capture diagnostics under one caller-derived, capped monotonic budget.

    Native DOM protocol work, the screenshot and every synchronous filesystem
    phase share this deadline. Filesystem phases run in bounded daemon workers;
    an abandoned write cannot publish a late package. DOM capture runs fixed
    code in a fresh isolated world, never page-world JavaScript. Phase
    checkpoints preserve caller cancellation. Diagnostics are best-effort and
    never replace the primary browser error.
    """
    if not isinstance(attempt_id, str) or not _ATTEMPT_RE.fullmatch(attempt_id):
        return None
    root = Path(capture_root)
    target = None
    target_created = False
    try:
        started = time.monotonic()
        budget = SCREENSHOT_TIMEOUT_MS / 1000
        if check is not None:
            check()
            remaining_seconds = getattr(check, "remaining_seconds", None)
            if callable(remaining_seconds):
                remaining = remaining_seconds()
                if (type(remaining) not in (int, float) or not math.isfinite(remaining)
                        or remaining < .001):
                    return None
                budget = min(budget, remaining)
        deadline = started + budget

        def checkpoint():
            if check is not None:
                check()
            remaining_ms = (deadline - time.monotonic()) * 1000
            if remaining_ms < 1:
                raise TimeoutError("Diagnostic capture budget exhausted")
            return remaining_ms

        checkpoint()
        _run_filesystem_step(
            lambda: _ensure_capture_root(root, checkpoint=checkpoint), deadline,
        )
        prune_debug_captures(root, now=now, checkpoint=checkpoint, deadline=deadline)
        checkpoint()
        if _run_filesystem_step(lambda: root.is_symlink() or not root.is_dir(), deadline):
            return None
        resolved_root = _run_filesystem_step(lambda: root.resolve(strict=True), deadline)
        target = root / attempt_id
        _run_filesystem_step(
            lambda: _create_capture_attempt(target), deadline,
            on_late=lambda _result, error: (
                _remove_empty_attempt_quietly(target) if error is None else None
            ),
        )
        target_created = True
        checkpoint()
        if _run_filesystem_step(
                lambda: target.resolve(strict=True).parent != resolved_root, deadline):
            _run_filesystem_cleanup(
                lambda: _remove_attempt_quietly(target),
                on_late=lambda _result, _error: _remove_attempt_quietly(target),
            )
            return None
        occurred_at = now or datetime.now(timezone.utc)
        if occurred_at.tzinfo is None:
            _run_filesystem_cleanup(
                lambda: _remove_attempt_quietly(target),
                on_late=lambda _result, _error: _remove_attempt_quietly(target),
            )
            return None
        error_bytes = str(error or "").encode("utf-8", errors="replace")[:_MAX_MESSAGE_BYTES]
        error_type = type(error).__name__ if error is not None else "UnknownError"
        if not _SAFE_ERROR_TYPE_RE.fullmatch(error_type):
            error_type = "UnknownError"
        safe_step = step if step in _ALLOWED_STEPS else "UNKNOWN"
        safe_events = []
        for item in list(events)[-MAX_DIAGNOSTIC_EVENTS:]:
            checkpoint()
            if not isinstance(item, dict):
                continue
            digest = item.get("message_fingerprint")
            if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                continue
            source = item.get("source") if item.get("source") in _ALLOWED_SOURCES else "unknown"
            length = item.get("message_length")
            safe_events.append({
                "source": source,
                "url": sanitize_debug_url(item.get("url")),
                "message_fingerprint": digest,
                "message_length": max(0, min(length, 1_000_000)) if type(length) is int else 0,
            })

        checkpoint()
        dom = _dom_snapshot(page, deadline=deadline, checkpoint=checkpoint)
        checkpoint()
        screenshot_status = "UNAVAILABLE"
        if page is not None:
            screenshot = target / "screenshot.png"
            screenshot_timeout_ms = checkpoint()
            try:
                data = capture_redacted_screenshot(
                    page, None, timeout_ms=screenshot_timeout_ms, full_page=False,
                    deadline=deadline,
                )
                if not isinstance(data, bytes) or not data:
                    raise ValueError("Missing screenshot bytes")
                if len(data) > MAX_SCREENSHOT_BYTES:
                    screenshot_status = "OMITTED_SIZE_LIMIT"
                else:
                    _run_filesystem_step(
                        lambda: _write_screenshot(screenshot, data), deadline,
                        on_late=lambda _result, _error: _unlink_quietly(screenshot),
                    )
                    screenshot_status = "CAPTURED"
            except DebugCaptureFilesystemTimeout:
                raise
            except Exception:
                screenshot_status = "FAILED"
                _run_filesystem_cleanup(
                    lambda: (target / "screenshot.png").unlink(missing_ok=True),
                    on_late=lambda _result, _error: _unlink_quietly(target / "screenshot.png"),
                )
            # Caller control signals are terminal, not screenshot failures.
            # Keep checkpoints outside the best-effort native-error boundary.
            checkpoint()

        checkpoint()
        try:
            current_url = sanitize_debug_url(page.url if page is not None else configured_url)
        except Exception:
            current_url = sanitize_debug_url(configured_url)
        checkpoint()
        _run_filesystem_step(
            lambda: _bounded_atomic_json(target / "dom.json", dom, deadline), deadline,
            on_late=lambda _result, _error: _unlink_quietly(target / "dom.json"),
        )
        metadata = {
            "schema_version": 1,
            "occurred_at": occurred_at.astimezone(timezone.utc).isoformat(),
            "attempt_id": attempt_id,
            "current_step": safe_step,
            "current_url": current_url,
            "error": {
                "type": error_type,
                "message_fingerprint": hmac.new(
                    _FINGERPRINT_KEY, error_bytes, hashlib.sha256,
                ).hexdigest(),
                "message_length": len(error_bytes),
            },
            "diagnostics": safe_events,
            "dom_snapshot": {"file": "dom.json", "status": dom["status"]},
            "screenshot": {"file": "screenshot.png" if screenshot_status == "CAPTURED" else None,
                           "status": screenshot_status},
            "retention_days": CAPTURE_RETENTION_DAYS,
            "max_captures_per_application": MAX_CAPTURES_PER_APPLICATION,
        }
        # Retention precedes the metadata publication marker. Expiry during
        # earlier work must never leave a successful, discoverable package.
        checkpoint()
        prune_debug_captures(
            root, now=occurred_at, checkpoint=checkpoint, deadline=deadline,
        )
        checkpoint()
        if not _run_filesystem_step(lambda: target.is_dir(), deadline):
            return None
        _run_filesystem_step(
            lambda: _bounded_atomic_json(target / "metadata.json", metadata, deadline),
            deadline,
            on_late=lambda _result, _error: _late_unpublish_metadata(target),
        )
        checkpoint()
        return target
    except Exception:
        # Diagnostics are best-effort. They must never replace the browser error
        # or interrupt the application state transition that follows it. Remove
        # any unpublished package so failed atomic writes leave no diagnostics.
        if target_created and target is not None:
            _run_filesystem_cleanup(
                lambda: _remove_attempt_quietly(target),
                on_late=lambda _result, _error: _remove_attempt_quietly(target),
            )
        return None
