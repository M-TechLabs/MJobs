"""Bounded local mock discovery flywheel and strong route deduplication."""
from urllib.parse import urljoin, urlsplit
import os
import threading
import time
from math import isfinite

from bs4 import BeautifulSoup
import httpx
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.discovery.sources.collect import persist_posting
from services.discovery.sources.http_transport import SourceTransport
from services.discovery.search_semantics import (
    classify_location, normalize_employment_type, normalize_experience_level, normalize_title,
    parse_education_requirement,
    normalize_reported_timestamp,
)
from services.discovery.skill_taxonomy import canonical_skill_id, extract_skills, skill_label
from services.discovery.requirement_parsers import parse_job_requirements
from services.discovery.negative_filters import parse_negative_conditions
from services.company_discovery.sources import register_ats_tenant, upsert_company_job_source
from services.company_discovery.capabilities import fixture_source_capabilities
from services.company_discovery.search_intent import provider_for_profile
from services.company_discovery.flywheel import directly_monitored, discover_company_source
from services.company_discovery.resolution import resolve_company
from services.company_discovery.domains import record_company_domain
from services.discovery.lifecycle import capture_revision, observe_fixture_posting, resolve_lifecycle
from services.discovery.matching import score_ordinary_match
from services.discovery.pause import COMPANY_PAUSED_CODE, is_company_paused
from services.audit_history import record_job_discovered, record_match_scored

MAX_MOCK_RESPONSE_BYTES = 2_000_000
CANCELLATION_POLL_INTERVAL = 0.05
MOCK_REQUEST_TIMEOUT = 10.0


