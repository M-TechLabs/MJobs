"""Explicit, local-only sign-in window for an interrupted mock application."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import math
import re
import secrets
from urllib.parse import quote, urlsplit, urlunsplit

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.discovery.pipeline import MockClient
from services.applications.debug_capture import capture_browser_failure, subscribe_debug_events


_SAFE_REQUISITION = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
MANUAL_AUTH_WINDOW_CLOSED = "MANUAL_AUTH_WINDOW_CLOSED"
OPEN_UNAVAILABLE = "OPEN_UNAVAILABLE"
STALE = "STALE"
_AUTH_DECLARED = "USER_AUTH_COMPLETION_DECLARED"
_AUTH_REVOKED = "USER_AUTH_COMPLETION_REVOKED"
_FINGERPRINT = re.compile(r"[0-9a-f]{64}\Z")
_ATTEMPT_ID = re.compile(r"[0-9a-f]{32}\Z")
_MAX_AUTH_DECLARATION_SECONDS = 900


class ManualAuthCompletionError(ValueError):
    """Stable, value-free failure for user-declared auth lifecycle actions."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _completion_error(code: str):
    raise ManualAuthCompletionError(code)


def _completion_identity(connection, profile_id: str, application_id: str,
                         review_operation_id: str, *, expected_route_url=None):
    """Load and validate the exact live Workday review identity under locks."""
    # Preserve the shared profile -> application -> route lock order.
    owner = connection.execute(select(m.applications.c.profile_id).where(
        m.applications.c.id == application_id,
        m.applications.c.profile_id == profile_id,
    )).scalar_one_or_none()
    if owner is None:
        _completion_error("AUTH_COMPLETION_NOT_FOUND")
    profile_version = connection.execute(select(m.profiles.c.version).where(
        m.profiles.c.id == owner,
    ).with_for_update()).scalar_one_or_none()
    if not isinstance(profile_version, str) or not profile_version:
        _completion_error("AUTH_COMPLETION_STALE")
    application = connection.execute(select(m.applications).where(
        m.applications.c.id == application_id,
        m.applications.c.profile_id == owner,
    ).with_for_update()).mappings().one_or_none()
    if application is None:
        _completion_error("AUTH_COMPLETION_NOT_FOUND")
    if application["target"] != "REAL":
        _completion_error("AUTH_COMPLETION_STALE")
    route_row = connection.execute(select(m.routes).where(
        m.routes.c.id == application["route_id"],
    ).with_for_update()).mappings().one_or_none()
    if route_row is None or route_row["provider"] != "workday":
        _completion_error("AUTH_COMPLETION_STALE")

    try:
        from services.applications.adapters.workday import WorkdayApplicationAdapter

        route = WorkdayApplicationAdapter().normalize_route({
            "provider": route_row["provider"],
            "tenant": route_row["tenant"],
            "requisition": route_row["requisition"],
            "url": route_row["url"],
        })
    except Exception:
        route = None
    # Admission freezes the normalized URL; stored URLs may retain tracking
    # queries or canonicalizable casing. Validate against that frozen identity
    # below rather than requiring the raw stored string to be canonical.
    if route is None:
        _completion_error("AUTH_COMPLETION_STALE")
    parsed_route = urlsplit(route["url"])
    if expected_route_url is not None and (
            not isinstance(expected_route_url, str)
            or expected_route_url != route["url"]):
        _completion_error("AUTH_COMPLETION_STALE")

    operation = connection.execute(select(m.operations).where(
        m.operations.c.id == review_operation_id,
        m.operations.c.kind == "APPLICATION_FORM_REVIEW",
        m.operations.c.entity_id == application_id,
    ).with_for_update()).mappings().one_or_none()
    if operation is None:
        _completion_error("AUTH_COMPLETION_NOT_FOUND")
    if operation["cancel_requested"] is True or operation["state"] in {
            "CANCELLED", "CANCELED", "FAILED", "DISCARDED", "DEAD_LETTERED"}:
        _completion_error("AUTH_COMPLETION_REVIEW_CANCELLED")
    if operation["state"] not in {"QUEUED", "RUNNING", "COMPLETED"}:
        _completion_error("AUTH_COMPLETION_STALE")

    params = operation["params"] if isinstance(operation["params"], dict) else {}
    fingerprint = params.get("input_fingerprint")
    if (params.get("profile_id") != profile_id
            or params.get("application_id") != application_id
            or params.get("route_id") != application["route_id"]
            or params.get("provider") != "workday"
            or params.get("route_url") != route["url"]
            or params.get("profile_version") != profile_version
            or not isinstance(fingerprint, str)
            or not _FINGERPRINT.fullmatch(fingerprint)):
        _completion_error("AUTH_COMPLETION_STALE")

    return {
        "schema_version": 1,
        "profile_id": profile_id,
        "application_id": application_id,
        "review_operation_id": review_operation_id,
        "route_id": application["route_id"],
        "provider": "workday",
        "tenant": route["tenant"],
        "requisition": route["requisition"],
        "route_origin": f"{parsed_route.scheme}://{parsed_route.netloc}",
        "route_url_sha256": hashlib.sha256(route["url"].encode("utf-8")).hexdigest(),
        "profile_version": profile_version,
        "review_fingerprint": fingerprint,
        "authenticated_session_available": False,
    }


