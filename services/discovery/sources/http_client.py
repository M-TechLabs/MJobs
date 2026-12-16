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


def _trusted_header(value, code):
    if (not isinstance(value, str) or not value or len(value) > _MAX_HEADER_VALUE_CHARS
            or any(ord(character) < 32 or ord(character) == 127 for character in value)):
        raise ValueError(code)
    return value


class SourceHttpClient:
    """Bounded, cancellable JSON request client with no source-input logging."""

    def __init__(self, *, check=None, transport=None, request_timeout=10, rate_limit=60,
                 user_agent=DEFAULT_USER_AGENT, accept=DEFAULT_ACCEPT,
                 identity_encoding_only=False,
                 max_body_bytes=MAX_BODY_BYTES,
                 watcher_name="mjobs-source-http-cancellation", log_label="source", pool=False,
                 admit_rate_limit=True):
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
        self._last_request = None
        self._rate_lock = threading.Lock()
        self._pool_check_context = _RequestCheckContext(self.check)
        # Keep this client's active requests bounded while SourceTransport
        # owns its separately bounded HTTPX connection pool.
        self._pool_slots = threading.BoundedSemaphore(_POOL_MAX_ACTIVE_REQUESTS)
        self._pool_lock = threading.Lock()
        self._pool_close_lock = threading.Lock()
        self._pool_client = None
        self._pool_closed = False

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
                transport = SourceTransport(self._pool_check_context)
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

    @contextmanager
    def _request_client(self, transport, request_timeout, check):
        if self.pool and transport is None:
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

    def _wait_for_rate_limit(self, poll_interval=CANCELLATION_POLL_INTERVAL):
        interval = 60.0 / self.rate_limit
        with self._rate_lock:
            now_mono = time.monotonic()
            # Recheck actual admission time after every wake so overdue callers
            # cannot consume expired reservations together and create a burst.
            scheduled = (now_mono if self._last_request is None
                         else max(now_mono, self._last_request + interval))
            self._last_request = scheduled
        wait = scheduled - time.monotonic()
        while wait > 0:
            self.check()
            time.sleep(min(wait, poll_interval))
            wait = scheduled - time.monotonic()
        self.check()

    def get_json(self, url, *, params=None, poll_interval=CANCELLATION_POLL_INTERVAL,
                 content_type=None, parse_constant=None, parse_float=None,
                 absolute_deadline=None):
        """Return one parsed JSON payload or a stable SourceError."""
        return self._request("GET", url, params=params, poll_interval=poll_interval,
                             content_type=content_type, decode_json=True,
                             parse_constant=parse_constant, parse_float=parse_float,
                             absolute_deadline=absolute_deadline)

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

    def _request(self, method, url, *, params, poll_interval, content_type=None,
                 decode_json, parse_constant=None, parse_float=None,
                 absolute_deadline=None, redirect_error_code="SOURCE_REDIRECT_BLOCKED",
                 response_chunk_size=None):
        if self.is_closed:
            raise SourceError("SOURCE_HTTP_CLIENT_CLOSED")
        self.check()
        if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
            raise SourceError("SOURCE_TIME_LIMIT")
        transport = self.transport
        if transport is None and self.admit_rate_limit:
            self._wait_for_rate_limit(poll_interval)

        def request_check():
            self.check()
            if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
                raise SourceError("SOURCE_TIME_LIMIT")

        request_check()

        remaining_budget = getattr(self.check, "remaining_seconds", None)
        request_timeout = float(self.request_timeout)
        if callable(remaining_budget):
            request_timeout = min(request_timeout, remaining_budget())
        if absolute_deadline is not None:
            request_timeout = min(request_timeout, max(0.001, absolute_deadline - time.monotonic()))

        pooled = self.pool and transport is None
        with self._request_client(transport, request_timeout, request_check) as client:
            stop_watcher = threading.Event()
            cancellation_errors = []
            active_response = []

            def interrupt_request():
                # Close a per-request transport before response cleanup: a blocked
                # body read can hold the response's cleanup, so the transport must
                # be torn down first (restores the ordering from d52630068, #770).
                if not pooled:
                    try:
                        client.close()
                    except Exception:
                        pass
                if active_response:
                    try:
                        active_response[0].close()
                    except Exception:
                        pass

            def watch_cancellation():
                while not stop_watcher.wait(poll_interval):
                    try:
                        request_check()
                    except BaseException as error:
                        cancellation_errors.append(error)
                        interrupt_request()
                        return

            watcher = threading.Thread(target=watch_cancellation,
                                       name=self.watcher_name, daemon=True)
            watcher.start()
            try:
                try:
                    request_check()
                    if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
                        raise SourceError("SOURCE_TIME_LIMIT")
                    with client.stream(method, url, params=params,
                                       timeout=request_timeout) as response:
                        active_response.append(response)
                        if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
                            raise SourceError("SOURCE_TIME_LIMIT")
                        if response.is_redirect:
                            self._log(redirect_error_code, response.status_code)
                            raise SourceError(redirect_error_code,
                                              retry_seconds=300 if redirect_error_code == "SOURCE_UNAVAILABLE" else 60)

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

                        if response.status_code != 200:
                            self._log("SOURCE_UNAVAILABLE", response.status_code, 300)
                            raise SourceError("SOURCE_UNAVAILABLE", retry_seconds=300)

                        if (self.identity_encoding_only
                                and response.headers.get("content-encoding", "").strip().casefold()
                                not in {"", "identity"}):
                            self._log("SOURCE_PAYLOAD_INVALID", response.status_code)
                            raise SourceError("SOURCE_PAYLOAD_INVALID")

                        if content_type is not None:
                            media_type = response.headers.get("content-type", "").partition(";")[0].strip().casefold()
                            if media_type != content_type:
                                self._log("SOURCE_PAYLOAD_INVALID", response.status_code)
                                raise SourceError("SOURCE_PAYLOAD_INVALID")

                        content = bytearray()
                        body_budget = max(5, min(120, self.request_timeout * 2))
                        if callable(remaining_budget):
                            body_budget = min(body_budget, remaining_budget())
                        deadline = time.monotonic() + body_budget
                        if absolute_deadline is not None:
                            deadline = min(deadline, absolute_deadline)

                        def enforce_body_deadline():
                            if time.monotonic() >= deadline:
                                self._log("SOURCE_TIME_LIMIT", response.status_code)
                                try:
                                    response.close()
                                except Exception:
                                    pass
                                raise SourceError("SOURCE_TIME_LIMIT")

                        # Check between every fragment: a slow-drip body must not
                        # postpone cancellation or the absolute body deadline.
                        for chunk in response.iter_bytes(chunk_size=response_chunk_size):
                            enforce_body_deadline()
                            request_check()
                            enforce_body_deadline()
                            if len(content) + len(chunk) > self.max_body_bytes:
                                self._log("SOURCE_PAYLOAD_LIMIT", response.status_code)
                                raise SourceError("SOURCE_PAYLOAD_LIMIT")
                            content.extend(chunk)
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
                                raise SourceError("SOURCE_PAYLOAD_INVALID") from exc
                        else:
                            payload = bytes(content)
                        enforce_body_deadline()
                except httpx.TimeoutException as exc:
                    if cancellation_errors:
                        raise cancellation_errors[0]
                    request_check()
                    self._log("SOURCE_TIMEOUT", retry_seconds=120)
                    raise SourceError("SOURCE_TIMEOUT", retry_seconds=120) from exc
                except httpx.HTTPError as exc:
                    if cancellation_errors:
                        raise cancellation_errors[0]
                    request_check()
                    self._log("SOURCE_NETWORK_ERROR", retry_seconds=120)
                    raise SourceError("SOURCE_NETWORK_ERROR", retry_seconds=120) from exc
            except BaseException:
                if cancellation_errors:
                    raise cancellation_errors[0]
                raise
            finally:
                stop_watcher.set()
                if watcher.is_alive():
                    # Response/client cleanup may contend with an active body
                    # read. Never let it extend worker cancellation by a full second.
                    watcher.join(timeout=poll_interval)

            if cancellation_errors:
                raise cancellation_errors[0]
            request_check()
            self._log("ok", 200)
            return payload
