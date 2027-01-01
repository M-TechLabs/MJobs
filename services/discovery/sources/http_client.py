"""Shared bounded HTTP contract for public source adapters.

One request-owning client supplies the same timeout, redirect, byte, retry and
cancellation semantics to ordinary adapters without duplicating sockets,
classification or rate admission. Source inputs (URLs, query terms, headers and
bodies) are never logged or cached across requests. Provider-specific endpoints,
payloads and health states stay in each adapter.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Optional
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_transport import SourceTransport
from services.discovery.sources.retry_after import retry_after_seconds

CANCELLATION_POLL_INTERVAL = 0.05
MAX_BODY_BYTES = 5_000_000
DEFAULT_USER_AGENT = "MJobs-Discovery/1.0"
DEFAULT_ACCEPT = "application/json"
_LOGGER = logging.getLogger("mjobs.source_http")
_MAX_HEADER_VALUE_CHARS = 200
_POOL_MAX_ACTIVE_REQUESTS = 8


class _RejectAllCookiePolicy(DefaultCookiePolicy):
    """Reject response cookies and refuse to return any stored cookie."""

    def set_ok(self, cookie, request):
        return False

    def return_ok(self, cookie, request):
        return False


def _reject_all_cookies():
    # CookieJar synchronizes extraction and header generation with its own
    # lock; the stateless policy makes the shared jar safe across pool calls.
    return CookieJar(policy=_RejectAllCookiePolicy())


class _RequestCheckContext:
    """Bind a shared transport to the checker of its current request thread."""

    def __init__(self, fallback):
        self.fallback = fallback
        self.local = threading.local()

    def __call__(self):
        getattr(self.local, "check", self.fallback)()

    @contextmanager
    def using(self, check):
        previous = getattr(self.local, "check", None)
        self.local.check = check
        try:
            yield
        finally:
            if previous is None:
                try:
                    del self.local.check
                except AttributeError:
                    pass
            else:
                self.local.check = previous


class RateGate:
    """Request-spacing state that several short-lived clients may share.

    An adapter that builds a fresh client for each request (or inventory scope)
    passes one gate to all of them so provider pacing survives client turnover.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.last_request = None

    def wait(self, rate_limit, *, check, poll_interval=CANCELLATION_POLL_INTERVAL,
             remaining_seconds=None):
        """Reserve the next request slot and wait for it without busy spinning.

        The reservation and the post-wake rebase are shared by every adapter
        and SourceHttpClient so overdue wakeups cannot create back-to-back
        provider requests. ``remaining_seconds`` lets a caller cap sleep slices
        to an active operation budget; an exhausted budget raises the stable
        SOURCE_TIME_LIMIT code before dispatch.
        """
        interval = 60.0 / rate_limit
        with self.lock:
            now_mono = time.monotonic()
            # Recheck actual admission time after every wake so overdue callers
            # cannot consume expired reservations together and create a burst.
            scheduled = (now_mono if self.last_request is None
                         else max(now_mono, self.last_request + interval))
            self.last_request = scheduled
        wait = scheduled - time.monotonic()
        while wait > 0:
            check()
            sleep_for = min(wait, poll_interval)
            if remaining_seconds is not None:
                budget = remaining_seconds()
                if budget <= 0:
                    check()
                    raise SourceError("SOURCE_TIME_LIMIT")
                sleep_for = min(sleep_for, budget)
            time.sleep(sleep_for)
            wait = scheduled - time.monotonic()
        # A late wake must not leave an expired reservation that lets the next
        # caller dispatch back-to-back: rebase spacing on actual admission.
        with self.lock:
            self.last_request = max(self.last_request, time.monotonic())
        check()