def _auth_events(connection, application_id: str, review_operation_id: str):
    rows = connection.execute(select(m.audit).where(
        m.audit.c.entity_id == application_id,
        m.audit.c.action.in_((_AUTH_DECLARED, _AUTH_REVOKED)),
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())).mappings()
    return [dict(row) for row in rows
            if isinstance(row["payload"], dict)
            and row["payload"].get("review_operation_id") == review_operation_id]


def _completion_projection(payload: dict, status: str):
    return {
        "status": status,
        "profile_id": payload["profile_id"],
        "application_id": payload["application_id"],
        "review_operation_id": payload["review_operation_id"],
        "route_id": payload["route_id"],
        "provider": payload["provider"],
        "tenant": payload["tenant"],
        "requisition": payload["requisition"],
        "route_origin": payload["route_origin"],
        "route_url_sha256": payload["route_url_sha256"],
        "profile_version": payload["profile_version"],
        "review_fingerprint": payload["review_fingerprint"],
        "declared_at": payload["declared_at"],
        "expires_at": payload["expires_at"],
        "authenticated_session_available": False,
    }


def _assert_declaration_current(payload: dict, current: dict):
    if any(payload.get(key) != current.get(key) for key in (
            "schema_version", "profile_id", "application_id", "review_operation_id",
            "route_id", "provider", "tenant", "requisition", "route_origin",
            "route_url_sha256", "profile_version", "review_fingerprint",
            "authenticated_session_available")):
        _completion_error("AUTH_COMPLETION_STALE")
    if (payload.get("declaration") != "USER_DECLARED"
            or not isinstance(payload.get("declared_at"), str)
            or not isinstance(payload.get("expires_at"), str)
            or type(payload.get("expires_in_seconds")) is not int
            or not 1 <= payload["expires_in_seconds"] <= _MAX_AUTH_DECLARATION_SECONDS):
        _completion_error("AUTH_COMPLETION_STALE")


def record_user_auth_completion(store, profile_id: str, application_id: str,
                                review_operation_id: str, *,
                                expected_route_url: str,
                                expires_in_seconds: int = 900) -> dict:
    """Persist a bounded USER_DECLARED marker, never an authenticated session.

    The value is bound to one current Workday route, profile version and public
    form-review fingerprint. It does not inspect cookies, credentials, browser
    state, or authorize a fetch, retry, resume, or submission.
    """
    if (type(expires_in_seconds) is not int
            or not 1 <= expires_in_seconds <= _MAX_AUTH_DECLARATION_SECONDS):
        _completion_error("AUTH_COMPLETION_REQUEST_INVALID")
    if (not isinstance(expected_route_url, str) or not expected_route_url.strip()
            or len(expected_route_url) > 2048
            or any(not isinstance(value, str) or not value.strip() or len(value) > 128
                   for value in (profile_id, application_id, review_operation_id))):
        _completion_error("AUTH_COMPLETION_REQUEST_INVALID")

    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        current = _completion_identity(
            connection, profile_id, application_id, review_operation_id,
            expected_route_url=expected_route_url,
        )
        events = _auth_events(connection, application_id, review_operation_id)
        if events:
            latest = events[0]
            payload = latest["payload"]
            _assert_declaration_current(payload, current)
            if latest["action"] == _AUTH_REVOKED:
                _completion_error("AUTH_COMPLETION_REVOKED")
            try:
                expires_at = datetime.fromisoformat(payload["expires_at"])
            except (KeyError, TypeError, ValueError):
                _completion_error("AUTH_COMPLETION_STALE")
            if expires_at.tzinfo is None or expires_at <= _utc_now():
                _completion_error("AUTH_COMPLETION_EXPIRED")
            if payload.get("expires_in_seconds") != expires_in_seconds:
                _completion_error("AUTH_COMPLETION_CONFLICT")
            return _completion_projection(payload, "USER_DECLARED")

        declared_time = _utc_now().astimezone(timezone.utc)
        declared_at = declared_time.isoformat()
        expires_at = (declared_time + timedelta(seconds=expires_in_seconds)).isoformat()
        payload = {
            **current,
            "declaration": "USER_DECLARED",
            "expires_in_seconds": expires_in_seconds,
            "declared_at": declared_at,
            "expires_at": expires_at,
        }
        store._audit(connection, application_id, _AUTH_DECLARED, payload)
        return _completion_projection(payload, "USER_DECLARED")