class MockClient:
    # Company discovery requires a transport that checks every redirect against
    # its allowlist. This implementation is restricted to one local fixture origin.
    bounded_redirects = True
    fixture_only = True

    def __init__(self, origin, check=None, *, allow_redirects=True):
        parsed = urlsplit(origin)
        allowed_hosts = ("127.0.0.1", "localhost") + (("mock",) if os.environ.get("MJOBS_COMPOSE_MOCK") == "1" else ())
        if (parsed.scheme != "http" or parsed.hostname not in allowed_hosts
                or parsed.username or parsed.password or parsed.path not in ("", "/")):
            raise ValueError("Mock origin must be an explicit local fixture server")
        self.origin = origin.rstrip("/")
        self.check = check or (lambda: None)
        self.allow_redirects = allow_redirects
        self._request_state = threading.local()
        self._client_lock = threading.Lock()
        # Own connect/read sockets before a response exists so the worker check
        # also bounds DNS, pending connects, and response headers.
        self.client = self._new_client()

    def _new_client(self):
        return httpx.Client(transport=SourceTransport(self._transport_check),
                            timeout=MOCK_REQUEST_TIMEOUT,
                            follow_redirects=False, trust_env=False)

    def _current_client(self):
        with self._client_lock:
            if self.client is None or self.client.is_closed:
                self.client = self._new_client()
            return self.client

    def allowed(self, url):
        parsed = urlsplit(url)
        return (parsed.scheme, parsed.netloc) == (urlsplit(self.origin).scheme, urlsplit(self.origin).netloc) and not parsed.username and not parsed.password

    def _transport_check(self):
        check = getattr(self._request_state, "check", self.check)
        check()

    def get(self, url):
        # One budget covers DNS, headers, slow bodies and the whole redirect
        # chain, including callers without a durable worker budget.
        deadline = time.monotonic() + MOCK_REQUEST_TIMEOUT

        def check():
            self.check()  # Preserve an authoritative worker stop first.
            if time.monotonic() >= deadline:
                raise httpx.ReadTimeout("Fixture request deadline expired")

        previous = getattr(self._request_state, "check", None)
        self._request_state.check = check
        try:
            return self._get(url, check)
        finally:
            if previous is None:
                del self._request_state.check
            else:
                self._request_state.check = previous

    def _get(self, url, check):
        for _ in range(4):
            check()
            if not self.allowed(url):
                raise ValueError("Untrusted external redirect blocked")
            stop_watcher = threading.Event()
            cancellation_errors = []
            active_response = []
            request_lock = threading.Lock()
            request_active = [True]

            def interrupt_request(error=None):
                # Wake owned sockets before response cleanup, which may be
                # waiting for a read to finish.
                with request_lock:
                    if not request_active[0]:
                        return
                    if error is not None:
                        cancellation_errors.append(error)
                    current_client = self.client
                    response = active_response[0] if active_response else None
                try:
                    current_client.close()
                except Exception:
                    pass
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass

            def watch_cancellation():
                while not stop_watcher.wait(CANCELLATION_POLL_INTERVAL):
                    try:
                        check()
                    except BaseException as error:
                        interrupt_request(error)
                        return

            watcher = threading.Thread(target=watch_cancellation,
                                       name="mjobs-fixture-discovery-cancellation", daemon=True)
            watcher.start()
            redirect = None
            try:
                with self._current_client().stream("GET", url) as response:
                    active_response.append(response)
                    check()
                    if response.is_redirect:
                        if not self.allow_redirects:
                            raise ValueError("FIXTURE_DIRECT_ENDPOINT_REDIRECT_BLOCKED")
                        redirect = urljoin(url, response.headers["location"])
                    else:
                        response.raise_for_status()
                        content = bytearray()
                        for chunk in response.iter_bytes(chunk_size=65536):
                            check()
                            content.extend(chunk)
                            if len(content) > MAX_MOCK_RESPONSE_BYTES:
                                raise ValueError("Source response exceeds limit")
                        check()
                        if cancellation_errors:
                            raise cancellation_errors[0]
                        result = httpx.Response(response.status_code, headers=response.headers,
                                                content=bytes(content), request=response.request)
            except httpx.TransportError:
                if cancellation_errors:
                    raise cancellation_errors[0]
                check()
                raise
            except BaseException:
                if cancellation_errors:
                    raise cancellation_errors[0]
                raise
            finally:
                with request_lock:
                    request_active[0] = False
                stop_watcher.set()
                if watcher.is_alive():
                    watcher.join(timeout=CANCELLATION_POLL_INTERVAL * 2)
            if cancellation_errors:
                raise cancellation_errors[0]
            check()
            if redirect is not None:
                url = redirect
                continue
            return result
        raise ValueError("Too many source redirects")

    def close(self):
        with self._client_lock:
            if self.client is not None:
                self.client.close()


def mock_skill_evidence(row, title, description):
    """Separate explicit requirement fields from unclassified posting mentions."""
    mentions = extract_skills(title + " " + description + " " + " ".join(row.get("skills") or []))
    classified = {}
    for field in ("required_skills", "preferred_skills", "nice_to_have_skills"):
        values = row.get(field) or []
        if field == "required_skills":
            # In this controlled mock contract, `skills` is explicitly the
            # structured required-skills field, unlike real-source mentions.
            structured_skills = row.get("skills") or []
            structured_skills = (structured_skills if isinstance(structured_skills, (list, tuple, set))
                                 else [structured_skills])
            values = [*(values if isinstance(values, (list, tuple, set)) else [values]), *structured_skills]
        values = values if isinstance(values, (list, tuple, set)) else [values]
        labels = []
        for value in values:
            identifier = canonical_skill_id(value)
            found = [skill_label(identifier)] if identifier else extract_skills(str(value))["labels"]
            labels.extend(label for label in found if label not in labels)
        classified[field] = labels
    has_structured_requirements = any(classified.values())
    for field in ("required_skills", "preferred_skills", "nice_to_have_skills"):
        for label in classified[field]:
            identifier = canonical_skill_id(label)
            if label not in mentions["labels"]:
                mentions["labels"].append(label)
                mentions["ids"].append(identifier)
    return mentions, {
        "skill_evidence": "structured_requirements" if has_structured_requirements else "description_mentions",
        **classified,
    }


