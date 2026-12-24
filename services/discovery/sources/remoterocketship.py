"""Remote Rocketship's documented fictional sandbox preview only.

Live searches require an active paid subscription and a personal bearer key.
The provider's terms also prohibit scraping, automated browser sessions and
request bursts that mimic scraping. This adapter deliberately supports only the
provider's documented no-key sandbox, which returns fictional data and is not a
production discovery source; no live, paid or scraping path is implemented.
"""
import json
import math
import time

import httpx

from services.discovery.sources.contract import (
    CollectionStrategy, SearchBatch, SourceCapabilities, SourceCapability,
    SourceCompany, SourceItem,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_client import SourceHttpClient
from services.discovery.sources.http_transport import SourceTransport

SANDBOX_URL = "https://www.remoterocketship.com/api/openclaw/sandbox/"
MAX_RESPONSE_BYTES = 256_000
_SANDBOX_REQUEST_BODY = b'{"filters":{}}'
# The shared client classifies transport outcomes more finely than this adapter's
# original public contract. Translate them back to the unchanged adapter codes.
_SHARED_HTTP_CODES = {
    "SOURCE_REDIRECT_BLOCKED": "SOURCE_REDIRECT_BLOCKED",
    "SOURCE_RATE_LIMITED": "SOURCE_UNAVAILABLE",
    "SOURCE_SERVER_ERROR": "SOURCE_UNAVAILABLE",
    "SOURCE_UNAVAILABLE": "SOURCE_UNAVAILABLE",
    "SOURCE_TIMEOUT": "SOURCE_NETWORK_ERROR",
    "SOURCE_NETWORK_ERROR": "SOURCE_NETWORK_ERROR",
    "SOURCE_PAYLOAD_LIMIT": "SOURCE_RESPONSE_TOO_LARGE",
    "SOURCE_PAYLOAD_INVALID": "SOURCE_PAYLOAD_INVALID",
}


def _invalid_json_constant(_value):
    raise ValueError()


def _finite_json_float(value):
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError()
    return parsed


class _SandboxPostTransport(httpx.BaseTransport):
    """Issue only the fixed sandbox POST over the shared bounded transport.

    The shared SourceHttpClient owns timeouts, redirect refusal, response
    byte admission, request identity headers, cancellation and logging, but its
    request surface is bounded GET reads. The provider requires one explicit POST
    route with a fixed JSON body, so this transport retains that provider shape,
    the original identity request encoding header and refuses any other method
    or route before it reaches the network.
    """

    def __init__(self, inner):
        self._inner = inner

    def handle_request(self, request):
        if request.method != "GET" or str(request.url) != SANDBOX_URL:
            raise SourceError("SOURCE_UNSUPPORTED")
        headers = dict(request.headers)
        headers["content-type"] = "application/json"
        headers["accept-encoding"] = "identity"
        return self._inner.handle_request(httpx.Request(
            "POST", SANDBOX_URL, headers=headers, content=_SANDBOX_REQUEST_BODY,
        ))

    def close(self):
        self._inner.close()


class RemoteRocketshipSandbox:
    def __init__(self, tenant="default", *, transport=None, check=None,
                 request_timeout=10, rate_limit=60, concurrency=1,
                 sandbox_preview=False, api_key=None):
        if sandbox_preview is not True:
            raise SourceError("SOURCE_PREVIEW_NOT_ENABLED")
        if api_key not in (None, ""):
            raise SourceError("SOURCE_CREDENTIALS_UNSUPPORTED")
        if type(request_timeout) is not int or not 2 <= request_timeout <= 60:
            raise ValueError("SOURCE_INVALID_REQUEST_TIMEOUT")
        if type(rate_limit) is not int or not 1 <= rate_limit <= 600:
            raise ValueError("SOURCE_INVALID_RATE_LIMIT")
        if type(concurrency) is not int or not 1 <= concurrency <= 8:
            raise ValueError("SOURCE_INVALID_CONCURRENCY")
        self.tenant = str(tenant or "default").strip().casefold()
        self.transport = transport
        self.check = check or (lambda: None)
        self.request_timeout = request_timeout
        self.rate_limit = rate_limit
        self.concurrency = concurrency
        self.status = "NOT_CHECKED"

    def capabilities(self):
        # A sandbox preview is not eligible for scheduled collection or persistence.
        return SourceCapabilities(CollectionStrategy.MANUAL, frozenset({
            SourceCapability.DISCOVERY,
        }))

    def health(self):
        return self.status

    def search(self):
        self.check()
        deadline = time.monotonic() + self.request_timeout
        remaining_seconds = getattr(self.check, "remaining_seconds", None)

        def bounded_check():
            self.check()
            if time.monotonic() >= deadline:
                raise SourceError("SOURCE_TIME_LIMIT")

        if callable(remaining_seconds):
            bounded_check.remaining_seconds = remaining_seconds

        bounded_check()
        transport = (self.transport if self.transport is not None
                     else SourceTransport(bounded_check))
        client = SourceHttpClient(
            transport=_SandboxPostTransport(transport),
            check=bounded_check,
            request_timeout=self.request_timeout,
            rate_limit=self.rate_limit,
            user_agent="MJobs-Discovery/1.0",
            accept="application/json",
            # The old direct client requested identity encoding yet accepted
            # decodable compressed responses. The shared client's opt-in
            # identity-only rejection is not part of this adapter's contract;
            # its transport wrapper keeps the same request header while the
            # shared decoded-byte and per-fragment deadline bounds still apply.
            identity_encoding_only=False,
            max_body_bytes=MAX_RESPONSE_BYTES,
            watcher_name="mjobs-remoterocketship-cancellation",
            log_label="remoterocketship",
            # Preserve the adapter's existing request pacing contract.
            admit_rate_limit=False,
        )
        try:
            with client:
                bounded_check()
                content = client.get_bytes(
                    SANDBOX_URL, content_type="application/json",
                    absolute_deadline=deadline)
            bounded_check()
            try:
                payload = json.loads(content, parse_constant=_invalid_json_constant,
                                     parse_float=_finite_json_float)
            except (ValueError, UnicodeError, RecursionError):
                self.status = "SOURCE_NETWORK_ERROR"
                raise SourceError("SOURCE_NETWORK_ERROR") from None
            bounded_check()
        except SourceError as failure:
            mapped = _SHARED_HTTP_CODES.get(failure.code)
            if mapped is None:
                self.status = failure.code
                raise
            self.status = mapped
            raise SourceError(mapped) from None
        if not isinstance(payload, dict) or not isinstance(payload.get("jobOpenings"), list):
            self.status = "SOURCE_INVALID_RESPONSE"
            raise SourceError("SOURCE_INVALID_RESPONSE")
        items = []
        for raw in payload["jobOpenings"][:50]:
            if not isinstance(raw, dict):
                self.status = "SOURCE_INVALID_RESPONSE"
                raise SourceError("SOURCE_INVALID_RESPONSE")
            company = raw.get("company")
            title, company_name = raw.get("roleTitle"), company.get("name") if isinstance(company, dict) else None
            job_id = raw.get("id")
            if (isinstance(job_id, bool) or not isinstance(job_id, (int, str))
                    or not str(job_id).strip() or not isinstance(title, str) or not title.strip()
                    or not isinstance(company_name, str) or not company_name.strip()):
                self.status = "SOURCE_INVALID_RESPONSE"
                raise SourceError("SOURCE_INVALID_RESPONSE")
            source_company = SourceCompany(
                identity_parts=("remote_rocketship_sandbox", str(company.get("id", company_name))),
                name=company_name[:200], domain="https://www.remoterocketship.com",
            )
            items.append(SourceItem(raw=raw, company=source_company))
        self.status = "SANDBOX_PREVIEW_ONLY"
        return SearchBatch(endpoint=SANDBOX_URL, items=tuple(items), complete_inventory=False)

    def fetch(self, job_id):
        raise SourceError("SOURCE_UNSUPPORTED")

    def normalize(self, raw):
        raise SourceError("SOURCE_UNSUPPORTED")