def current_user_auth_completion(store, profile_id: str, application_id: str,
                                 review_operation_id: str) -> dict:
    """Read a still-current declaration without renewing or fetching a session."""
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        current = _completion_identity(
            connection, profile_id, application_id, review_operation_id,
        )
        events = _auth_events(connection, application_id, review_operation_id)
        if not events:
            _completion_error("AUTH_COMPLETION_NOT_FOUND")
        latest = events[0]
        payload = latest["payload"]
        _assert_declaration_current(payload, current)
        if latest["action"] == _AUTH_REVOKED:
            _completion_error("AUTH_COMPLETION_REVOKED")
        try:
            expires_at = datetime.fromisoformat(payload["expires_at"])
        except (KeyError, TypeError, ValueError):
            _completion_error("AUTH_COMPLETION_STALE")
        if expires_at.tzinfo is None or expires_at <= _utc_now():
            _completion_error("AUTH_COMPLETION_EXPIRED")
        return _completion_projection(payload, "USER_DECLARED")


def revoke_user_auth_completion(store, profile_id: str, application_id: str,
                                review_operation_id: str) -> dict:
    """Append a durable revocation for this one review without changing app state."""
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        current = _completion_identity(
            connection, profile_id, application_id, review_operation_id,
        )
        events = _auth_events(connection, application_id, review_operation_id)
        if not events:
            _completion_error("AUTH_COMPLETION_NOT_FOUND")
        latest = events[0]
        payload = latest["payload"]
        _assert_declaration_current(payload, current)
        if latest["action"] == _AUTH_REVOKED:
            return _completion_projection(payload, "REVOKED")
        revoked = {**payload, "revoked_at": now()}
        store._audit(connection, application_id, _AUTH_REVOKED, revoked)
        return _completion_projection(revoked, "REVOKED")


def _browser_wait_ms(check, maximum_ms):
    """Never pass Playwright zero (unbounded) or exceed the owning budget."""
    if check is not None:
        check()
    remaining_seconds = getattr(check, "remaining_seconds", None)
    if not callable(remaining_seconds):
        return maximum_ms
    remaining = remaining_seconds()
    if (type(remaining) not in (int, float) or not math.isfinite(remaining)
            or remaining < .001):
        raise TimeoutError("Manual auth budget expired or invalid")
    return min(maximum_ms, int(remaining * 1000))


def _manual_login_url(mock_origin: str, requisition: str, client: MockClient) -> str | None:
    """Build the one supported fixture login URL without trusting stored route paths."""
    if not _SAFE_REQUISITION.fullmatch(requisition):
        return None
    origin = urlsplit(mock_origin)
    if (origin.scheme != "http" or not origin.netloc or origin.username or origin.password
            or origin.path not in ("", "/") or origin.query or origin.fragment):
        return None
    login = urlunsplit((origin.scheme, origin.netloc,
                        f"/ats/login/{quote(requisition, safe='')}", "", ""))
    return login if client.allowed(login) else None