@dataclass(frozen=True)
class RequestPolicy:
    """Opt-in adapter contract differences on top of the shared request path.

    Every field defaults to the shared behaviour used by the other adapters.
    Values are trusted adapter constants or callables; they never receive and
    must never log provider input beyond the response status/headers.

    status_error: called with the response for any non-redirect, non-200 status
        (including 429 and 5xx) and returns the SourceError to raise.
    content_type_error_code / invalid_json_error_code: stable codes raised for a
        wrong media type or an unparsable JSON body.
    raw_transport_errors: let httpx transport errors propagate unchanged
        (cancellation still wins) instead of SOURCE_TIMEOUT/SOURCE_NETWORK_ERROR.
    late_rate_admission: reserve request spacing only after the client, the
        cancellation watcher and the worker-budget refresh are ready, so slow
        local setup cannot consume the provider spacing.
    close_response_first: on cancellation, release the active response before the
        per-request transport instead of after it. Choose per adapter: a
        transport whose close blocks must not hold a blocked body read, while a
        body read that holds response cleanup needs the transport torn down first.
    pool_injected_transport: with pool=True, also pool an injected transport
        (closed once with the client) instead of one client per request.
    budget_exhausted_error: zero-argument factory for the exception raised when
        the worker budget is spent before dispatch or when a budget-limited
        transport timeout fires (requires raw_transport_errors for the latter).
    """

    status_error: Optional[Callable] = None
    content_type_error_code: str = "SOURCE_PAYLOAD_INVALID"
    invalid_json_error_code: str = "SOURCE_PAYLOAD_INVALID"
    raw_transport_errors: bool = False
    late_rate_admission: bool = False
    close_response_first: bool = False
    pool_injected_transport: bool = False
    budget_exhausted_error: Optional[Callable] = None


def _trusted_header(value, code):
    if (not isinstance(value, str) or not value or len(value) > _MAX_HEADER_VALUE_CHARS
            or any(ord(character) < 32 or ord(character) == 127 for character in value)):
        raise ValueError(code)
    return value


def _remaining_budget(check):
    """Resolve an optional worker-budget callback without changing check identity."""
    remaining = getattr(check, "remaining_seconds", None)
    if callable(remaining):
        return remaining
    owner = getattr(check, "__self__", None)
    if owner is None:
        return None
    try:
        remaining = vars(owner).get("remaining_seconds")
    except TypeError:
        return None
    return remaining if callable(remaining) else None


