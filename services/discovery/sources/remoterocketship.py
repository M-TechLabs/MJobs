"""Remote Rocketship's documented fictional sandbox preview only.

Live searches require a paid subscription and bearer key. This adapter deliberately
supports only the provider's no-key sandbox, which returns fictional data and is
not a production discovery source.
"""
import json

import httpx

from services.discovery.sources.contract import (
    CollectionStrategy, SearchBatch, SourceCapabilities, SourceCapability,
    SourceCompany, SourceItem,
)
from services.discovery.sources.errors import SourceError

SANDBOX_URL = "https://www.remoterocketship.com/api/openclaw/sandbox/"
MAX_RESPONSE_BYTES = 256_000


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
        with httpx.Client(transport=self.transport, timeout=self.request_timeout,
                          follow_redirects=False, trust_env=False,
                          headers={"Accept": "application/json",
                                   "Content-Type": "application/json"}) as client:
            try:
                with client.stream("POST", SANDBOX_URL, json={"filters": {}}) as response:
                    if response.is_redirect or response.status_code != 200:
                        self.status = "SOURCE_UNAVAILABLE"
                        raise SourceError("SOURCE_UNAVAILABLE")
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        self.check()
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE_BYTES:
                            self.status = "SOURCE_RESPONSE_TOO_LARGE"
                            raise SourceError("SOURCE_RESPONSE_TOO_LARGE")
                payload = json.loads(body)
            except SourceError:
                raise
            except (httpx.HTTPError, ValueError, UnicodeError):
                self.status = "SOURCE_UNAVAILABLE"
                raise SourceError("SOURCE_UNAVAILABLE") from None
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