def _manual_intervention_url(mock_origin: str, route: dict, client: MockClient) -> str | None:
    """Return only the exact fictional challenge page saved on this mock route."""
    if (not isinstance(route, dict)
            or route.get("provider") != "mock-ats"
            or not isinstance(route.get("requisition"), str)
            or not _SAFE_REQUISITION.fullmatch(route["requisition"])
            or not isinstance(route.get("url"), str)
            or not 1 <= len(route["url"]) <= 2048):
        return None
    try:
        origin = urlsplit(mock_origin)
        saved = urlsplit(route["url"])
    except (TypeError, ValueError):
        return None
    expected_path = f"/ats/apply/{quote(route['requisition'], safe='')}"
    if (origin.scheme != "http" or not origin.netloc or origin.username or origin.password
            or origin.path not in ("", "/") or origin.query or origin.fragment
            or saved.scheme != origin.scheme or saved.netloc != origin.netloc
            or saved.path != expected_path or saved.query != "challenge=true"
            or saved.fragment):
        return None
    return route["url"] if client.allowed(route["url"]) else None


def _has_reparse_component(path: Path) -> bool:
    """Reject aliases before a private browser profile path is canonicalized."""
    try:
        absolute = path.absolute()
        current = Path(absolute.anchor)
        for part in absolute.parts[1:]:
            current = current / part
            if (current.is_symlink()
                    or (hasattr(current, "is_junction") and current.is_junction())):
                return True
        return False
    except (OSError, RuntimeError, ValueError):
        return True


def _resolve_auth_attempt(store, application_id: str, attempt_id: str,
                          output_dir: str | Path, *, challenge_intervention=False):
    """Return the exact persisted mock attempt and its private browser profile."""
    if (not isinstance(application_id, str)
            or not _FINGERPRINT.fullmatch(application_id)):
        return None
    # Reconstruct a fixed-width hexadecimal filename after strict validation.
    # Keep raw request text out of filesystem paths, including read-only probes.
    application_path_id = f"{int(application_id, 16):064x}"
    if application_path_id != application_id:
        return None
    if not isinstance(attempt_id, str) or not _ATTEMPT_ID.fullmatch(attempt_id):
        return None

    workspace = store.workspace_status()
    if workspace.get("state") != "ACTIVE" or workspace.get("operation_mode") != "FIXTURE":
        return None

    try:
        application = store.application(application_id)
    except Exception:
        return None
    expected_state = "USER_INTERVENTION_REQUIRED" if challenge_intervention else "AUTH_REQUIRED"
    if application.get("target") != "MOCK" or application.get("state") != expected_state:
        return None

    with store.engine.connect() as connection:
        route = connection.execute(select(m.routes).where(
            m.routes.c.id == application["route_id"])).mappings().one_or_none()
        latest_attempt = connection.execute(select(m.attempts).where(
            m.attempts.c.application_id == application_id).order_by(
                m.attempts.c.started_at.desc(), m.attempts.c.id.desc()).limit(1)
        ).mappings().one_or_none()
        selected_attempt = connection.execute(select(m.attempts).where(
            m.attempts.c.id == attempt_id,
            m.attempts.c.application_id == application_id,
        )).mappings().one_or_none()

        if challenge_intervention:
            started = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.id == identity("application-attempt-event-v1",
                                          "APPLICATION_ATTEMPT_STARTED_V1", attempt_id)
            )).scalar_one_or_none()
            snapshot = started.get("snapshot") if isinstance(started, dict) else None
            finished = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.id == identity("application-attempt-event-v1",
                                          "APPLICATION_ATTEMPT_FINISHED_V1", attempt_id)
            )).scalar_one_or_none()
            from services.applications.attempt_history import input_fingerprint

            started_fingerprint = (started.get("input_fingerprint")
                                   if isinstance(started, dict) else None)
        else:
            snapshot = finished = started_fingerprint = None

    if (route is None or route["provider"] != "mock-ats" or latest_attempt is None
            or selected_attempt is None or latest_attempt["id"] != attempt_id
            or selected_attempt["state"] != expected_state
            or "NAVIGATE:COMPLETED" not in (selected_attempt["steps"] or [])):
        return None

    if challenge_intervention:
        if (not isinstance(snapshot, dict)
                or not isinstance(finished, dict)
                or started.get("schema_version") != 1
                or started.get("attempt_id") != attempt_id
                or not isinstance(started_fingerprint, str)
                or input_fingerprint(snapshot) != started_fingerprint
                or finished.get("state") != "USER_INTERVENTION_REQUIRED"
                or finished.get("attempt_id") != attempt_id
                or snapshot.get("profile_id") != application.get("profile_id")
                or snapshot.get("profile_version") != application.get("profile_version")
                or snapshot.get("document_version") != application.get("document_version")
                or snapshot.get("route_id") != application.get("route_id")
                or snapshot.get("provider") != "mock-ats"
                or snapshot.get("requisition") != route.get("requisition")
                or not isinstance(snapshot.get("route_url_sha256"), str)
                or hashlib.sha256(route["url"].encode("utf-8")).hexdigest()
                   != snapshot["route_url_sha256"]):
            return None

    try:
        configured_root = Path(output_dir)
        configured_application_root = configured_root / application_path_id
        from services.applications.browser_profiles import browser_profile_path
        configured_profile = browser_profile_path(configured_application_root)
        configured_paths = (
            configured_root, configured_application_root, configured_profile,
        )
        if any(_has_reparse_component(path) for path in configured_paths):
            return None
        root = os.path.realpath(configured_root)
        application_root = os.path.realpath(configured_application_root)
        profile = os.path.realpath(configured_profile)
        root_prefix = root.rstrip(os.sep) + os.sep
        application_prefix = application_root.rstrip(os.sep) + os.sep
        # Recheck the original names after resolution so an alias introduced
        # during validation cannot authorize a redirected session profile.
        if (any(_has_reparse_component(path) for path in configured_paths)
                or not application_root.startswith(root_prefix)
                or not profile.startswith(application_prefix)
                or not os.path.isdir(profile)):
            return None
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    return dict(route), Path(profile)


