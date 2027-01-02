"""Loopback browser runtime for the optional least-privilege MCP bridge.

The default runtime serves a fixed, script-free, in-memory fixture origin and
aborts every other request. A separately configured real-app origin is
accepted only when it is an explicit HTTP loopback origin; requests to that
exact origin are continued and every other origin is aborted. Read tools
inspect bounded, value-free DOM metadata through the existing form analyzer.
Navigation and fill calls only create single-use proposals; an explicit host
review and deterministic policy check must approve them before the owned
session mutates a page. Fill values must be synthetic and stay in process
memory; they are never included in proposal metadata, results, or errors.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field, replace
import hashlib
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any, Mapping
from urllib.parse import urlsplit

from services.applications.application_adapter import (
    ConfiguredPrivateBrowserProfile, OperationEphemeralBrowserProfile,
)
from services.applications.browser_mcp_contract import (
    BrowserMcpPolicy, BrowserMcpProposal, validate_tool_call,
)
from services.applications.form_analysis import analyze_form_page, count_page_selector
from workers.operations import (
    OperationCancelled, OperationControlUnavailable, OperationTimedOut,
)


FIXTURE_ORIGIN = "http://mjobs.fixture.invalid"
FIXTURE_HOST = "mjobs.fixture.invalid"
_PROFILE_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_PROFILE_PROVIDER = "browser-mcp"
_PROFILE_SITE = FIXTURE_ORIGIN
MAX_PENDING_PROPOSALS = 64
MAX_REVIEWED_PROPOSALS = 256
MAX_FILL_VALUE_LENGTH = 160
_PROPOSAL_ID = re.compile(r"[0-9a-f]{64}\Z")
_ALLOWED_CAPABILITIES = frozenset({
    "read_page_summary", "read_form_structure", "navigate_fixture",
    "propose_contact_fill",
})
_FILL_FIELDS = frozenset({"first_name", "middle_name", "last_name", "email", "phone"})
_FIXTURE_PAGES = {
    "/application/contact": {
        "title": "MJobs local application fixture",
        "html": """<!doctype html><html><head><meta charset="utf-8">
<title>MJobs local application fixture</title>
<link rel="icon" href="data:,"></head><body><main>
<h1>Local application contact form</h1>
<form data-mjobs-fixture="contact">
<label for="first_name"></label>
<input id="first_name" name="first_name" type="text"
       placeholder="First name" aria-label="First name" autocomplete="given-name">
<label for="middle_name"></label>
<input id="middle_name" name="middle_name" type="text"
       placeholder="Middle name" aria-label="Middle name" autocomplete="additional-name">
<label for="last_name"></label>
<input id="last_name" name="last_name" type="text"
       placeholder="Last name" aria-label="Last name" autocomplete="family-name">
<label for="email"></label>
<input id="email" name="email" type="email"
       placeholder="Email address" aria-label="Email address" autocomplete="email">
<label for="phone"></label>
<input id="phone" name="phone" type="tel"
       placeholder="Phone number" aria-label="Phone number" autocomplete="tel">
<label for="ssn"></label>
<input id="ssn" name="ssn" type="text"
       placeholder="Social Security number" aria-label="Social Security number">
<label for="password"></label>
<input id="password" name="password" type="password"
       placeholder="Password" aria-label="Password">
</form></main></body></html>""",
    },
    "/application/review": {
        "title": "MJobs local review fixture",
        "html": """<!doctype html><html><head><meta charset="utf-8">