def discover(store, mock_origin, profile_id, check=None, profile_version=None, *, capture_only=False,
             company_source=None, import_guard=None, import_receipt=None):
    """Cooperatively stop work without committing an interrupted job batch.

    Job, posting, match, lifecycle and completion-audit writes share the final
    transaction. Earlier company/source enrollment remains a separate durable
    step, so a stopped batch can be retried against already discovered sources.
    """
    profile = store.profile(profile_id, profile_version)
    client_options = {"allow_redirects": False} if company_source is not None else {}
    client = MockClient(mock_origin, check=check, **client_options)
    try:
        if company_source is not None:
            # A reviewed direct refresh reads this employer endpoint only. It
            # neither visits the aggregator nor enrolls/replaces company sources.
            store.assert_workspace_mode("FIXTURE")
            source = company_source
            if (source.get("provider") != "mock-ats" or source.get("collection_strategy") != "FIXTURE"
                    or not source.get("enabled") or not client.allowed(source.get("endpoint", ""))
                    or not callable(import_guard) or not callable(import_receipt)):
                raise ValueError("FIXTURE_DIRECT_SOURCE_INVALID")
            with store.engine.begin() as connection:
                import_guard(connection)
            response = client.get(source["endpoint"])
            if str(response.url) != source["endpoint"]:
                raise ValueError("FIXTURE_DIRECT_ENDPOINT_CHANGED")
            payload = response.json()
            rows = payload.get("jobs") if isinstance(payload, dict) else None
            if not isinstance(rows, list) or len(rows) > 200:
                raise ValueError("FIXTURE_DIRECT_INVENTORY_INVALID")
            identities = set()
            for row in rows:
                if (not isinstance(row, dict) or row.get("tenant") != source["tenant"]
                        or not isinstance(row.get("company_website"), str)
                        or identity(row["company_website"]) != source["company_id"]
                        or not client.allowed(row.get("application_url", ""))
                        or not isinstance(row.get("source_job_id"), str) or not row["source_job_id"]
                        or not isinstance(row.get("requisition"), str) or not row["requisition"]
                        or row["source_job_id"] in identities):
                    raise ValueError("FIXTURE_DIRECT_JOB_IDENTITY_CHANGED")
                identities.add(row["source_job_id"])
            all_rows = [(source["endpoint"], row) for row in rows]
            sources = {}
        else:
            aggregator = client.get(mock_origin + "/board/jobs").json()["jobs"]
            sources = {}
            all_rows = [("mock-board", row) for row in aggregator]
            for row in aggregator:
                client.check()
                company_website = row.get("company_website") or ""
                company_name = row.get("company") or ""
                candidate = {
                    "company_name": company_name,
                    "company_website": company_website,
                    "application_url": row.get("application_url") or "",
                    "trigger_evidence": ["DISCOVERED_VIA_AGGREGATOR_BOARD"],
                }
                if row.get("company_domain"):
                    candidate["company_domain"] = row["company_domain"]
                resolved = resolve_company(store, candidate)
                company_id = resolved["company_id"]
                if not directly_monitored(store, company_id):
                    discovery_result = discover_company_source(
                        store,
                        candidate,
                        client,
                        check=check,
                        profile_id=profile_id,
                        search_provider=provider_for_profile(store, profile_id),
                        profile_version=profile["version"] if profile else None,
                    )
                    endpoint = discovery_result["endpoint"]
                    employer_jobs = discovery_result.get("jobs") or []
                    sources[company_id] = {
                        "company": company_name, "domain": company_website,
                        "tenant": discovery_result["tenant"], "endpoint": endpoint,
                        "career_url": discovery_result["careers_url"],
                    }
                else:
                    with store.engine.connect() as connection:
                        source_row = connection.execute(
                            select(m.company_sources).where(
                                m.company_sources.c.company_id == company_id,
                                m.company_sources.c.enabled.is_(True),
                            ).order_by(m.company_sources.c.id)
                        ).mappings().first()
                    if source_row:
                        endpoint = source_row["endpoint"]
                        payload = client.get(endpoint).json()
                        employer_jobs = payload.get("jobs", []) if isinstance(payload, dict) else []
                        sources[company_id] = {
                            "company": company_name, "domain": company_website,
                            "tenant": source_row["tenant"], "endpoint": endpoint,
                            "career_url": source_row["career_url"],
                        }
                    else:
                        endpoint = None
                        employer_jobs = []
                if row.get("company_domain"):
                    record_company_domain(
                        store, company_id, row["company_domain"],
                        "FIRST_PARTY_JOB_LINK", ["fixture company domain"],
                    )
                if endpoint and not any(source == endpoint for source, _ in all_rows):
                    all_rows.extend((endpoint, employer) for employer in employer_jobs)
        captured_job_ids = set()
        with store.engine.begin() as connection:
            if import_guard is not None:
                import_guard(connection)
            client.check()
            from services.matching.user_match_feedback import (
                list_feedback_preferences_on,
            )
            feedback_preferences = (
                list_feedback_preferences_on(connection, profile_id)["items"]
                if profile is not None else []
            )
            for company_id, source in sources.items():
                client.check()
                upsert(connection, m.companies, {"id": company_id, "name": source["company"], "domain": source["domain"]})
            for source, row in all_rows:
                client.check()
                company_id = identity(row["company_website"])
                if not client.allowed(row["application_url"]):
                    raise ValueError("External mock application URL blocked")
                job_id = identity(company_id, "mock-ats", row["tenant"], row["requisition"])
                captured_job_ids.add(job_id)
                description = BeautifulSoup(row["description"], "html.parser").get_text(" ", strip=True)
                location_facts = classify_location(row["location"], description)
                if str(row.get("remote_type") or "").upper() == "REMOTE" and not location_facts["remote_indicated"]:
                    location_facts["remote_indicated"] = True
                    location_facts["remote_type"] = "REMOTE_US" if location_facts["country"] == "US" else "UNKNOWN"
                    if location_facts["country"]:
                        location_facts["remote_regions"] = [location_facts["country"]]
                existing_attributes = connection.execute(select(m.jobs.c.attributes).where(m.jobs.c.id == job_id)).scalar_one_or_none()
                existing_attributes = dict(existing_attributes or {})
                experience = normalize_experience_level(row["title"])
                title_info = normalize_title(row["title"])
                education = parse_education_requirement(description)
                requirements = parse_job_requirements(description)
                negative_conditions = parse_negative_conditions(description, requirements["clearance"])
                skill_data, skill_requirements = mock_skill_evidence(row, row["title"], description)
                salary_period = str(row.get("salary_period") or "UNKNOWN").upper()
                if salary_period not in {"HOUR", "YEAR"}:
                    salary_period = "UNKNOWN"
                job = {"id": job_id, "company_id": company_id, "requisition": row["requisition"], "title": row["title"].strip(),
                       "description": description, "skills": skill_data["labels"], "location": row["location"],
                       "remote_type": location_facts["remote_type"],
                       "attributes": {"fictional": True, **skill_requirements, "provider": "mock-ats",
                           "employment_type": normalize_employment_type(row["title"] + " " + description),
                           "experience_level": experience["level"], "experience_level_raw": experience["raw"],
                           "normalized_title": title_info["normalized_title"], "title_family": title_info["title_family"],
                           "skill_ids": skill_data["ids"], "skill_mentions": skill_data["mentions"],
                           "education_requirement": education["classification"], "education_requirement_raw": education["raw"],
                           "experience_requirements": requirements["experience"],
                           "certifications": requirements["certifications"],
                           "clearance": requirements["clearance"],
                           "work_authorization": requirements["work_authorization"],
                           "negative_conditions": negative_conditions,
                           "salary_min": row.get("salary_min"), "salary_max": row.get("salary_max"),
                           "salary_period": salary_period, "salary_currency": row.get("salary_currency"),
                           "salary_source": "SOURCE_PROVIDED" if row.get("salary_min") is not None or row.get("salary_max") is not None else "UNKNOWN",
                           "salary_raw": {key: row.get(key) for key in ("salary_min", "salary_max", "salary_currency", "salary_period")},
                           **normalize_reported_timestamp(row.get('reported_posted_at'),
                               reference_at=now(),
                               previous=existing_attributes),
                           "first_seen_at": existing_attributes.get("first_seen_at") or now(), "last_seen_at": now(),
                           "remote_regions": location_facts["remote_regions"], "remote_indicated": location_facts["remote_indicated"],
                           "country": location_facts["country"], "state": location_facts["state"], "city": location_facts["city"]}}
                previous_job = connection.execute(select(m.jobs).where(m.jobs.c.id == job_id).with_for_update()).mappings().one_or_none()
                if previous_job:
                    capture_revision(connection, previous_job, recorded_at=now(),
                                     observed_at=previous_job['attributes'].get('last_seen_at'))
                upsert(connection, m.jobs, job, replace=source != "mock-board")
                persisted = connection.execute(select(m.jobs).where(m.jobs.c.id == job_id)).mappings().one()
                capture_revision(connection, persisted, recorded_at=now(), observed_at=persisted['attributes'].get('last_seen_at'))
                if source == "mock-board":
                    board_route_id = "z" + identity("route", "mock-board", job_id)[1:]
                    upsert(connection, m.routes, {
                        "id": board_route_id, "job_id": job_id, "company_id": company_id,
                        "provider": "mock-board", "tenant": "board",
                        "requisition": row["requisition"], "url": row["application_url"],
                    }, replace=True)
                else:
                    upsert(connection, m.routes, {
                        "id": job_id, "job_id": job_id, "company_id": company_id,
                        "provider": "mock-ats", "tenant": row["tenant"],
                        "requisition": row["requisition"], "url": row["application_url"],
                    }, replace=True)
                persist_posting(connection, {"id": identity(source, row["source_job_id"]), "job_id": job_id,
                    "source": source, "source_job_id": row["source_job_id"], "source_url": source,
                    "application_url": row["application_url"], "raw": row, "fetched_at": now()})
                observe_fixture_posting(connection, identity(source, row['source_job_id']))
                resolve_lifecycle(connection, job_id)
                if not capture_only:
                    explanation = score_ordinary_match(
                        job, profile, feedback_preferences=feedback_preferences,
                    )
                    had_profile_match = connection.execute(select(m.matches.c.id).where(
                        m.matches.c.job_id == job_id,
                        m.matches.c.profile_id == profile_id,
                    ).limit(1)).first() is not None
                    if not had_profile_match:
                        record_job_discovered(connection, profile_id, job_id)
                    score = explanation["score"]
                    if type(score) in (int, float) and isfinite(score):
                        record_match_scored(connection, profile_id, job_id, profile["version"])
                    upsert(connection, m.matches, {"id": identity(job_id, profile_id, profile["version"]), "job_id": job_id,
                        "profile_id": profile_id, "profile_version": profile["version"], **explanation}, replace=True)
            client.check()
            if company_source is None:
                store._audit(connection, profile_id, "MOCK_DISCOVERY_COMPLETE", {
                    "sources": len(sources), "raw_postings": len(all_rows),
                    "source_capabilities": fixture_source_capabilities().as_dict()})
            if import_receipt is not None:
                import_receipt(connection)
            # Recheck the company pause at the end of the import transaction so
            # a pause that landed after the admission guard rolls back jobs,
            # monitoring receipts and audits together.
            if company_source is not None and is_company_paused(
                    connection, company_source.get("company_id")):
                raise ValueError(COMPANY_PAUSED_CODE)
            # Keep the final control check inside the transaction: raising after
            # context exit would report a stop while retaining committed jobs.
            client.check()
        if capture_only:
            return {"job_ids": sorted(captured_job_ids), "postings_captured": len(all_rows)}
        return store.jobs(profile_id)
    finally:
        client.close()