def open_manual_auth_window(store, application_id: str, attempt_id: str,
                            mock_origin: str, output_dir: str | Path,
                            check=None, on_process=None,
                            challenge_intervention=False) -> str:
    """Open the attempt's existing mock profile and wait for the user to close it.

    This function never queues or reruns an application. It does not inspect,
    persist, or log credentials or cookies. The caller must expose it only from
    an explicit user action and keep the application in AUTH_REQUIRED until a
    separate explicit rerun is requested.
    """
    if (not isinstance(application_id, str)
            or not _FINGERPRINT.fullmatch(application_id)):
        return STALE
    application_path_id = os.path.basename(application_id)
    if application_path_id != application_id:
        return STALE
    resolved = _resolve_auth_attempt(store, application_id, attempt_id, output_dir,
                                     challenge_intervention=challenge_intervention)
    if resolved is None:
        return STALE
    route, profile = resolved

    try:
        configured_root = Path(output_dir)
        configured_application_root = configured_root / application_path_id
        configured_paths = (configured_root, configured_application_root)
        if any(_has_reparse_component(path) for path in configured_paths):
            return STALE
        root = os.path.realpath(configured_root)
        application_root = os.path.realpath(configured_application_root)
        root_prefix = root.rstrip(os.sep) + os.sep
        # Bind the diagnostics root independently of the earlier session
        # lookup, including an alias introduced between validation and use.
        if (any(_has_reparse_component(path) for path in configured_paths)
                or not application_root.startswith(root_prefix)):
            return STALE
    except (OSError, RuntimeError, TypeError, ValueError):
        return STALE

    client = None
    try:
        client = MockClient(mock_origin, check=check)
        if not client.allowed(route["url"]):
            client.close()
            return STALE
        login_url = (_manual_intervention_url(mock_origin, route, client)
                     if challenge_intervention
                     else _manual_login_url(mock_origin, route["requisition"], client))
        if login_url is None:
            client.close()
            return STALE
    except Exception:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        return OPEN_UNAVAILABLE
    return run_browser(profile, login_url, client, check=check, on_process=on_process,
                       debug_capture=os.environ.get("MJOBS_BROWSER_DEBUG_CAPTURE", "0") == "1",
                       application_root=Path(application_root))