<title>MJobs local review fixture</title>
<link rel="icon" href="data:,"></head><body><main>
<h1>Local application review fixture</h1>
<p>No form on this review page.</p>
</main></body></html>""",
    },
}
_OBSERVED_FIELD_KEYS = (
    "index", "tag", "name", "id", "input_type", "semantic_field_id",
    "semantic_classification", "sensitivity", "offline_eligible", "ambiguous",
    "review_reason",
)
_CSP_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; form-action 'none'; connect-src 'none'; "
        "base-uri 'none'; frame-src 'none'"
    )
}


def _local_application_origin(value: object) -> str:
    """Validate an explicitly configured loopback MJobs application origin."""
    try:
        parsed = urlsplit(value) if isinstance(value, str) else None
        port = parsed.port if parsed is not None else None
    except ValueError:
        parsed, port = None, None
    if (parsed is None or parsed.scheme != "http"
            or parsed.hostname not in {"127.0.0.1", "localhost"}
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
            or port is None or not 1 <= port <= 65535
            or parsed.netloc != f"{parsed.hostname}:{port}"):
        raise _safe_error("BROWSER_MCP_CONFIGURATION_INVALID")
    return f"http://{parsed.netloc}"


class _Deadline:
    """Cooperative per-operation deadline compatible with form_analysis checks."""

    def __init__(self, timeout_ms: int):
        self._timeout_seconds = timeout_ms / 1000.0
        self._deadline = time.monotonic() + self._timeout_seconds

    def __call__(self) -> None:
        if time.monotonic() >= self._deadline:
            raise OperationTimedOut("browser MCP operation deadline")

    def remaining_seconds(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise OperationTimedOut("browser MCP operation deadline")
        return remaining


def _review_reason(field: Mapping[str, Any]) -> str | None:
    if field.get("sensitivity") == "CREDENTIAL":
        return "CREDENTIAL_FIELD"
    if field.get("sensitivity") == "SENSITIVE":
        return "SENSITIVE_FIELD"
    if field.get("ambiguous") is True:
        return "AMBIGUOUS_FIELD"
    if field.get("semantic_field_id") is None:
        return "UNCLASSIFIED_FIELD"
    return None


def _safe_error(code: str):
    return ValueError(code)


def _application_root_path(value: object) -> Path:
    try:
        raw = os.fspath(value)
    except TypeError:
        raise _safe_error("BROWSER_MCP_PROFILE_BINDING_INVALID") from None
    if (not isinstance(raw, str) or not raw or len(raw) > 4096
            or any(ord(character) < 32 or ord(character) == 127
                   for character in raw)):
        raise _safe_error("BROWSER_MCP_PROFILE_BINDING_INVALID")
    path = Path(raw)
    if not path.is_absolute() or path.name in {"", ".", ".."}:
        raise _safe_error("BROWSER_MCP_PROFILE_BINDING_INVALID")
    return path


class PlaywrightFixtureSession:
    """Headless Chromium session restricted to the in-memory local fixture.

    With ``application_root`` the session launches the application's pinned
    persistent BrowserProfile, holds its owned-session lock and ACL baseline,
    removes only session-added capability ACEs after a confirmed browser exit,
    and records nonsecret profile metadata only after that clean end. Without
    it the session creates a fresh ephemeral context.
    """

    def __init__(self, *, timeout_ms: int = 5000,
                 application_root: str | Path | None = None,
                 application_origin: str | None = None):
        if type(timeout_ms) is not int or not 100 <= timeout_ms <= 30000:
            raise _safe_error("BROWSER_MCP_CONFIGURATION_INVALID")
        self._timeout_ms = timeout_ms
        self._application_root = (
            _application_root_path(application_root)
            if application_root is not None else None
        )
        self._application_origin = (
            _local_application_origin(application_origin)
            if application_origin is not None else None
        )
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None
        self._blocked = False
        self._owned_session = None
        self._persistent_profile = None
        self._persistent_launched = False
        self._start()

    def _start(self) -> None:
        try:
            self._launch()
            self._context.route("**/*", self._route)
            if self._persistent_profile is not None:
                pages = list(self._context.pages)
                if len(pages) == 1:
                    self._page = pages[0]
                elif not pages:
                    self._page = self._context.new_page()
                else:
                    raise _safe_error("BROWSER_MCP_RUNTIME_UNAVAILABLE")
            else:
                self._page = self._context.new_page()
            self._page.set_default_timeout(self._timeout_ms)
            self._page.set_default_navigation_timeout(self._timeout_ms)
            self._navigate_path(
                "/" if self._application_origin is not None
                else "/application/contact")
        except BaseException as error:
            code = str(error) if isinstance(error, ValueError) else ""
            self.close()
            if code in {"BROWSER_MCP_PROFILE_UNAVAILABLE",
                        "BROWSER_MCP_PROFILE_BINDING_INVALID"}:
                raise _safe_error(code) from None
            raise _safe_error("BROWSER_MCP_RUNTIME_UNAVAILABLE") from None

    def _launch(self) -> None:
        if self._application_root is not None:
            from services.applications.browser_profiles import (
                HEADLESS_PROFILE_ARGS, begin_owned_browser_session, browser_profile_path,
            )
            try:
                profile = browser_profile_path(self._application_root, initialize=True)
                owned_session = begin_owned_browser_session(profile)
            except Exception:
                raise _safe_error("BROWSER_MCP_PROFILE_UNAVAILABLE") from None
            self._persistent_profile = profile
            self._owned_session = owned_session
        try:
            from playwright.sync_api import sync_playwright
            self._playwright = sync_playwright().start()
        except BaseException:
            raise _safe_error("BROWSER_MCP_RUNTIME_UNAVAILABLE") from None
        if self._persistent_profile is not None:
            try:
                self._context = self._playwright.chromium.launch_persistent_context(
                    str(self._persistent_profile), headless=True,
                    args=HEADLESS_PROFILE_ARGS, service_workers="block",
                    timeout=self._timeout_ms,
                )
            except BaseException:
                try:
                    owned = self._owned_session
                    self._owned_session = None
                    if owned is not None:
                        owned.abandon()
                except Exception:
                    pass
                raise _safe_error("BROWSER_MCP_RUNTIME_UNAVAILABLE") from None
            self._persistent_launched = True
        else:
            self._browser = self._playwright.chromium.launch(
                headless=True, args=["--disable-gpu"], timeout=self._timeout_ms)
            self._context = self._browser.new_context(service_workers="block")

    def _route(self, route) -> None:
        try:
            request = route.request
            parsed = urlsplit(request.url)
            if (self._application_origin is not None
                    and parsed.scheme == "http"
                    and parsed.netloc == urlsplit(self._application_origin).netloc
                    and request.method in {"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"}
                    and request.redirected_from is None):
                route.continue_()
                return
            same_fixture_origin = (
                parsed.scheme == "http" and parsed.netloc == FIXTURE_HOST
                and not parsed.query and not parsed.fragment
            )
            if (same_fixture_origin and request.method == "GET"
                    and request.redirected_from is None
                    and parsed.path in _FIXTURE_PAGES
                    and request.is_navigation_request()
                    and self._page is not None
                    and request.frame == self._page.main_frame):
                route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=_FIXTURE_PAGES[parsed.path]["html"],
                    headers=dict(_CSP_HEADERS),
                )
                return
            if (same_fixture_origin and request.method == "GET"
                    and parsed.path == "/favicon.ico"
                    and not request.is_navigation_request()):
                route.fulfill(status=204, body="")
                return
        except Exception:
            pass
        self._blocked = True
        try:
            route.abort()
        except Exception:
            pass

    def page_path(self) -> str:
        try:
            parsed = urlsplit(self._page.url)
            on_fixture = parsed.scheme == "http" and parsed.netloc == FIXTURE_HOST
            on_application = (self._application_origin is not None
                              and f"{parsed.scheme}://{parsed.netloc}" == self._application_origin)
            if (not (on_fixture or on_application) or parsed.query or parsed.fragment
                    or (on_fixture and parsed.path not in _FIXTURE_PAGES)
                    or (on_application and parsed.path not in {"/", "/application/contact"})):
                raise _safe_error("BROWSER_MCP_PAGE_UNAVAILABLE")
            return "/application/contact" if on_application else parsed.path
        except ValueError:
            raise
        except Exception:
            raise _safe_error("BROWSER_MCP_PAGE_UNAVAILABLE") from None

    def validate_target(self, target: object) -> str:
        try:
            parsed = urlsplit(target) if isinstance(target, str) else None
        except ValueError:
            parsed = None
        allowed_paths = set(_FIXTURE_PAGES)
        if self._application_origin is not None:
            allowed_paths.update({"/", "/application/contact"})
        if (parsed is None or parsed.scheme != "fixture" or parsed.netloc != "mjobs"
                or parsed.path not in allowed_paths or parsed.query or parsed.fragment
                or parsed.username is not None or parsed.password is not None):
            raise _safe_error("BROWSER_MCP_TARGET_NOT_ALLOWED")
        if self._application_origin is not None and parsed.path == "/":
            return "/application/contact"
        return parsed.path

    def page_summary(self) -> dict[str, Any]:
        check = _Deadline(self._timeout_ms)
        try:
            check()
            path = self.page_path()
            form_count = count_page_selector(self._page, "form", check=check)
            field_count = count_page_selector(
                self._page, "form input, form select, form textarea", check=check)
            check()
            title = self._page.title()
            if not isinstance(title, str) or len(title) > 200:
                raise _safe_error("BROWSER_MCP_PAGE_UNAVAILABLE")
            return {
                "kind": "page_summary",
                "page_path": path,
                "fixture_url": "fixture://mjobs" + path,
                "title": title,
                "form_count": form_count,
                "field_count": field_count,
            }
        except ValueError:
            raise
        except (OperationTimedOut, OperationCancelled, OperationControlUnavailable):
            raise _safe_error("BROWSER_MCP_OPERATION_TIMEOUT") from None
        except Exception:
            raise _safe_error("BROWSER_MCP_PAGE_UNAVAILABLE") from None

    def form_structure(self) -> dict[str, Any]:
        check = _Deadline(self._timeout_ms)
        try:
            check()
            path = self.page_path()
            analysis = analyze_form_page(self._page, check=check)
            check()
            status = analysis.get("status")
            reason = analysis.get("reason")
            if status not in {"PASS", "UNKNOWN"}:
                status, reason = "UNKNOWN", "FORM_ANALYSIS_UNAVAILABLE"
            fields = []
            for item in analysis.get("fields", []):
                if not isinstance(item, Mapping):
                    raise _safe_error("BROWSER_MCP_PAGE_UNAVAILABLE")
                projected = {
                    "index": item.get("index"),
                    "tag": item.get("tag"),
                    "name": item.get("name"),
                    "id": item.get("id"),
                    "input_type": item.get("input_type"),
                    "semantic_field_id": item.get("semantic_field_id"),
                    "semantic_classification": item.get("semantic_classification"),
                    "sensitivity": item.get("sensitivity"),
                    "offline_eligible": item.get("offline_eligible") is True,
                    "ambiguous": item.get("ambiguous") is True,
                    "review_reason": _review_reason(item),
                }
                fields.append({key: projected[key] for key in _OBSERVED_FIELD_KEYS})
            return {
                "kind": "form_structure",
                "page_path": path,
                "fixture_url": "fixture://mjobs" + path,
                "status": status,
                "reason": reason,
                "fields": fields,
            }
        except ValueError:
            raise
        except (OperationTimedOut, OperationCancelled, OperationControlUnavailable):
            raise _safe_error("BROWSER_MCP_OPERATION_TIMEOUT") from None
        except Exception:
            raise _safe_error("BROWSER_MCP_PAGE_UNAVAILABLE") from None

    def field_exists(self, field_name: str) -> bool:
        if field_name not in _FILL_FIELDS:
            return False
        check = _Deadline(self._timeout_ms)
        try:
            check()
            count = count_page_selector(
                self._page, f'[name="{field_name}"]',
                base_locator=self._page.locator("form"), check=check,
            )
            check()
            return count == 1
        except (OperationTimedOut, OperationCancelled, OperationControlUnavailable):
            raise _safe_error("BROWSER_MCP_OPERATION_TIMEOUT") from None
        except ValueError:
            raise
        except Exception:
            raise _safe_error("BROWSER_MCP_PAGE_UNAVAILABLE") from None

    def _navigate_path(self, path: str) -> None:
        origin = self._application_origin or FIXTURE_ORIGIN
        expected = origin + ("/" if self._application_origin is not None
                             and path == "/application/contact" else path)
        self._blocked = False
        check = _Deadline(self._timeout_ms)
        try:
            check()
            self._page.goto(expected, wait_until="domcontentloaded",
                            timeout=self._timeout_ms)
            check()
            if (self._blocked or self._page.url != expected
                    or len(self._context.pages) != 1):
                raise _safe_error("BROWSER_MCP_NAVIGATION_FAILED")
        except ValueError:
            raise
        except (OperationTimedOut, OperationCancelled, OperationControlUnavailable):
            raise _safe_error("BROWSER_MCP_OPERATION_TIMEOUT") from None
        except Exception:
            raise _safe_error("BROWSER_MCP_NAVIGATION_FAILED") from None

    def navigate(self, path: str) -> None:
        if path not in _FIXTURE_PAGES and not (
                self._application_origin is not None
                and path in {"/", "/application/contact"}):
            raise _safe_error("BROWSER_MCP_TARGET_NOT_ALLOWED")
        self._navigate_path(path)

    def fill(self, field_name: str, value: str) -> None:
        if field_name not in _FILL_FIELDS:
            raise _safe_error("BROWSER_MCP_FIELD_NOT_ALLOWED")
        if (not isinstance(value, str) or not value.startswith("SYNTHETIC:")
                or len(value) > MAX_FILL_VALUE_LENGTH):
            raise _safe_error("BROWSER_MCP_SYNTHETIC_VALUE_REQUIRED")
        check = _Deadline(self._timeout_ms)
        try:
            check()
            control = self._page.locator("form").locator(f'[name="{field_name}"]')
            if count_page_selector(
                    self._page, f'[name="{field_name}"]',
                    base_locator=self._page.locator("form"), check=check) != 1:
                raise _safe_error("BROWSER_MCP_FIELD_NOT_ALLOWED")
            metadata = control.evaluate(
                "node => ({tag: node.tagName.toLowerCase(), type: node.type || '',"
                " disabled: node.disabled === true, readOnly: node.readOnly === true})")
            if (not isinstance(metadata, dict)
                    or metadata.get("tag") != "input"
                    or metadata.get("type") not in {"text", "email", "tel"}
                    or metadata.get("disabled") is True
                    or metadata.get("readOnly") is True):
                raise _safe_error("BROWSER_MCP_FIELD_NOT_ALLOWED")
            check()
            control.fill(value, timeout=self._timeout_ms)
            check()
            if control.input_value(timeout=self._timeout_ms) != value:
                raise _safe_error("BROWSER_MCP_FILL_FAILED")
        except ValueError:
            raise
        except (OperationTimedOut, OperationCancelled, OperationControlUnavailable):
            raise _safe_error("BROWSER_MCP_OPERATION_TIMEOUT") from None
        except Exception:
            raise _safe_error("BROWSER_MCP_FILL_FAILED") from None

    def close(self) -> None:
        context = self._context
        self._context = None
        browser = self._browser
        self._browser = None
        self._page = None
        context_closed = True
        if context is not None:
            try:
                context.close()
            except Exception:
                context_closed = False
        if browser is not None:
            try:
                browser.close()
            except Exception:
                context_closed = False
        owned = self._owned_session
        self._owned_session = None
        profile = self._persistent_profile
        self._persistent_profile = None
        launched = self._persistent_launched
        self._persistent_launched = False
        ended = False
        if owned is not None:
            if context_closed and launched:
                try:
                    ended = owned.end() is True
                except Exception:
                    ended = False
                    try:
                        owned.abandon()
                    except Exception:
                        pass
            else:
                try:
                    owned.abandon()
                except Exception:
                    pass
            if (ended and profile is not None and self._application_root is not None):
                try:
                    from services.applications.browser_profile_metadata import (
                        record_browser_profile_use,
                    )
                    record_browser_profile_use(
                        self._application_root, profile,
                        provider=_PROFILE_PROVIDER, site=_PROFILE_SITE,
                    )
                except Exception:
                    pass
        playwright = self._playwright
        self._playwright = None
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass


@dataclass(slots=True)
class _PendingProposal:
    proposal_id: str
    tool: str
    operation: str
    page_path: str
    target_path: str | None = None
    field_name: str | None = None
    value: str | None = field(default=None, repr=False)
    value_sha256: str | None = None


def _required_capability(tool: str, arguments: Mapping[str, Any]) -> str:
    if tool == "mjobs.read":
        return "read_" + str(arguments.get("resource", ""))
    if tool == "mjobs.navigate":
        return "navigate_fixture"
    if tool == "mjobs.fill":
        return "propose_contact_fill"
    return ""


class FixtureBrowserMcpRuntime:
    """Owned browser MCP adapter with explicit host-only proposal review."""

    def __init__(self, *, session: Any = None, session_factory: Any = None,
                 policy: BrowserMcpPolicy | None = None,
                 capabilities: frozenset[str] = frozenset(),
                 browser_profile: (
                     OperationEphemeralBrowserProfile
                     | ConfiguredPrivateBrowserProfile | None) = None,
                 application_root: str | Path | None = None):
        if (not isinstance(capabilities, frozenset)
                or not capabilities.issubset(_ALLOWED_CAPABILITIES)):
            raise _safe_error("BROWSER_MCP_CAPABILITIES_INVALID")
        if policy is not None and not isinstance(policy, BrowserMcpPolicy):
            raise _safe_error("BROWSER_MCP_POLICY_UNSAFE")
        self._policy = policy if policy is not None else BrowserMcpPolicy()
        if browser_profile is not None and not isinstance(
                browser_profile, (OperationEphemeralBrowserProfile,
                                  ConfiguredPrivateBrowserProfile)):
            raise _safe_error("BROWSER_MCP_PROFILE_BINDING_INVALID")
        if self._policy.enabled is True and browser_profile is None:
            raise _safe_error("BROWSER_MCP_PROFILE_BINDING_REQUIRED")
        if (self._policy.enabled is True
                and (self._policy.local_only is not True
                     or self._policy.review_only is not True
                     or self._policy.external_submission is not False)):
            raise _safe_error("BROWSER_MCP_POLICY_UNSAFE")
        self._capabilities = capabilities
        self._browser_profile = browser_profile
        self._application_root = None
        if isinstance(browser_profile, ConfiguredPrivateBrowserProfile):
            if not _PROFILE_IDENTIFIER.fullmatch(browser_profile.application_id):
                raise _safe_error("BROWSER_MCP_PROFILE_BINDING_INVALID")
            if application_root is not None:
                root = _application_root_path(application_root)
                if root.name != browser_profile.application_id:
                    raise _safe_error("BROWSER_MCP_PROFILE_BINDING_INVALID")
                self._application_root = root
            elif session is None:
                raise _safe_error("BROWSER_MCP_PROFILE_BINDING_INVALID")
        if session is None:
            if not callable(session_factory):
                raise _safe_error("BROWSER_MCP_ADAPTER_REQUIRED")
            try:
                if isinstance(browser_profile, ConfiguredPrivateBrowserProfile):
                    session = session_factory(application_root=self._application_root)
                else:
                    session = session_factory()
            except ValueError as error:
                code = str(error)
                known = {
                    "BROWSER_MCP_CONFIGURATION_INVALID", "BROWSER_MCP_RUNTIME_UNAVAILABLE",
                    "BROWSER_MCP_OPERATION_TIMEOUT", "BROWSER_MCP_PROFILE_UNAVAILABLE",
                }
                raise _safe_error(code if code in known else "BROWSER_MCP_RUNTIME_UNAVAILABLE") from None
            except Exception:
                raise _safe_error("BROWSER_MCP_RUNTIME_UNAVAILABLE") from None
        required = ("page_path", "validate_target", "page_summary", "form_structure",
                    "field_exists", "navigate", "fill", "close")
        if any(not callable(getattr(session, name, None)) for name in required):
            close = getattr(session, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
            raise _safe_error("BROWSER_MCP_ADAPTER_INVALID")
        self._session = session
        self._pending: OrderedDict[str, _PendingProposal] = OrderedDict()
        self._reviewed: OrderedDict[str, str] = OrderedDict()

    @property
    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    @property
    def policy(self) -> BrowserMcpPolicy:
        return self._policy

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass

    def _policy_error(self) -> str | None:
        if self._policy.enabled is not True:
            return "BROWSER_MCP_DISABLED"
        if (self._policy.local_only is not True or self._policy.review_only is not True
                or self._policy.external_submission is not False):
            return "BROWSER_MCP_POLICY_UNSAFE"
        return None

    def _call_session(self, code: str, operation):
        try:
            return operation()
        except ValueError:
            raise
        except Exception:
            raise _safe_error(code) from None

    def _record_review(self, proposal_id: str, outcome: str) -> None:
        self._reviewed[proposal_id] = outcome
        while len(self._reviewed) > MAX_REVIEWED_PROPOSALS:
            self._reviewed.popitem(last=False)

    def propose(self, tool: object, arguments: object) -> BrowserMcpProposal:
        proposal = validate_tool_call(tool, arguments, policy=self._policy)
        capability = _required_capability(str(tool), arguments)  # type: ignore[arg-type]
        if capability not in self._capabilities:
            raise _safe_error("BROWSER_MCP_CAPABILITY_DENIED")
        profile_scope = self._browser_profile.scope if self._browser_profile is not None else None
        if tool == "mjobs.read":
            resource = arguments["resource"]  # type: ignore[index]
            if resource == "page_summary":
                observation = self._call_session(
                    "BROWSER_MCP_PAGE_UNAVAILABLE", self._session.page_summary)
            else:
                observation = self._call_session(
                    "BROWSER_MCP_PAGE_UNAVAILABLE", self._session.form_structure)
            return replace(proposal, profile_scope=profile_scope, observation=observation)
        if len(self._pending) >= MAX_PENDING_PROPOSALS:
            raise _safe_error("BROWSER_MCP_PROPOSAL_LIMIT_REACHED")
        page_path = self._call_session("BROWSER_MCP_PAGE_UNAVAILABLE", self._session.page_path)
        if tool == "mjobs.navigate":
            target_path = self._call_session(
                "BROWSER_MCP_TARGET_NOT_ALLOWED",
                lambda: self._session.validate_target(arguments["target"]),  # type: ignore[index]
            )
            proposal_id = secrets.token_hex(32)
            self._pending[proposal_id] = _PendingProposal(
                proposal_id=proposal_id, tool="mjobs.navigate",
                operation=proposal.operation, page_path=page_path,
                target_path=target_path,
            )
            return replace(proposal, profile_scope=profile_scope, proposal_id=proposal_id)
        if tool == "mjobs.fill":
            field_name = arguments["field"]  # type: ignore[index]
            value = arguments["value"]  # type: ignore[index]
            if field_name not in _FILL_FIELDS:
                raise _safe_error("BROWSER_MCP_FIELD_NOT_ALLOWED")
            exists = self._call_session(
                "BROWSER_MCP_PAGE_UNAVAILABLE",
                lambda: self._session.field_exists(field_name),
            )
            if exists is not True:
                raise _safe_error("BROWSER_MCP_FIELD_NOT_ALLOWED")
            proposal_id = secrets.token_hex(32)
            self._pending[proposal_id] = _PendingProposal(
                proposal_id=proposal_id, tool="mjobs.fill",
                operation=proposal.operation, page_path=page_path,
                field_name=field_name, value=value, value_sha256=proposal.value_sha256,
            )
            return replace(proposal, profile_scope=profile_scope, proposal_id=proposal_id)
        raise _safe_error("BROWSER_MCP_TOOL_INVALID")

    def review_proposal(self, proposal_id: object, *, reviewer_id: object,
                        approved: object) -> dict[str, Any]:
        """Review one pending proposal; approved actions execute at most once."""
        if (not isinstance(proposal_id, str) or not _PROPOSAL_ID.fullmatch(proposal_id)
                or not isinstance(reviewer_id, str) or not reviewer_id.strip()
                or len(reviewer_id) > 128
                or any(ord(character) < 32 or ord(character) == 127 for character in reviewer_id)
                or type(approved) is not bool):
            raise _safe_error("BROWSER_MCP_REVIEW_INVALID")
        if proposal_id in self._reviewed:
            raise _safe_error("BROWSER_MCP_PROPOSAL_ALREADY_REVIEWED")
        pending = self._pending.get(proposal_id)
        if pending is None:
            raise _safe_error("BROWSER_MCP_PROPOSAL_UNAVAILABLE")
        del self._pending[proposal_id]
        reviewer_ref = hashlib.sha256(reviewer_id.encode("utf-8")).hexdigest()[:24]
        result = {
            "tool": pending.tool,
            "operation": pending.operation,
            "reviewer_ref": reviewer_ref,
        }
        if not approved:
            self._record_review(proposal_id, "USER_REJECTED")
            return {**result, "result_code": "USER_REJECTED"}
        if self._policy_error() is not None:
            self._record_review(proposal_id, "POLICY_DENIED")
            return {**result, "result_code": "POLICY_DENIED"}
        capability = ("navigate_fixture" if pending.tool == "mjobs.navigate"
                      else "propose_contact_fill")
        if capability not in self._capabilities:
            self._record_review(proposal_id, "POLICY_DENIED")
            return {**result, "result_code": "POLICY_DENIED"}
        current_path = self._call_session(
            "BROWSER_MCP_PAGE_UNAVAILABLE", self._session.page_path)
        if current_path != pending.page_path:
            self._record_review(proposal_id, "PROPOSAL_STALE")
            return {**result, "result_code": "PROPOSAL_STALE"}
        if pending.tool == "mjobs.navigate":
            try:
                target_path = self._session.validate_target(
                    "fixture://mjobs" + (pending.target_path or ""))
                if target_path != pending.target_path:
                    raise _safe_error("BROWSER_MCP_TARGET_NOT_ALLOWED")
                self._session.navigate(target_path)
            except ValueError as error:
                if str(error) in {"BROWSER_MCP_TARGET_NOT_ALLOWED",
                                  "BROWSER_MCP_NAVIGATION_FAILED",
                                  "BROWSER_MCP_OPERATION_TIMEOUT"}:
                    self._record_review(proposal_id, "POLICY_DENIED")
                    return {**result, "result_code": "POLICY_DENIED"}
                raise
            except Exception:
                self._record_review(proposal_id, "POLICY_DENIED")
                return {**result, "result_code": "POLICY_DENIED"}
        elif pending.tool == "mjobs.fill":
            value = pending.value
            if (pending.field_name not in _FILL_FIELDS
                    or not isinstance(value, str) or not value.startswith("SYNTHETIC:")
                    or len(value) > MAX_FILL_VALUE_LENGTH
                    or hashlib.sha256(value.encode("utf-8")).hexdigest() != pending.value_sha256):
                self._record_review(proposal_id, "POLICY_DENIED")
                return {**result, "result_code": "POLICY_DENIED"}
            try:
                exists = self._session.field_exists(pending.field_name)
                if exists is not True:
                    self._record_review(proposal_id, "POLICY_DENIED")
                    return {**result, "result_code": "POLICY_DENIED"}
                self._session.fill(pending.field_name, value)
            except ValueError as error:
                if str(error) in {"BROWSER_MCP_FIELD_NOT_ALLOWED",
                                  "BROWSER_MCP_SYNTHETIC_VALUE_REQUIRED",
                                  "BROWSER_MCP_FILL_FAILED",
                                  "BROWSER_MCP_OPERATION_TIMEOUT"}:
                    self._record_review(proposal_id, "POLICY_DENIED")
                    return {**result, "result_code": "POLICY_DENIED"}
                raise
            except Exception:
                self._record_review(proposal_id, "POLICY_DENIED")
                return {**result, "result_code": "POLICY_DENIED"}
        else:
            raise _safe_error("BROWSER_MCP_PROPOSAL_UNAVAILABLE")
        self._record_review(proposal_id, "EXECUTED")
        return {**result, "result_code": "EXECUTED"}


__all__ = [
    "FIXTURE_ORIGIN", "FixtureBrowserMcpRuntime", "PlaywrightFixtureSession",
]