class SourceHttpClient:
    """Bounded, cancellable source requests with no source-input logging."""

    def __init__(self, *, check=None, transport=None, request_timeout=10, rate_limit=60,
                 user_agent=DEFAULT_USER_AGENT, accept=DEFAULT_ACCEPT,
                 identity_encoding_only=False,
                 max_body_bytes=MAX_BODY_BYTES,
                 watcher_name="mjobs-source-http-cancellation", log_label="source", pool=False,
                 admit_rate_limit=True, rate_gate=None, policy=None):
        if type(request_timeout) is not int or not 2 <= request_timeout <= 60:
            raise ValueError("SOURCE_INVALID_REQUEST_TIMEOUT")
        if type(rate_limit) is not int or not 1 <= rate_limit <= 600:
            raise ValueError("SOURCE_INVALID_RATE_LIMIT")
        if type(max_body_bytes) is not int or not 1_000 <= max_body_bytes <= 20_000_000:
            raise ValueError("SOURCE_INVALID_MAX_BODY_BYTES")
        if type(pool) is not bool:
            raise ValueError("SOURCE_INVALID_POOL")
        if type(identity_encoding_only) is not bool:
            raise ValueError("SOURCE_INVALID_IDENTITY_ENCODING_POLICY")
        self.transport = transport
        self.check = check or (lambda: None)
        self.request_timeout = request_timeout
        self.rate_limit = rate_limit
        self.user_agent = _trusted_header(user_agent, "SOURCE_INVALID_USER_AGENT")
        self.accept = _trusted_header(accept, "SOURCE_INVALID_ACCEPT")
        self.identity_encoding_only = identity_encoding_only
        self.max_body_bytes = max_body_bytes
        self.admit_rate_limit = bool(admit_rate_limit)
        # Trusted adapter constants only; never provider or operation input.
        self.watcher_name = watcher_name
        self.log_label = log_label
        self.pool = pool
        self._rate_gate = rate_gate if rate_gate is not None else RateGate()
        self.policy = policy if policy is not None else RequestPolicy()
        self._pool_check_context = _RequestCheckContext(self.check)
        # Keep this client's active requests bounded while SourceTransport
        # owns its separately bounded HTTPX connection pool.
        self._pool_slots = threading.BoundedSemaphore(_POOL_MAX_ACTIVE_REQUESTS)
        self._pool_lock = threading.Lock()
        self._pool_close_lock = threading.Lock()
        self._pool_client = None
        self._pool_closed = False

    @property
    def _last_request(self):
        return self._rate_gate.last_request

    @_last_request.setter
    def _last_request(self, value):
        self._rate_gate.last_request = value

    @property
    def _rate_lock(self):
        return self._rate_gate.lock

    def _request_headers(self):
        headers = {"User-Agent": self.user_agent, "Accept": self.accept}
        if self.identity_encoding_only:
            headers["Accept-Encoding"] = "identity"
        return headers

    def _get_pool_client(self):
        with self._pool_lock:
            if self._pool_closed:
                raise SourceError("SOURCE_HTTP_CLIENT_CLOSED")
            if self._pool_client is None:
                # An injected transport (deterministic tests) is pooled as is and
                # closed once with the client; otherwise own a bounded transport.
                transport = (self.transport if self.transport is not None
                             else SourceTransport(self._pool_check_context))
                self._pool_client = httpx.Client(
                    transport=transport, timeout=self.request_timeout,
                    follow_redirects=False, trust_env=False,
                    headers=self._request_headers(),
                    cookies=_reject_all_cookies())
            return self._pool_client

    def _acquire_pool_slot(self, check):
        while True:
            check()
            if not self._pool_slots.acquire(timeout=CANCELLATION_POLL_INTERVAL):
                continue
            with self._pool_lock:
                if self._pool_closed:
                    self._pool_slots.release()
                    raise SourceError("SOURCE_HTTP_CLIENT_CLOSED")
            return

    def _uses_pool(self, transport):
        # An injected transport is per-request unless the adapter opts in.
        return self.pool and (transport is None or self.policy.pool_injected_transport)

    @contextmanager
    def _request_client(self, transport, request_timeout, check):
        if self._uses_pool(transport):
            self._acquire_pool_slot(check)
            try:
                client = self._get_pool_client()
                with self._pool_check_context.using(check):
                    yield client
            finally:
                self._pool_slots.release()
            return

        request_transport = transport if transport is not None else SourceTransport(check)
        with httpx.Client(transport=request_transport, timeout=request_timeout,
                          follow_redirects=False, trust_env=False,
                          headers=self._request_headers(),
                          cookies=_reject_all_cookies()) as client:
            yield client

    @property
    def is_closed(self):
        with self._pool_lock:
            return self._pool_closed

    def close(self):
        """Close this client's owned pool after in-flight requests release it."""
        with self._pool_close_lock:
            with self._pool_lock:
                if self._pool_closed:
                    return
                self._pool_closed = True
            for _ in range(_POOL_MAX_ACTIVE_REQUESTS):
                self._pool_slots.acquire()
            try:
                with self._pool_lock:
                    client = self._pool_client
                    self._pool_client = None
                if client is not None:
                    client.close()
            finally:
                for _ in range(_POOL_MAX_ACTIVE_REQUESTS):
                    self._pool_slots.release()

    def __enter__(self):
        with self._pool_lock:
            if self._pool_closed:
                raise SourceError("SOURCE_HTTP_CLIENT_CLOSED")
        return self

    def __exit__(self, *_exc_info):
        self.close()

    def _log(self, outcome, status=None, retry_seconds=None):
        # Deliberately no URL, query, header, body, exception text or credential.
        _LOGGER.debug("source_http label=%s outcome=%s status=%s retry_seconds=%s",
                      self.log_label, outcome, status, retry_seconds)

    def _wait_for_rate_limit(self, poll_interval=CANCELLATION_POLL_INTERVAL, *, check=None):
        # Admission belongs to the request budget too, including callers whose
        # explicit deadline is shorter than the durable worker's budget.
        check = self.check if check is None else check
        self._rate_gate.wait(self.rate_limit, check=check, poll_interval=poll_interval)

    def _budget_exhausted(self):
        factory = self.policy.budget_exhausted_error
        return factory() if factory is not None else SourceError("SOURCE_TIME_LIMIT")

    def get_json(self, url, *, params=None, poll_interval=CANCELLATION_POLL_INTERVAL,
                 content_type=None, parse_constant=None, parse_float=None,
                 absolute_deadline=None, response_chunk_size=None):
        """Return one parsed JSON payload or a stable SourceError."""
        if response_chunk_size is not None and (type(response_chunk_size) is not int
                                                 or response_chunk_size <= 0):
            raise ValueError("SOURCE_INVALID_RESPONSE_CHUNK_SIZE")
        return self._request("GET", url, params=params, poll_interval=poll_interval,
                             content_type=content_type, decode_json=True,
                             parse_constant=parse_constant, parse_float=parse_float,
                             absolute_deadline=absolute_deadline,
                             response_chunk_size=response_chunk_size)

    def get_bytes(self, url, *, params=None, poll_interval=CANCELLATION_POLL_INTERVAL,
                  content_type=None, absolute_deadline=None,
                  redirect_error_code="SOURCE_REDIRECT_BLOCKED",
                  response_chunk_size=None):
        """Return bounded raw response bytes using the same request policy as JSON."""
        if redirect_error_code not in {"SOURCE_REDIRECT_BLOCKED", "SOURCE_UNAVAILABLE"}:
            raise ValueError("SOURCE_INVALID_REDIRECT_ERROR_CODE")
        if response_chunk_size is not None and (type(response_chunk_size) is not int
                                                 or response_chunk_size <= 0):
            raise ValueError("SOURCE_INVALID_RESPONSE_CHUNK_SIZE")
        return self._request("GET", url, params=params, poll_interval=poll_interval,
                             content_type=content_type, decode_json=False,
                             absolute_deadline=absolute_deadline,
                             redirect_error_code=redirect_error_code,
                             response_chunk_size=response_chunk_size)

    def get_bytes_with_content_type(self, url, *, params=None,
                                    poll_interval=CANCELLATION_POLL_INTERVAL,
                                    content_type=None, absolute_deadline=None,
                                    redirect_error_code="SOURCE_REDIRECT_BLOCKED",
                                    response_chunk_size=None):
        """Return bounded response bytes and the validated media type."""
        if response_chunk_size is not None and (type(response_chunk_size) is not int
                                                 or response_chunk_size <= 0):
            raise ValueError("SOURCE_INVALID_RESPONSE_CHUNK_SIZE")
        return self._request("GET", url, params=params, poll_interval=poll_interval,
                             content_type=content_type, decode_json=False,
                             absolute_deadline=absolute_deadline,
                             redirect_error_code=redirect_error_code,
                             response_chunk_size=response_chunk_size,
                             include_content_type=True)

    def post_json_stream(self, url, *, payload, headers, absolute_deadline,
                         connect_timeout, expected_status, consume):
        """POST once and consume a bounded stream while the response is open.

        The consumer receives response headers and a checked byte iterator and
        may return early (for example, after a matching SSE event). The POST
        is never replayed, and neither request nor response data is cached.
        """
        return self._request(
            "POST", url, params=None, poll_interval=CANCELLATION_POLL_INTERVAL,
            decode_json=False, absolute_deadline=absolute_deadline,
            request_json=payload, headers=headers, connect_timeout=connect_timeout,
            expected_status=expected_status, consume=consume,
        )

    def _request(self, method, url, *, params, poll_interval, content_type=None,
                 decode_json, parse_constant=None, parse_float=None,
                 absolute_deadline=None, redirect_error_code="SOURCE_REDIRECT_BLOCKED",
                 response_chunk_size=None, include_content_type=False,
                 request_json=None, headers=None, connect_timeout=None,
                 expected_status=200, consume=None):
        if self.is_closed:
            raise SourceError("SOURCE_HTTP_CLIENT_CLOSED")
        self.check()
        if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
            raise SourceError("SOURCE_TIME_LIMIT")
        transport = self.transport
        policy = self.policy
        admit = transport is None and self.admit_rate_limit
        def request_check():
            self.check()
            if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
                raise SourceError("SOURCE_TIME_LIMIT")

        if admit and not policy.late_rate_admission:
            self._wait_for_rate_limit(poll_interval, check=request_check)

        request_check()

        remaining_budget = _remaining_budget(self.check)
        request_timeout = float(self.request_timeout)
        budget_deadline = None
        budget_limited_timeout = False
        if callable(remaining_budget):
            if policy.late_rate_admission:
                request_timeout = min(request_timeout, remaining_budget())
            else:
                remaining = remaining_budget()
                if remaining <= 0:
                    # Preserve an authoritative local stop before reporting
                    # the exhausted local budget; never dispatch on it.
                    request_check()
                    raise self._budget_exhausted()
                budget_deadline = time.monotonic() + remaining
                budget_limited_timeout = remaining <= request_timeout
                request_timeout = min(request_timeout, remaining)
        if absolute_deadline is not None:
            request_timeout = min(request_timeout, max(0.001, absolute_deadline - time.monotonic()))

        pooled = self._uses_pool(transport)
        with self._request_client(transport, request_timeout, request_check) as client:
            stop_watcher = threading.Event()
            cancellation_errors = []
            active_response = []
            request_lock = threading.Lock()
            request_active = [True]
            response_content_type = None

            def interrupt_request(error=None):
                # Close a per-request transport before response cleanup: a blocked
                # body read can hold the response's cleanup, so the transport must
                # be torn down first (restores the ordering from d52630068, #770).
                with request_lock:
                    if not request_active[0]:
                        return
                    if error is not None:
                        cancellation_errors.append(error)
                    current_client = client
                    response = active_response[0] if active_response else None

                def close_client():
                    if not pooled:
                        try:
                            current_client.close()
                        except Exception:
                            pass

                def close_response():
                    if response is not None:
                        try:
                            response.close()
                        except Exception:
                            pass

                for close in ((close_response, close_client) if policy.close_response_first
                              else (close_client, close_response)):
                    close()

            def watch_cancellation():
                while not stop_watcher.wait(poll_interval):
                    try:
                        request_check()
                    except BaseException as error:
                        interrupt_request(error)
                        return

            watcher = threading.Thread(target=watch_cancellation,
                                       name=self.watcher_name, daemon=True)
            watcher.start()
            try:
                try:
                    if policy.late_rate_admission:
                        # Local setup and the budget refresh may read durable
                        # control state; finish both before pacing admission.
                        # The callback returns time remaining after its own
                        # read, so its latency is not subtracted twice.
                        if callable(remaining_budget):
                            remaining = remaining_budget()
                            budget_deadline = time.monotonic() + remaining
                        if admit:
                            self._wait_for_rate_limit(poll_interval, check=request_check)
                        else:
                            request_check()
                        request_timeout = float(self.request_timeout)
                        if budget_deadline is not None:
                            available = budget_deadline - time.monotonic()
                            if available <= 0:
                                # Preserve an authoritative local stop first;
                                # this path never dispatches a request.
                                request_check()
                                raise self._budget_exhausted()
                            budget_limited_timeout = available <= request_timeout
                            request_timeout = min(request_timeout, available)
                        if absolute_deadline is not None:
                            request_timeout = min(request_timeout, max(
                                0.001, absolute_deadline - time.monotonic()))
                    elif budget_deadline is not None:
                        available = budget_deadline - time.monotonic()
                        if available <= 0:
                            request_check()
                            raise self._budget_exhausted()
                        budget_limited_timeout = available <= request_timeout
                        request_timeout = min(request_timeout, available)
                        if absolute_deadline is not None:
                            request_timeout = min(request_timeout, max(
                                0.001, absolute_deadline - time.monotonic()))
                    request_check()
                    if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
                        raise SourceError("SOURCE_TIME_LIMIT")
                    if connect_timeout is not None:
                        request_timeout = min(request_timeout, absolute_deadline - time.monotonic())
                        if request_timeout <= 0:
                            raise SourceError("SOURCE_TIME_LIMIT")
                        request_timeout = httpx.Timeout(
                            request_timeout, connect=min(connect_timeout, request_timeout))
                    with client.stream(method, url, params=params, json=request_json, headers=headers,
                                       timeout=request_timeout) as response:
                        active_response.append(response)
                        if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
                            raise SourceError("SOURCE_TIME_LIMIT")
                        if response.is_redirect or (method == "POST" and 300 <= response.status_code < 400):
                            self._log(redirect_error_code, response.status_code)
                            raise SourceError(redirect_error_code,
                                              retry_seconds=300 if redirect_error_code == "SOURCE_UNAVAILABLE" else 60)

                        if policy.status_error is not None and response.status_code != expected_status:
                            self._log("SOURCE_PROVIDER_STATUS", response.status_code)
                            raise policy.status_error(response)

                        if response.status_code == 429:
                            retry_seconds = retry_after_seconds(
                                response.headers.get("retry-after"))
                            self._log("SOURCE_RATE_LIMITED", 429, retry_seconds)
                            raise SourceError("SOURCE_RATE_LIMITED",
                                              retry_seconds=retry_seconds)

                        if response.status_code >= 500:
                            retry_seconds = retry_after_seconds(
                                response.headers.get("retry-after"),
                                default=300, minimum=300)
                            self._log("SOURCE_SERVER_ERROR", response.status_code, retry_seconds)
                            raise SourceError("SOURCE_SERVER_ERROR",
                                              retry_seconds=retry_seconds)

                        if response.status_code != expected_status:
                            self._log("SOURCE_UNAVAILABLE", response.status_code, 300)
                            raise SourceError("SOURCE_UNAVAILABLE", retry_seconds=300)

                        if (self.identity_encoding_only
                                and response.headers.get("content-encoding", "").strip().casefold()
                                not in {"", "identity"}):
                            self._log("SOURCE_PAYLOAD_INVALID", response.status_code)
                            raise SourceError("SOURCE_PAYLOAD_INVALID")

                        if content_type is not None:
                            media_type = response.headers.get("content-type", "").partition(";")[0].strip().casefold()
                            accepted_types = ((content_type,) if isinstance(content_type, str)
                                              else tuple(content_type))
                            if media_type not in accepted_types:
                                self._log("SOURCE_PAYLOAD_INVALID", response.status_code)
                                raise SourceError(policy.content_type_error_code)
                            response_content_type = media_type

                        lengths = response.headers.get_list("content-length")
                        if lengths:
                            if (len(lengths) != 1 or not lengths[0].isascii()
                                    or not lengths[0].isdigit()):
                                self._log("SOURCE_PAYLOAD_INVALID", response.status_code)
                                raise SourceError("SOURCE_PAYLOAD_INVALID")
                            if (len(lengths[0]) > 12
                                    or int(lengths[0]) > self.max_body_bytes):
                                self._log("SOURCE_PAYLOAD_LIMIT", response.status_code)
                                raise SourceError("SOURCE_PAYLOAD_LIMIT")

                        body_budget = max(5, min(120, self.request_timeout * 2))
                        # Remember when the local worker budget, rather than a
                        # provider cap, selected the total-body deadline.
                        budget_limited_body = False
                        if callable(remaining_budget):
                            remaining = remaining_budget()
                            budget_limited_body = remaining <= body_budget
                            body_budget = min(body_budget, remaining)
                        deadline = time.monotonic() + body_budget
                        if absolute_deadline is not None:
                            deadline = min(deadline, absolute_deadline)

                        def enforce_body_deadline():
                            if time.monotonic() >= deadline:
                                if cancellation_errors:
                                    raise cancellation_errors[0]
                                if budget_limited_body:
                                    # The local callback raises its own
                                    # authoritative stop once the budget is
                                    # spent; while time remains it may also
                                    # observe cancellation. An expired local
                                    # stop wins over the provider timeout
                                    # classification.
                                    remaining_budget()
                                    if cancellation_errors:
                                        raise cancellation_errors[0]
                                self._log("SOURCE_TIME_LIMIT", response.status_code)
                                try:
                                    response.close()
                                except Exception:
                                    pass
                                raise SourceError("SOURCE_TIME_LIMIT")

                        def bounded_chunks():
                            received = 0
                            # A slow-drip body cannot postpone cancellation or the deadline.
                            for chunk in response.iter_bytes(chunk_size=response_chunk_size):
                                enforce_body_deadline()
                                request_check()
                                enforce_body_deadline()
                                received += len(chunk)
                                if received > self.max_body_bytes:
                                    self._log("SOURCE_PAYLOAD_LIMIT", response.status_code)
                                    raise SourceError("SOURCE_PAYLOAD_LIMIT")
                                yield chunk

                        if consume is None:
                            content = bytearray()
                            for chunk in bounded_chunks():
                                content.extend(chunk)
                        else:
                            payload = consume(response.headers, bounded_chunks())
                        enforce_body_deadline()
                        request_check()
                        if cancellation_errors:
                            raise cancellation_errors[0]
                        if decode_json:
                            try:
                                payload = json.loads(content, parse_constant=parse_constant,
                                                     parse_float=parse_float)
                            except Exception as exc:
                                self._log("SOURCE_PAYLOAD_INVALID", response.status_code)
                                raise SourceError(policy.invalid_json_error_code) from exc
                        elif consume is None:
                            payload = bytes(content)
                        enforce_body_deadline()
                except httpx.TimeoutException as exc:
                    if cancellation_errors:
                        raise cancellation_errors[0]
                    if policy.raw_transport_errors:
                        if budget_limited_timeout:
                            # A worker-budget cutoff can beat the watcher; keep
                            # its authoritative local stop before any provider
                            # fault. A shorter provider cap stays a provider
                            # failure and never acquires a later worker stop.
                            request_check()
                            if cancellation_errors:
                                raise cancellation_errors[0]
                            if time.monotonic() >= budget_deadline:
                                raise self._budget_exhausted() from exc
                        elif (absolute_deadline is not None
                              and time.monotonic() >= absolute_deadline):
                            # An explicit operation deadline remains
                            # authoritative even when a raw provider timeout
                            # arrives late; an early provider timeout stays a
                            # provider failure.
                            request_check()
                            if cancellation_errors:
                                raise cancellation_errors[0]
                        raise
                    request_check()
                    if cancellation_errors:
                        raise cancellation_errors[0]
                    if (budget_limited_timeout and budget_deadline is not None
                            and time.monotonic() >= budget_deadline):
                        raise self._budget_exhausted() from exc
                    self._log("SOURCE_TIMEOUT", retry_seconds=120)
                    raise SourceError("SOURCE_TIMEOUT", retry_seconds=120) from exc
                except httpx.HTTPError as exc:
                    if cancellation_errors:
                        raise cancellation_errors[0]
                    budget_expired = (
                        budget_deadline is not None
                        and time.monotonic() >= budget_deadline
                    )
                    deadline_expired = (
                        absolute_deadline is not None
                        and time.monotonic() >= absolute_deadline
                    )
                    if policy.raw_transport_errors:
                        # Cancellation and the local deadline still win over a
                        # late transport error, just as for timeout exceptions.
                        if budget_expired or deadline_expired:
                            request_check()
                            if cancellation_errors:
                                raise cancellation_errors[0]
                            if (budget_deadline is not None
                                    and time.monotonic() >= budget_deadline):
                                raise self._budget_exhausted() from exc
                            if (absolute_deadline is not None
                                    and time.monotonic() >= absolute_deadline):
                                raise SourceError("SOURCE_TIME_LIMIT") from exc
                        elif budget_deadline is None and absolute_deadline is None:
                            # Without a client-known deadline the worker stop
                            # remains the local authority and keeps its exact
                            # exception identity.
                            request_check()
                            if cancellation_errors:
                                raise cancellation_errors[0]
                        raise
                    request_check()
                    if cancellation_errors:
                        raise cancellation_errors[0]
                    if budget_expired:
                        raise self._budget_exhausted() from exc
                    if deadline_expired:
                        raise SourceError("SOURCE_TIME_LIMIT") from exc
                    self._log("SOURCE_NETWORK_ERROR", retry_seconds=120)
                    raise SourceError("SOURCE_NETWORK_ERROR", retry_seconds=120) from exc
            except BaseException:
                if cancellation_errors:
                    raise cancellation_errors[0]
                raise
            finally:
                with request_lock:
                    request_active[0] = False
                stop_watcher.set()
                if watcher.is_alive():
                    # Response/client cleanup may contend with an active body
                    # read. Never let it extend worker cancellation by a full second.
                    watcher.join(timeout=poll_interval)

            if cancellation_errors:
                raise cancellation_errors[0]
            request_check()
            self._log("ok", expected_status)
            return (payload, response_content_type) if include_content_type else payload