def _diagnostic_capture_root(profile: Path, application_root: Path | None) -> Path | None:
    """Bind diagnostics to an explicit application and its pinned session.

    Never infer the application from the profile's parent: named profiles add
    another level, and a valid label can itself be 'browser-profile'. Missing or
    mismatched roots omit optional diagnostics without redirecting a session.
    """
    if application_root is None:
        return None
    try:
        from services.applications.browser_profiles import browser_profile_path

        root, selected = Path(application_root), Path(profile)
        if (not root.is_dir() or not selected.is_dir()
                or _has_reparse_component(root) or _has_reparse_component(selected)):
            return None
        expected = browser_profile_path(root)
        if expected.resolve(strict=True) != selected.resolve(strict=True):
            return None
        # Preserve lexical alias checks across resolution before authorizing a
        # write beside the profile exclusion tree.
        if any(_has_reparse_component(path) for path in (root, selected, expected)):
            return None
        return root.resolve(strict=True) / "debug-captures"
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def run_browser(profile: Path, login_url: str, client: MockClient,
                *, check=None, on_process=None, debug_capture=False,
                application_root: Path | None = None) -> str:
    """Run the validated fixture window in the caller's containment boundary."""
    context = None
    launch_attempted = False
    close_confirmed = False
    page = None
    browser_events = []
    step = "MANUAL_AUTH_NAVIGATE"
    try:
        if check is not None:
            check()
        capture_root = _diagnostic_capture_root(profile, application_root) if debug_capture is True else None

        # Import lazily so unsupported local runtimes fail closed without
        # preventing the API from serving unrelated application workflows.
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        with sync_playwright() as playwright:
            launch_timeout = _browser_wait_ms(check, 15000)
            from services.applications.browser_profiles import begin_owned_browser_session
            owned_session = begin_owned_browser_session(profile)
            launch_attempted = True
            try:
                context = playwright.chromium.launch_persistent_context(
                    str(profile), headless=False, args=["--disable-gpu", "--enable-automation"], timeout=launch_timeout)
            except BaseException:
                # Launch failure does not prove the browser exited. Keep the gate closed.
                owned_session.abandon()
                raise
            owner_recorded = False
            try:
                if on_process is not None:
                    from services.applications.browser_process import capture_browser_identity

                    # Persist before navigation or any wait for user input. A
                    # crash before this observation remains unknown and held.
                    on_process(capture_browser_identity(context, profile))
                owner_recorded = True
                context.route("**/*", lambda browser_route: (
                    browser_route.continue_()
                    if client.allowed(browser_route.request.url)
                    else browser_route.abort()))
                page = context.pages[0] if context.pages else context.new_page()
                if capture_root is not None:
                    subscribe_debug_events(page, browser_events)
                page.goto(login_url, wait_until="domcontentloaded",
                          timeout=_browser_wait_ms(check, 15000))
                step = "MANUAL_AUTH_WAIT"
                while not page.is_closed():
                    try:
                        page.wait_for_timeout(_browser_wait_ms(check, 250))
                    except PlaywrightError:
                        # The user can close the window while the wait is in
                        # flight. A transport failure with a live page remains
                        # unavailable; it is not evidence of a user close.
                        if not page.is_closed():
                            raise
                        break
            except Exception as error:
                if capture_root is not None:
                    try:
                        capture_browser_failure(page, capture_root,
                            attempt_id=secrets.token_hex(16), step=step, configured_url=login_url,
                            error=error, events=browser_events, check=check)
                    except Exception:
                        pass
                raise
            finally:
                # The context needs its live driver even after the page closes.
                # Cleanup must precede sync_playwright's __exit__ on every path.
                try:
                    context.close()
                except BaseException:
                    owned_session.abandon()
                    raise
                close_confirmed = True
                # The owned browser has exited. End the session: remove only the
                # capability ACEs absent from the pre-launch baseline. A failure
                # leaves the reuse gate closed.
                if owned_session.end() and owner_recorded:
                    from services.applications.browser_profile_metadata import record_browser_profile_use

                    # The process owner was recorded first. This advisory
                    # observation cannot authorize authentication, retry, or
                    # submission. It waits for the session to end because a live
                    # Chromium's ACEs make the reuse gate refuse the profile.
                    login_origin = urlsplit(login_url)
                    record_browser_profile_use(
                        application_root, profile, provider="mock-ats",
                        site=urlunsplit((login_origin.scheme, login_origin.netloc, "", "", "")))
        return MANUAL_AUTH_WINDOW_CLOSED
    except Exception:
        # Browser/desktop availability errors can include local profile paths
        # or page URLs; return only a stable, value-free status.
        # A failed launch may have created a process without returning its
        # context. No context handle means we cannot confirm browser closure.
        if launch_attempted and not close_confirmed:
            return "CLOSE_UNCONFIRMED"
        return OPEN_UNAVAILABLE
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                if launch_attempted and not close_confirmed:
                    return "CLOSE_UNCONFIRMED"
                return OPEN_UNAVAILABLE
