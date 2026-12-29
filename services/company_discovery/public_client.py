"""Bounded HTTPS reads from public employer pages.

This client deliberately owns the socket and TLS setup so DNS resolution can be
validated once and the resulting numeric address can be used for the connection.
"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import math
import socket
import ssl
import threading
import time
import urllib.robotparser
from contextlib import suppress
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from services.company_discovery.dns_resolver import ResolverFailure, ResolverProcess
from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_client import RequestPolicy, SourceHttpClient


MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024
MAX_HEADER_COUNT = 200
MAX_REDIRECTS = 3
MAX_REQUESTS = 20
REQUEST_TIMEOUT = 10.0
DEADLINE = 30.0
DNS_POLL_INTERVAL = 0.05
MIN_REQUEST_INTERVAL = 1.0
USER_AGENT = "MJobs/1.0 (+public-company-discovery)"
ACCEPT = "text/html,application/xhtml+xml,*/*;q=0.1"
SOURCE_WATCHER_NAME = "mjobs-public-fetch-cancellation"
SOURCE_LOG_LABEL = "company-public-fetch"
_DNS_SLOTS = threading.BoundedSemaphore(4)


class PublicFetchError(RuntimeError):
    """Safe, stable public-fetch failure code without remote error text."""

    def __init__(self, code: str):
        if not isinstance(code, str) or not code.isidentifier():
            code = "PUBLIC_FETCH_FAILED"
        self.code = code
        super().__init__(code)


class HTTPStatusError(PublicFetchError):
    """A bounded remote HTTP status with no response-body disclosure."""

    def __init__(self, status_code: int, *, final_url=None, response_sha256=None, redirect_count=None):
        self.final_url = final_url
        self.response_sha256 = response_sha256
        self.status_code = int(status_code)
        self.redirect_count = (redirect_count if type(redirect_count) is int and redirect_count >= 0 else None)
        code = "HTTP_STATUS_BLOCKED" if self.status_code in {401, 403, 429} else "HTTP_STATUS_ERROR"
        super().__init__(code)


def _has_control(value: str) -> bool:
    return any(ord(character) < 32 or ord(character) == 127 for character in value)


def _parse_url(value: str):
    if (not isinstance(value, str) or not value or len(value) > 2000 or _has_control(value)
            or any(character.isspace() for character in value)):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme.casefold() != "https" or not parsed.hostname:
            return None
        if parsed.username is not None or parsed.password is not None or parsed.fragment:
            return None
        port = parsed.port
        if port is not None and port != 443:
            return None
        if "\\" in parsed.netloc:
            return None
        try:
            ipaddress.ip_address(parsed.hostname)
            host = parsed.hostname.casefold().rstrip(".")
        except ValueError:
            host = parsed.hostname.encode("idna").decode("ascii").casefold().rstrip(".")
    except (TypeError, ValueError):
        return None
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".localhost", ".internal")):
        return None
    return parsed, host, port or 443


def _origin(parsed, host: str, port: int):
    return (parsed.scheme.casefold(), host, port)


class _CapturedResponse(Exception):
    """Carry one bounded HTTP response through SourceHttpClient status policy."""

    def __init__(self, response):
        self.response = response
        super().__init__()


class _PinnedPublicTransport(httpx.BaseTransport):
    """One public request over a validated, numerically pinned TLS socket.

    SourceHttpClient owns the shared request contract (headers, identity-only
    encoding, bounded body, cancellation watcher, logging). This transport keeps
    PublicCompanyClient's SSRF boundary: DNS resolution stays inside the
    bounded resolver child, every answer is checked for global reachability, and
    the connection uses the first validated numeric address while TLS verifies
    the original hostname.
    """

    def __init__(self, client, url, host, port, deadline):
        self._client = client
        self._url = url
        self._host = host
        self._port = port
        self._deadline = deadline
        self._request_timeout = client._request_timeout
        self._policy = client._policy
        self._lock = threading.Lock()
        self._active = set()
        self._resolved = False
        self.last_response = None
        remaining_seconds = getattr(client.check, "remaining_seconds", None)
        if callable(remaining_seconds):
            # Preserve the bound transport check identity while exposing the
            # caller's worker-budget callback to SourceHttpClient.
            self.remaining_seconds = remaining_seconds

    def status_error(self, response):
        return _CapturedResponse(response)

    def check(self):
        """Preserve caller cancellation; arm the request deadline after DNS.

        The resolver owns its absolute DNS deadline and reports DNS_TIMEOUT.
        Keeping the shared watcher on cancellation only until resolution returns
        prevents a racing SOURCE_TIME_LIMIT from replacing that typed failure.
        """
        self._client._check()
        if self._resolved and time.monotonic() >= self._deadline:
            raise PublicFetchError("FETCH_DEADLINE")

    def _track(self, item):
        self._client._track(item)
        with self._lock:
            self._active.add(item)

    def close(self):
        with self._lock:
            active = tuple(self._active)
        for item in active:
            shutdown = getattr(item, "shutdown", None)
            if callable(shutdown):
                try:
                    shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            try:
                item.close()
            except OSError:
                pass

    def handle_request(self, request):
        client = self._client
        host, port = self._host, self._port
        deadline = self._deadline
        policy = self._policy
        request_timeout = self._request_timeout
        last_error = None
        client._check()
        if (getattr(self, "remaining_seconds", None) is not None
                and time.monotonic() >= deadline):
            raise PublicFetchError("FETCH_DEADLINE")
        addresses = client._resolve(
            host, port, timeout=max(0.01, deadline - time.monotonic()))[:1]
        self._resolved = True
        for family, sockaddr in addresses:
            client._check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PublicFetchError("FETCH_DEADLINE")
            sock = None
            tls = None
            response = None
            try:
                sock = socket.socket(family, socket.SOCK_STREAM)
                sock.settimeout(min(request_timeout, remaining))
                self._track(sock)
                sock.connect(sockaddr)
                context = ssl.create_default_context()
                context.minimum_version = ssl.TLSVersion.TLSv1_2
                if policy is None:
                    tls = context.wrap_socket(sock, server_hostname=host)
                else:
                    # Retain the SSLSocket before handshake detaches the raw FD.
                    # The cancellation watcher can then interrupt TLS too.
                    tls = context.wrap_socket(
                        sock, server_hostname=host, do_handshake_on_connect=False)
                self._track(tls)
                if policy is not None:
                    tls.do_handshake()
                tls_remaining = deadline - time.monotonic()
                if tls_remaining <= 0:
                    raise PublicFetchError("FETCH_DEADLINE")
                tls.settimeout(min(request_timeout, tls_remaining))
                host_header = f"[{host}]" if ":" in host else host
                target = request.url.raw_path
                wire = (b"GET " + target + b" HTTP/1.1\r\n"
                        + f"Host: {host_header}:{port}\r\n".encode("ascii")
                        + f"User-Agent: {USER_AGENT}\r\nAccept: {ACCEPT}\r\n".encode("ascii")
                        + b"Accept-Encoding: identity\r\nConnection: close\r\n\r\n")
                tls.sendall(wire)
                response = http.client.HTTPResponse(tls, method="GET", url=self._url)
                response.begin()
                raw_headers = response.getheaders()
                header_size = sum(len(str(key)) + len(str(value)) + 4 for key, value in raw_headers)
                if len(raw_headers) > MAX_HEADER_COUNT or header_size > MAX_HEADER_BYTES:
                    raise PublicFetchError("RESPONSE_HEADERS_TOO_LARGE")
                encodings = [str(value).strip().casefold() for key, value in raw_headers
                             if str(key).casefold() == "content-encoding"]
                if len(encodings) > 1 or (encodings and encodings[0] != "identity"):
                    raise PublicFetchError("CONTENT_ENCODING_UNSUPPORTED")
                lengths = [str(value).strip() for key, value in raw_headers
                           if str(key).casefold() == "content-length"]
                transfers = [str(value).strip().casefold() for key, value in raw_headers
                             if str(key).casefold() == "transfer-encoding"]
                if (len(lengths) > 1 or (lengths and (len(lengths[0]) > 10 or not lengths[0].isascii() or not lengths[0].isdigit()))
                        or (lengths and transfers) or len(transfers) > 1 or (transfers and transfers[0] != 'chunked')):
                    raise PublicFetchError('RESPONSE_LENGTH_INVALID')
                expected_length = int(lengths[0]) if lengths else None
                if expected_length is not None and expected_length > MAX_RESPONSE_BYTES:
                    raise PublicFetchError('RESPONSE_TOO_LARGE')
                body = bytearray()
                while True:
                    client._check()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise PublicFetchError("FETCH_DEADLINE")
                    tls.settimeout(min(request_timeout, remaining))
                    chunk = response.read(min(65536, MAX_RESPONSE_BYTES + 1 - len(body)))
                    if not chunk:
                        break
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise PublicFetchError("RESPONSE_TOO_LARGE")
                client._check()
                if expected_length is not None and len(body) != expected_length:
                    raise PublicFetchError('RESPONSE_LENGTH_INVALID')
                result = httpx.Response(response.status, headers=raw_headers,
                                        content=bytes(body), request=request)
                self.last_response = result
                return result
            except PublicFetchError:
                raise
            except (OSError, ssl.SSLError, http.client.HTTPException) as error:
                if time.monotonic() >= deadline:
                    raise PublicFetchError("FETCH_DEADLINE")
                # SSL errors (including certificate verification) inherit from
                # OSError. Never infer retryability from that broad base or
                # remote-controlled diagnostic text. Unknown/protocol failures
                # retain the conservative terminal classification.
                transient = not isinstance(error, (ssl.SSLError, http.client.HTTPException)) and isinstance(error, (
                    TimeoutError, ConnectionResetError, ConnectionRefusedError,
                    ConnectionAbortedError, BrokenPipeError,
                ))
                last_error = PublicFetchError("TRANSPORT_TRANSIENT" if transient else "NETWORK_FAILED")
            finally:
                try:
                    if policy is not None and response is not None:
                        # Preserve the request outcome if the response-file
                        # close fails; owned sockets are still closed below.
                        with suppress(OSError):
                            response.close()
                finally:
                    # Even an unexpected response cleanup error must reach every
                    # socket owned by this request.
                    for item in (tls, sock):
                        if item is not None:
                            with self._lock:
                                self._active.discard(item)
                            with client._resources_lock:
                                client._sockets.discard(item)
                            try:
                                item.close()
                            except OSError:
                                pass
        raise last_error or PublicFetchError("NETWORK_FAILED")


class PublicCompanyClient:
    """Fetch one exact public HTTPS origin with bounded, fail-closed policy."""

    fixture_only = False
    bounded_redirects = True

    def __init__(self, website, check=None, total_timeout=90, *, policy=None, reserve_rate=None):
        parsed = _parse_url(website)
        if parsed is None:
            raise PublicFetchError("URL_NOT_ALLOWED")
        if type(total_timeout) not in (int, float) or not 2 <= total_timeout <= 90:
            raise PublicFetchError("INVALID_CLIENT_TIMEOUT")
        self._deadline = time.monotonic() + total_timeout
        self.website = website
        self.check = check or (lambda: None)
        self._parsed, self._host, self._port = parsed
        self._origin = _origin(self._parsed, self._host, self._port)
        self._policy = policy
        self._request_timeout = policy.request_timeout if policy is not None else REQUEST_TIMEOUT
        if policy is None:
            self.concurrency = 1
        else:
            # Concurrency is a ceiling, not a target. Do not launch probe workers
            # that cannot overlap before the per-request timeout because they only
            # add cancellation/control polling while waiting for the rate gate.
            spacing = max(MIN_REQUEST_INTERVAL, 60.0 / policy.rate_limit)
            useful_concurrency = max(1, math.ceil(self._request_timeout / spacing))
            self.concurrency = min(policy.concurrency, useful_concurrency)
        self._reserve_rate = reserve_rate
        self._rate_lock = threading.Lock()
        self._robots_lock = threading.Lock()
        self._resources_lock = threading.RLock()
        self._capacity = threading.BoundedSemaphore(self.concurrency)
        self._requests = 0
        self._last_request = None
        self._robots_loaded = False
        self._robots_allowed = True
        self._robots_error = None
        self._robots = None
        self._robots_delay = 0.0
        self._closed = False
        self._sockets = set()
        self._blocked_redirect = None

    def _check(self):
        if self._closed:
            raise PublicFetchError("CLIENT_CLOSED")
        # Preserve the caller's cancellation exception and traceback.
        self.check()
        if time.monotonic() >= self._deadline:
            raise PublicFetchError("FETCH_DEADLINE")

    def _worker_remaining_seconds(self):
        remaining = getattr(self.check, "remaining_seconds", None)
        return remaining() if callable(remaining) else None

    def _bounded_deadline(self, deadline):
        remaining = self._worker_remaining_seconds()
        if remaining is None:
            return deadline
        if remaining <= 0:
            raise PublicFetchError("FETCH_DEADLINE")
        return min(deadline, time.monotonic() + remaining)

    def allowed(self, url):
        parsed = _parse_url(url)
        if parsed is None:
            return False
        value, host, port = parsed
        return _origin(value, host, port) == self._origin

    def _resolve(self, host, port, timeout=REQUEST_TIMEOUT):
        self._check()
        timeout = max(0.01, min(self._request_timeout, timeout))
        deadline = min(self._deadline, time.monotonic() + timeout)
        slots = _DNS_SLOTS
        self._acquire(slots, deadline, "DNS_BUSY")
        resolver = ResolverProcess()
        try:
            answers = resolver.resolve(host, port, self._check, deadline)
        except ResolverFailure as error:
            raise PublicFetchError(error.code) from error
        finally:
            if resolver.stopped:
                slots.release()
        addresses = []
        seen = set()
        for answer in answers:
            sockaddr = answer[4]
            address = sockaddr[0]
            try:
                ip = ipaddress.ip_address(address)
            except ValueError:
                raise PublicFetchError("DNS_INVALID")
            if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                    or ip.is_unspecified or ip.is_reserved):
                raise PublicFetchError("DNS_PRIVATE")
            if not ip.is_global:
                raise PublicFetchError("DNS_NOT_GLOBAL")
            key = (answer[0], address, sockaddr[1])
            if key not in seen:
                seen.add(key)
                addresses.append((answer[0], sockaddr))
        if not addresses:
            raise PublicFetchError("DNS_EMPTY")
        return addresses

    def _acquire(self, lock, deadline, code="FETCH_DEADLINE"):
        first = True
        while True:
            self._check()
            if first:
                deadline = self._bounded_deadline(deadline)
                if time.monotonic() >= deadline:
                    raise PublicFetchError(code)
                first = False
            remaining = min(deadline, self._deadline) - time.monotonic()
            if remaining <= 0:
                raise PublicFetchError(code)
            if lock.acquire(timeout=min(DNS_POLL_INTERVAL, remaining)):
                try:
                    self._check()
                except BaseException:
                    lock.release()
                    raise
                return

    def _wait(self, deadline):
        self._acquire(self._rate_lock, deadline)
        try:
            delay = max(self._robots_delay, MIN_REQUEST_INTERVAL,
                        60. / self._policy.rate_limit if self._policy else 0.)
            local_wait = max(0., delay - (time.monotonic() - self._last_request)) if self._last_request else 0.
            if self._reserve_rate:
                remaining = self._reserve_rate(delay, deadline, local_wait)
            else:
                remaining = local_wait
            end = time.monotonic() + remaining
            if end >= deadline:
                raise PublicFetchError("FETCH_DEADLINE")
            while True:
                self._check()
                left = end - time.monotonic()
                if left <= 0:
                    break
                time.sleep(min(left, DNS_POLL_INTERVAL))
            self._last_request = time.monotonic()
        finally:
            self._rate_lock.release()

    def _budget(self):
        with self._resources_lock:
            if self._requests >= MAX_REQUESTS:
                raise PublicFetchError("REQUEST_BUDGET")
            self._requests += 1

    def _track(self, sock):
        with self._resources_lock:
            if self._closed:
                sock.close()
                raise PublicFetchError("CLIENT_CLOSED")
            self._sockets.add(sock)

    def _request_once(self, url, deadline):
        parsed = _parse_url(url)
        if parsed is None:
            raise PublicFetchError("URL_NOT_ALLOWED")
        value, host, port = parsed
        self._check()
        deadline = self._bounded_deadline(deadline)
        self._wait(deadline)
        self._budget()
        deadline = min(deadline, time.monotonic() + self._request_timeout)
        transport = _PinnedPublicTransport(self, value, host, port, deadline)
        source_client = SourceHttpClient(
            check=transport.check,
            transport=transport,
            request_timeout=self._source_request_timeout(),
            rate_limit=self._source_rate_limit(),
            user_agent=USER_AGENT,
            accept=ACCEPT,
            identity_encoding_only=True,
            max_body_bytes=MAX_RESPONSE_BYTES,
            watcher_name=SOURCE_WATCHER_NAME,
            log_label=SOURCE_LOG_LABEL,
            # Public admission stays in _wait below: it includes robots crawl
            # delay, the one-second floor and any durable worker rate reservation.
            admit_rate_limit=False,
            policy=RequestPolicy(status_error=transport.status_error),
        )
        try:
            with source_client:
                source_client.get_bytes(
                    url,
                    poll_interval=DNS_POLL_INTERVAL,
                    redirect_error_code="SOURCE_REDIRECT_BLOCKED",
                )
        except _CapturedResponse as captured:
            return captured.response
        except SourceError as error:
            if error.code == "SOURCE_REDIRECT_BLOCKED" and transport.last_response is not None:
                return transport.last_response
            mapped = {
                "SOURCE_TIME_LIMIT": "FETCH_DEADLINE",
                "SOURCE_PAYLOAD_LIMIT": "RESPONSE_TOO_LARGE",
                "SOURCE_PAYLOAD_INVALID": "RESPONSE_LENGTH_INVALID",
                "SOURCE_HTTP_CLIENT_CLOSED": "CLIENT_CLOSED",
            }.get(error.code)
            if mapped is not None:
                raise PublicFetchError(mapped) from None
            raise PublicFetchError("NETWORK_FAILED") from None
        response = transport.last_response
        if response is None:
            raise PublicFetchError("NETWORK_FAILED")
        return response

    def _source_request_timeout(self):
        timeout = self._request_timeout
        if type(timeout) is not int:
            timeout = int(math.ceil(float(timeout)))
        return max(2, min(60, timeout))

    def _source_rate_limit(self):
        limit = self._policy.rate_limit if self._policy is not None else 60
        if type(limit) is not int:
            limit = int(math.ceil(float(limit)))
        return max(1, min(600, limit))

    def _load_robots(self, deadline):
        self._acquire(self._robots_lock, deadline)
        try:
            return self._load_robots_locked(deadline)
        finally:
            self._robots_lock.release()

    def _load_robots_locked(self, deadline):
        if self._robots_loaded:
            if not self._robots_allowed:
                raise PublicFetchError(self._robots_error or "ROBOTS_UNAVAILABLE")
            return
        self._robots_loaded = True
        robots_host = f"[{self._host}]" if ":" in self._host else self._host
        robots_url = urlunsplit(("https", robots_host if self._port == 443 else f"{robots_host}:{self._port}", "/robots.txt", "", ""))
        try:
            response = self._request_once(robots_url, deadline)
        except PublicFetchError as error:
            if error.code in {"MONITOR_RATE_DEFERRED", "TRANSPORT_TRANSIENT"}:
                # Keep page reads blocked for this client. A bounded durable retry
                # creates a new client and must obtain robots rules again.
                self._robots_allowed = False
                self._robots_error = error.code
                raise
            self._robots_allowed = False
            self._robots_error = "ROBOTS_UNAVAILABLE"
            raise PublicFetchError("ROBOTS_UNAVAILABLE")
        if response.status_code == 404:
            return
        if response.status_code in {401, 403, 429} or not 200 <= response.status_code < 300:
            self._robots_allowed = False
            self._robots_error = "ROBOTS_DENIED"
            raise PublicFetchError("ROBOTS_DENIED")
        parser = urllib.robotparser.RobotFileParser()
        parser.set_url(robots_url)
        parser.parse(response.content.decode("utf-8", errors="replace").splitlines())
        self._robots = parser
        self._robots_delay = max(0.0, float(parser.crawl_delay(USER_AGENT) or parser.crawl_delay("*") or 0.0))
        rate = parser.request_rate(USER_AGENT) or parser.request_rate("*")
        if rate and rate.requests:
            self._robots_delay = max(self._robots_delay, float(rate.seconds) / max(1, rate.requests))

    def _robots_for(self, url, deadline):
        """Return robots rules for an allowed URL origin (the base client is same-origin)."""
        if not self.allowed(url):
            raise PublicFetchError("URL_NOT_ALLOWED")
        self._load_robots(deadline)
        return self._robots

    def get(self, url):
        self._acquire(self._capacity, self._deadline)
        try:
            return self._get(url)
        finally:
            self._capacity.release()

    def _record_blocked_redirect(self, current, location, *, target=None, duplicate_location=False):
        """Retain only local denied-redirect details for caller-side review.

        Callers must validate any Location/target through the canonical blocked
        hint helpers before persisting anything; nothing is fetched from here.
        """
        self._blocked_redirect = {
            "location": location,
            "target": target,
            "duplicate_location": bool(duplicate_location),
        }

    def blocked_redirect(self):
        """Return a shallow copy of the last denied redirect details, if any."""
        return dict(self._blocked_redirect) if self._blocked_redirect is not None else None

    def _get(self, url):
        self._check()
        if not self.allowed(url):
            raise PublicFetchError("URL_NOT_ALLOWED")
        deadline = self._bounded_deadline(
            min(self._deadline, time.monotonic() + DEADLINE))
        current = url
        # URL fragments are not sent to the server, so they cannot distinguish
        # redirect destinations for loop detection.
        seen = {str(httpx.URL(current).copy_with(fragment=None))}
        history = []
        for redirects in range(MAX_REDIRECTS + 1):
            self._check()
            robots = self._robots_for(current, deadline)
            if robots and not robots.can_fetch(USER_AGENT, current):
                raise PublicFetchError("ROBOTS_DENIED")
            response = self._request_once(current, deadline)
            if 300 <= response.status_code < 400 and response.status_code not in {301, 302, 303, 307, 308}:
                raise HTTPStatusError(response.status_code, final_url=str(response.url),
                                      response_sha256=hashlib.sha256(response.content).hexdigest(),
                                      redirect_count=len(history))
            if response.status_code not in {301, 302, 303, 307, 308}:
                response.history = history
                if response.status_code >= 400:
                    raise HTTPStatusError(response.status_code, final_url=str(response.url),
                                      response_sha256=hashlib.sha256(response.content).hexdigest(),
                                      redirect_count=len(history))
                return response
            locations = (
                response.headers.get_list("location", split_commas=False)
                if hasattr(response.headers, "get_list")
                else ([response.headers["location"]] if "location" in response.headers else [])
            )
            if not locations or not any(locations):
                raise PublicFetchError("REDIRECT_LOCATION_MISSING")
            if redirects >= MAX_REDIRECTS:
                raise PublicFetchError("REDIRECT_LIMIT")
            if len(locations) > 1:
                self._record_blocked_redirect(current, None, duplicate_location=True)
                raise PublicFetchError("REDIRECT_BLOCKED")
            location = locations[0]
            if not isinstance(location, str) or not location:
                raise PublicFetchError("REDIRECT_LOCATION_MISSING")
            target = urljoin(current, location)
            if not self.allowed(target):
                self._record_blocked_redirect(current, location, target=target)
                raise PublicFetchError("REDIRECT_BLOCKED")
            target_identity = str(httpx.URL(target).copy_with(fragment=None))
            if target_identity in seen:
                raise PublicFetchError("REDIRECT_LOOP")
            seen.add(target_identity)
            history.append(response)
            # Preserve the supplied target for request and policy diagnostics;
            # use the normalized identity only for loop detection.
            current = target
        raise PublicFetchError("REDIRECT_LIMIT")

    def close(self):
        with self._resources_lock:
            self._closed = True
            sockets = list(self._sockets)
            self._sockets.clear()
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
