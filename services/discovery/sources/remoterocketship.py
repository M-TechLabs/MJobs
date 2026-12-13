"""Remote Rocketship's documented fictional sandbox preview only.

Live searches require a paid subscription and bearer key. This adapter deliberately
supports only the provider's no-key sandbox, which returns fictional data and is
not a production discovery source.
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
from services.discovery.sources.http_transport import SourceTransport

SANDBOX_URL = "https://www.remoterocketship.com/api/openclaw/sandbox/"
MAX_RESPONSE_BYTES = 256_000


def _invalid_json_constant(_value):
    raise ValueError()


def _finite_json_float(value):
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError()
    return parsed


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
        self.tenant = str(tenant or "default").strip().casefold()
        self.transport = transport
        self.check = check or (lambda: None)
        self.request_timeout = request_timeout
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

        def bounded_check():
            self.check()
            if time.monotonic() >= deadline:
                raise SourceError("SOURCE_TIME_LIMIT")

        bounded_check()
        transport = self.transport if self.transport is not None else SourceTransport(bounded_check)
        try:
            with httpx.Client(transport=transport, timeout=self.request_timeout,
                              follow_redirects=False, trust_env=False,
                              headers={"Accept": "application/json",
                                       "Content-Type": "application/json",
                                       "Accept-Encoding": "identity"}) as client:
                bounded_check()
                with client.stream("POST", SANDBOX_URL, json={"filters": {}}) as response:
                    bounded_check()
                    if response.is_redirect:
                        raise SourceError("SOURCE_REDIRECT_BLOCKED")
                    if response.status_code != 200:
                        raise SourceError("SOURCE_UNAVAILABLE")
                    media_type = response.headers.get("content-type", "").partition(";")[0].strip().casefold()
                    if media_type != "application/json":
                        raise SourceError("SOURCE_PAYLOAD_INVALID")
                    content = bytearray()
                    for chunk in response.iter_bytes(chunk_size=None):
                        bounded_check()
                        if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                            raise SourceError("SOURCE_RESPONSE_TOO_LARGE")
                        content.extend(chunk)
                    bounded_check()
                    payload = json.loads(content, parse_constant=_invalid_json_constant,
                                         parse_float=_finite_json_float)
                    bounded_check()
        except SourceError as failure:
            self.status = failure.code
            raise
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError):
            self.status = "SOURCE_NETWORK_ERROR"
            raise SourceError("SOURCE_NETWORK_ERROR") from None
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
