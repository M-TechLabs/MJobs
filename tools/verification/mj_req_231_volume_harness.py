"""Bounded synthetic volume harness for MJ-REQ-231 (issue #232).

The existing evidence covers a 100,000-posting PostgreSQL snapshot and a
2,000-source headless browser heap snapshot. This harness defines a higher
synthetic volume profile that exceeds both snapshots across every stated scale
axis:

  * 250,000 historical postings
  * 25,000 canonical jobs
  * 5,000 company sources across 1,000 companies
  * 5,000 applications

It verifies server-side cursor pagination and SQL row bounds through the real
FastAPI app, then mounts the built SPA in headless Chromium and checks page
counts, DOM bounds, and GC-stabilized JS heap spread across repeated page
cycles.

The API checks request explicit 40-row pages. The Jobs view does not send a
``limit`` query parameter, so it uses the FastAPI default 200-row page; the
browser phase asserts that default remains bounded and pages/disjointly
advances without growing retained heap.

API checks also assert deterministic seeded page order for jobs, application
history, and company sources, and record SQLite ``EXPLAIN QUERY PLAN`` details
for audit_events reads as observations (no timing thresholds).

Safety guards are intentionally fail-closed:
  * MJOBS_RUN_MJREQ231_HIGHER_VOLUME=1 is required for every run.
  * The higher profile additionally requires a non-empty coordinated slot
    identifier in MJOBS_MJREQ231_VOLUME_SLOT and a 12 GiB available-memory floor.
    The identifier records an externally coordinated grant; it does not acquire a lock.
  * The tiny ``smoke`` profile exists only to validate harness plumbing without
    heavy seeding; it also requires the opt-in variable.
  * Browser checks require ``apps/web/dist/index.html`` to exist.

The harness uses a temporary SQLite file by default and a loopback-bound local API.
When ``MJOBS_TEST_POSTGRES_URL`` points at a disposable loopback PostgreSQL
database (for example the environment exported by ``dev_fixture_guard``), the
same checks use an owned temporary schema in that database and drop only that
schema afterwards. The harness makes no external requests, submissions, pushes,
or Docker/WSL calls itself.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterator, Mapping, Sequence
import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
RESULT_PREFIX = "MJREQ231_VOLUME_HARNESS_RESULT "
OPT_IN_ENV = "MJOBS_RUN_MJREQ231_HIGHER_VOLUME"
PROFILE_ENV = "MJOBS_MJREQ231_VOLUME_PROFILE"
SLOT_ENV = "MJOBS_MJREQ231_VOLUME_SLOT"
POSTGRES_URL_ENV = "MJOBS_TEST_POSTGRES_URL"

PAGE_SIZE = 40
JOBS_UI_PAGE_SIZE = 200
HISTORY_CAP = 20
AUDIT_INDEX_NAME = "ix_audit_events_action_entity_timestamp"
LEGACY_APPLICATION_LIMIT = 200
LEGACY_COMPANY_SOURCE_LIMIT = 100
MAX_RETAINED_HEAP_SPREAD_BYTES = 4 * 1024 * 1024
MAX_SESSION_HEAP_SPREAD_BYTES = 12 * 1024 * 1024
FORCED_CONTROL_ENTRIES = 8_000_000
MIN_FREE_MEMORY_BYTES = 12 * 1024 * 1024 * 1024
SMOKE_MIN_FREE_MEMORY_BYTES = 512 * 1024 * 1024
SEED_CHUNK_SIZE = 2_000
POSTGRES_SEED_COMMIT_BATCHES = 10
HISTORY_EVENTS_PER_SOURCE = 25
PROFILE_ENROLLMENTS_PER_COMPANY = 8

PROFILES: dict[str, dict[str, int]] = {
    "smoke": {
        "companies": 50,
        "sources": 100,
        "jobs": 250,
        "postings": 750,
        "applications": 85,
        "browser_cycles": 1,
    },
    "higher": {
        "companies": 1_000,
        "sources": 5_000,
        "jobs": 25_000,
        "postings": 250_000,
        "applications": 5_000,
        "browser_cycles": 3,
    },
}


@dataclass(frozen=True)
class Profile:
    name: str
    companies: int
    sources: int
    jobs: int
    postings: int
    applications: int
    browser_cycles: int


def validate_profile(name: str) -> Profile:
    if name not in PROFILES:
        raise ValueError(f"Unknown volume profile: {name!r}")
    values = PROFILES[name]
    profile = Profile(name=name, **values)
    for field in ("companies", "sources", "jobs", "postings", "applications", "browser_cycles"):
        value = getattr(profile, field)
        if type(value) is not int or value <= 0:
            raise ValueError(f"Volume profile {name!r} has invalid {field}: {value!r}")
    if profile.sources % profile.companies:
        raise ValueError(f"Volume profile {name!r} sources must be divisible by companies")
    if profile.applications > profile.jobs:
        raise ValueError(f"Volume profile {name!r} applications must not exceed jobs")
    if profile.sources <= PAGE_SIZE * 2 or profile.applications <= PAGE_SIZE * 2:
        raise ValueError(
            f"Volume profile {name!r} must exceed two 40-row pages on sources and applications"
        )
    if profile.jobs <= max(PAGE_SIZE * 2, JOBS_UI_PAGE_SIZE):
        raise ValueError(
            f"Volume profile {name!r} must exceed the Jobs UI default page on every axis"
        )
    return profile


def available_host_memory_bytes() -> int | None:
    """Return currently available physical memory without changing host state."""
    if sys.platform == "win32":
        try:
            import ctypes

            class MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MemoryStatusEx()
            status.dwLength = ctypes.sizeof(MemoryStatusEx)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            return int(status.ullAvailPhys)
        except (AttributeError, OSError, ValueError):
            return None
    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            for line in meminfo.read_text(encoding="ascii", errors="ignore").splitlines():
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        pages = os.sysconf("SC_AVPHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and page_size > 0:
            return int(pages * page_size)
    except (AttributeError, OSError, ValueError):
        pass
    return None


def evaluate_preflight(
    profile_name: str,
    env: Mapping[str, str],
    *,
    free_memory_bytes: int | None,
    web_dist_present: bool,
    phase: str,
) -> dict[str, Any]:
    """Decide whether the harness may start without seeding any volume."""
    reasons: list[str] = []
    if profile_name not in PROFILES:
        reasons.append(f"Unknown volume profile: {profile_name!r}")
    if phase not in {"api", "browser", "both"}:
        reasons.append(f"Unknown phase: {phase!r}")
    postgres_url = (env.get(POSTGRES_URL_ENV) or "").strip()
    if postgres_url:
        try:
            disposable_postgres_url(postgres_url)
        except ValueError as error:
            reasons.append(str(error))
    if env.get(OPT_IN_ENV) != "1":
        reasons.append(f"Set {OPT_IN_ENV}=1 for an explicit harness run")
    slot_present = False
    required_memory: int | None = None
    if profile_name in PROFILES:
        profile = validate_profile(profile_name)
        if profile.name == "higher":
            slot = (env.get(SLOT_ENV) or "").strip()
            slot_present = bool(slot)
            if not slot_present:
                reasons.append(
                    f"Volume profile 'higher' requires a non-empty coordinated slot in {SLOT_ENV}"
                )
            required_memory = MIN_FREE_MEMORY_BYTES
        else:
            required_memory = SMOKE_MIN_FREE_MEMORY_BYTES
        if free_memory_bytes is None:
            reasons.append("Available host memory could not be determined")
        elif free_memory_bytes < required_memory:
            reasons.append(
                f"Available host memory {free_memory_bytes} bytes is below the "
                f"{required_memory}-byte floor for profile {profile.name!r}"
            )
    if phase in {"browser", "both"} and not web_dist_present:
        reasons.append("Build apps/web before the browser phase (apps/web/dist/index.html missing)")
    return {
        "allowed": not reasons,
        "status": "READY" if not reasons else "NOT_RUN",
        "profile": profile_name,
        "phase": phase,
        "database": "postgresql" if postgres_url else "sqlite",
        "reasons": reasons,
        "slot_present": slot_present,
        "required_free_memory_bytes": required_memory,
        "available_free_memory_bytes": free_memory_bytes,
        "web_dist_present": web_dist_present,
    }


def retained_heap_spread(samples: Sequence[int]) -> int:
    if len(samples) < 2:
        raise ValueError("Retained JS heap verification needs at least two samples")
    values = [int(sample) for sample in samples]
    if any(value <= 0 for value in values):
        raise ValueError("Retained JS heap samples must be positive byte counts")
    return max(values) - min(values)


def assert_retained_heap_spread(
    samples: Sequence[int],
    *,
    label: str,
    limit: int = MAX_RETAINED_HEAP_SPREAD_BYTES,
) -> int:
    spread = retained_heap_spread(samples)
    if spread > limit:
        raise AssertionError(
            f"{label} retained JS heap spread was {spread} bytes, above the "
            f"{limit}-byte bound"
        )
    return spread


def page_row_ids(
    label: str,
    payload: Mapping[str, Any],
    *,
    rows_key: str,
    limit: int,
    expected_total: int | None = None,
    require_more: bool | None = None,
) -> list[str]:
    rows = payload.get(rows_key)
    if not isinstance(rows, list):
        raise AssertionError(f"{label} response is missing {rows_key!r} list")
    if len(rows) > limit:
        raise AssertionError(
            f"{label} returned {len(rows)} rows, above the {limit}-row page bound"
        )
    if expected_total is not None and payload.get("total_count") != expected_total:
        raise AssertionError(
            f"{label} total_count was {payload.get('total_count')!r}, expected {expected_total}"
        )
    if require_more is True:
        if payload.get("has_more") is not True:
            raise AssertionError(f"{label} expected has_more=True")
        cursor = payload.get("next_cursor")
        if not isinstance(cursor, str) or not cursor:
            raise AssertionError(f"{label} expected a non-empty next_cursor")
    ids: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise AssertionError(f"{label} returned a non-object row")
        row_id = row.get("id")
        if not isinstance(row_id, str) or not row_id:
            raise AssertionError(f"{label} returned a row without a string id")
        ids.append(row_id)
    if len(set(ids)) != len(ids):
        raise AssertionError(f"{label} repeated a row id within one page")
    return ids


def assert_disjoint_pages(label: str, first_ids: Sequence[str], second_ids: Sequence[str]) -> None:
    overlap = set(first_ids) & set(second_ids)
    if overlap:
        sample = sorted(overlap)[:3]
        raise AssertionError(f"{label} pages overlapped on {len(overlap)} ids, e.g. {sample}")


def expected_job_ids(count: int) -> list[str]:
    """Seeded Jobs order for the default score/title/id sort (all scores null)."""
    return [f"scale-job-{index:06d}" for index in range(count)]


def expected_company_source_ids(count: int) -> list[str]:
    """Seeded company-source order: company name then source id both increase with index."""
    return [f"scale-source-{index:05d}" for index in range(count)]


def expected_application_history_ids(count: int) -> list[str]:
    """Seeded history order: created_at desc, id desc; each hour holds three ids."""
    ordered = sorted(range(count), key=lambda index: (index // 3, index), reverse=True)
    return [f"scale-app-{index:05d}" for index in ordered]


def classify_sqlite_plan_lines(plan_lines: Sequence[str]) -> dict[str, bool]:
    lines = [str(line) for line in plan_lines]
    return {
        "scans_audit_events": any("SCAN audit_events" in line for line in lines),
        "uses_audit_index": any(AUDIT_INDEX_NAME in line for line in lines),
    }


def classify_postgres_plan_lines(plan_lines: Sequence[str]) -> dict[str, bool]:
    lines = [str(line) for line in plan_lines]
    return {
        "scans_audit_events": any(
            "seq scan on audit_events" in line.casefold() for line in lines
        ),
        "uses_audit_index": any(AUDIT_INDEX_NAME in line for line in lines),
    }


def disposable_postgres_url(value: str):
    """Validate the explicit loopback disposable database URL without echoing it."""
    from sqlalchemy.engine import make_url

    if not isinstance(value, str) or not value.strip():
        raise ValueError("An explicit loopback disposable mjobs_test database URL is required")
    try:
        url = make_url(value)
    except Exception as error:
        raise ValueError(
            "An explicit loopback disposable mjobs_test database URL is required"
        ) from error
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in {"localhost", "127.0.0.1", "::1"}
        or not url.database
        or not (url.database == "mjobs_test" or url.database.startswith("mjobs_test_"))
        or url.query
    ):
        # Query parameters can override libpq host/database/service selection.
        raise ValueError("An explicit loopback disposable mjobs_test database URL is required")
    return url


def audit_query_plans(
    store,
    measured: Sequence[tuple[str, Any, int]],
    *,
    table: str = "audit_events",
) -> list[dict[str, Any]]:
    """Capture deterministic EXPLAIN details for audit reads on supported dialects.

    The plans are recorded as observations, not timing thresholds. The harness
    asserts only that the expected audit query shapes are present on SQLite and
    PostgreSQL.
    """
    dialect = store.engine.dialect.name
    if dialect not in {"sqlite", "postgresql"}:
        return []
    plans: list[dict[str, Any]] = []
    with store.engine.connect() as connection:
        for statement, params, returned_rows in measured:
            lower = statement.lower()
            if table not in lower:
                continue
            if dialect == "sqlite":
                raw = connection.exec_driver_sql(
                    "EXPLAIN QUERY PLAN " + statement, params
                ).fetchall()
                lines = [str(row[-1]) for row in raw]
                flags = classify_sqlite_plan_lines(lines)
            else:
                raw = connection.exec_driver_sql("EXPLAIN " + statement, params).fetchall()
                lines = [str(row[0]) for row in raw]
                flags = classify_postgres_plan_lines(lines)
            if _is_history_query(statement):
                kind = "company_source_history"
            elif "distinct" in lower:
                kind = "profile_company_association"
            else:
                kind = "other_audit_query"
            plans.append({
                "kind": kind,
                "returned_rows": returned_rows,
                "plan": lines,
                **flags,
            })
    return sorted(plans, key=lambda item: item["kind"])


def sqlite_audit_query_plans(
    store,
    measured: Sequence[tuple[str, Any, int]],
    *,
    table: str = "audit_events",
) -> list[dict[str, Any]]:
    if store.engine.dialect.name != "sqlite":
        return []
    return audit_query_plans(store, measured, table=table)


def assert_audit_query_plans(plans: Sequence[Mapping[str, Any]]) -> None:
    """Require both company-source audit query shapes to use the existing index."""
    expected_kinds = {"company_source_history", "profile_company_association"}
    by_kind = {
        plan.get("kind"): plan
        for plan in plans
        if plan.get("kind") in expected_kinds
    }
    if set(by_kind) != expected_kinds:
        raise AssertionError(
            "Expected company-source history and profile-company audit plans, got "
            f"{sorted(str(kind) for kind in by_kind)}"
        )
    for kind, plan in sorted(by_kind.items()):
        if not plan.get("uses_audit_index") or plan.get("scans_audit_events"):
            raise AssertionError(
                f"{kind} audit query did not use {AUDIT_INDEX_NAME}: {plan.get('plan')}"
            )


def _parameter_values(parameters: Any) -> list[Any]:
    if isinstance(parameters, Mapping):
        return list(parameters.values())
    return list(parameters)


def _is_history_query(statement: str) -> bool:
    lower = statement.lower()
    return "row_number() over" in lower and "audit_events" in lower


def _is_latest_availability_query(statement: str) -> bool:
    lower = statement.lower()
    return "row_number() over" in lower and "source_quality_observations" in lower


def assert_company_source_sql_bounds(
    measured: Sequence[tuple[str, Any, int]],
    *,
    limit: int,
    expect_history_rows: int | None = None,
    expect_availability_rows: int | None = None,
) -> dict[str, int]:
    history = [item for item in measured if _is_history_query(item[0])]
    availability = [item for item in measured if _is_latest_availability_query(item[0])]
    if len(history) != 1:
        raise AssertionError(f"Expected one company-source history query, found {len(history)}")
    if len(availability) != 1:
        raise AssertionError(
            f"Expected one latest-availability query, found {len(availability)}"
        )
    history_statement, history_params, history_rows = history[0]
    if "LIMIT" not in history_statement.upper():
        raise AssertionError("Company-source history query is missing SQL LIMIT")
    if limit * HISTORY_CAP not in _parameter_values(history_params):
        raise AssertionError(
            f"Company-source history query does not bind LIMIT {limit * HISTORY_CAP}"
        )
    if history_rows > limit * HISTORY_CAP:
        raise AssertionError(
            f"Company-source history query returned {history_rows} rows, above {limit * HISTORY_CAP}"
        )
    if expect_history_rows is not None and history_rows != expect_history_rows:
        raise AssertionError(
            f"Company-source history query returned {history_rows} rows, expected {expect_history_rows}"
        )
    availability_statement, availability_params, availability_rows = availability[0]
    if "LIMIT" not in availability_statement.upper():
        raise AssertionError("Latest-availability query is missing SQL LIMIT")
    if limit not in _parameter_values(availability_params):
        raise AssertionError(f"Latest-availability query does not bind LIMIT {limit}")
    if availability_rows > limit:
        raise AssertionError(
            f"Latest-availability query returned {availability_rows} rows, above {limit}"
        )
    if expect_availability_rows is not None and availability_rows != expect_availability_rows:
        raise AssertionError(
            f"Latest-availability query returned {availability_rows} rows, "
            f"expected {expect_availability_rows}"
        )
    max_other = max(
        (rows for statement, _params, rows in measured if not _is_history_query(statement)),
        default=0,
    )
    if max_other > limit:
        raise AssertionError(
            f"Company-source page issued a non-history query returning {max_other} rows, "
            f"above page bound {limit}"
        )
    return {
        "history_rows": history_rows,
        "history_limit": limit * HISTORY_CAP,
        "availability_rows": availability_rows,
        "availability_limit": limit,
        "max_other_rows": max_other,
    }


def _batches(items: Iterator[dict[str, Any]], size: int = SEED_CHUNK_SIZE) -> Iterator[list[dict[str, Any]]]:
    batch: list[dict[str, Any]] = []
    for item in items:
        batch.append(item)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


def seed_synthetic_volume(store, profile_name: str) -> dict[str, Any]:
    """Seed a deterministic synthetic volume into an already migrated store."""
    from packages.persistence import models as m

    profile = validate_profile(profile_name)
    started = time.perf_counter()
    company_ids = [f"scale-co-{index:06d}" for index in range(profile.companies)]
    sources_per_company = profile.sources // profile.companies
    source_ids = [f"scale-source-{index:05d}" for index in range(profile.sources)]
    source_endpoints = [
        f"https://{source_id}.example.invalid/jobs.xml" for source_id in source_ids
    ]
    profile_version = store.profile("fixture")["version"]
    base_created = datetime(2026, 1, 1, tzinfo=timezone.utc)
    base_audit = datetime(2026, 11, 1, tzinfo=timezone.utc)

    def companies() -> Iterator[dict[str, Any]]:
        for index, company_id in enumerate(company_ids):
            yield {
                "id": company_id,
                "name": f"Scale Employer {index:06d}",
                "domain": f"scale-{index:06d}.example.invalid",
            }

    def company_sources() -> Iterator[dict[str, Any]]:
        for index, source_id in enumerate(source_ids):
            company_id = company_ids[index // sources_per_company]
            yield {
                "id": source_id,
                "company_id": company_id,
                "provider": "rss",
                "tenant": f"scale-tenant-{index:05d}",
                "endpoint": source_endpoints[index],
                "feed_url": source_endpoints[index],
                "career_url": f"https://{source_id}.example.invalid/jobs",
                "collection_strategy": "RSS",
                "discovered_automatically": True,
                "confidence": 0.8,
                "enabled": True,
                "origin": "AUTO_DISCOVERED",
                "priority": "NORMAL",
            }

    def jobs() -> Iterator[dict[str, Any]]:
        for index in range(profile.jobs):
            yield {
                "id": f"scale-job-{index:06d}",
                "company_id": company_ids[index % profile.companies],
                "requisition": f"scale-req-{index:06d}",
                "title": f"Synthetic Scale Role {index:06d}",
                "description": "Synthetic fixture posting for MJ-REQ-231 volume verification.",
                "skills": [],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            }

    def routes() -> Iterator[dict[str, Any]]:
        for index in range(profile.jobs):
            yield {
                "id": f"scale-route-{index:06d}",
                "job_id": f"scale-job-{index:06d}",
                "company_id": company_ids[index % profile.companies],
                "provider": "fixture",
                "tenant": "synthetic-scale",
                "requisition": f"scale-req-{index:06d}",
                "url": f"http://127.0.0.1:1/apply/{index:06d}",
            }

    def postings() -> Iterator[dict[str, Any]]:
        for index in range(profile.postings):
            job_index = index % profile.jobs
            yield {
                "id": f"scale-post-{index:07d}",
                "job_id": f"scale-job-{job_index:06d}",
                "source": "synthetic-scale",
                "source_job_id": f"scale-src-{index:07d}",
                "source_url": f"https://scale.example.invalid/jobs/{index:07d}",
                "application_url": f"http://127.0.0.1:1/apply/{job_index:06d}",
                "raw": {},
                "fetched_at": "2026-12-01T00:00:00+00:00",
            }

    def applications() -> Iterator[dict[str, Any]]:
        for index in range(profile.applications):
            created_at = (base_created + timedelta(hours=index // 3)).isoformat()
            yield {
                "id": f"scale-app-{index:05d}",
                "job_id": f"scale-job-{index:06d}",
                "route_id": f"scale-route-{index:06d}",
                "profile_id": "fixture",
                "profile_version": profile_version,
                "state": "PREPARED",
                "target": "MOCK",
                "fact_ids": [],
                "trace": [],
                "document_version": 1,
                "created_at": created_at,
            }

    def audit_events() -> Iterator[dict[str, Any]]:
        for source_index in range(profile.sources):
            source_id = source_ids[source_index]
            company_id = company_ids[source_index // sources_per_company]
            for event_index in range(HISTORY_EVENTS_PER_SOURCE):
                yield {
                    "id": f"scale-audit-{source_index:05d}-{event_index:02d}",
                    "entity_id": company_id,
                    "action": "COMPANY_SOURCE_REFRESHED",
                    "timestamp": (base_audit + timedelta(minutes=event_index)).isoformat(),
                    "payload": {"company_source_id": source_id},
                }
        for company_index, company_id in enumerate(company_ids):
            for event_index in range(PROFILE_ENROLLMENTS_PER_COMPANY):
                yield {
                    "id": f"scale-enroll-{company_index:06d}-{event_index:02d}",
                    "entity_id": "fixture",
                    "action": "COMPANY_DISCOVERED",
                    "timestamp": (base_audit + timedelta(minutes=event_index)).isoformat(),
                    "payload": {"company_id": company_id},
                }

    def observations() -> Iterator[dict[str, Any]]:
        for source_index in range(profile.sources):
            yield {
                "id": f"scale-observation-{source_index:05d}",
                "company_source_id": source_ids[source_index],
                "source_endpoint": source_endpoints[source_index],
                "observed_at": "2026-12-01T00:00:00+00:00",
                "succeeded": True,
                "available": True,
            }

    table_rows = (
        (m.companies, companies()),
        (m.company_sources, company_sources()),
        (m.jobs, jobs()),
        (m.routes, routes()),
        (m.postings, postings()),
        (m.applications, applications()),
        (m.audit, audit_events()),
        (m.source_quality_observations, observations()),
    )
    tables = (
        m.companies,
        m.company_sources,
        m.jobs,
        m.routes,
        m.postings,
        m.applications,
        m.audit,
        m.source_quality_observations,
    )
    if store.engine.dialect.name == "postgresql":
        # The disposable fixture guard gives PostgreSQL 512 MiB of memory and a
        # 512 MiB tmpfs data directory. Commit and checkpoint bounded batches
        # so WAL and table files stay inside those unchanged fixture limits.
        for table, rows in table_rows:
            for batch_index, batch in enumerate(_batches(rows), start=1):
                with store.engine.begin() as connection:
                    connection.execute(table.insert(), batch)
                if batch_index % POSTGRES_SEED_COMMIT_BATCHES == 0:
                    with store.engine.connect() as connection:
                        connection = connection.execution_options(
                            isolation_level="AUTOCOMMIT"
                        )
                        connection.exec_driver_sql("CHECKPOINT")
            with store.engine.connect() as connection:
                connection = connection.execution_options(isolation_level="AUTOCOMMIT")
                connection.exec_driver_sql("CHECKPOINT")
        with store.engine.begin() as connection:
            for table in tables:
                connection.exec_driver_sql("ANALYZE " + table.name)
    else:
        with store.engine.begin() as connection:
            for table, rows in table_rows:
                for batch in _batches(rows):
                    connection.execute(table.insert(), batch)
            for table in tables:
                connection.exec_driver_sql("ANALYZE " + table.name)
    return {
        "counts": {
            "companies": profile.companies,
            "sources": profile.sources,
            "jobs": profile.jobs,
            "postings": profile.postings,
            "applications": profile.applications,
            "audit_events": (
                profile.sources * HISTORY_EVENTS_PER_SOURCE
                + profile.companies * PROFILE_ENROLLMENTS_PER_COMPANY
            ),
            "availability_observations": profile.sources,
        },
        "seed_s": round(time.perf_counter() - started, 4),
    }


@contextlib.contextmanager
def prepared_volume_store(profile_name: str, *, postgres_url: str | None = None):
    """Create, migrate, seed, and dispose one isolated synthetic store.

    Without ``postgres_url`` this is a temporary SQLite file. With it, the
    validated URL must target a disposable loopback ``mjobs_test*`` database;
    the harness creates an owned random schema, migrates it, seeds it, and
    drops only that schema afterwards.
    """
    from packages.persistence.store import Store
    from tests.integration.test_spine import PROFILE
    import copy

    profile = validate_profile(profile_name)
    if postgres_url is not None:
        from alembic import command
        from alembic.config import Config
        from sqlalchemy import create_engine, text
        from uuid import uuid4

        url = disposable_postgres_url(postgres_url)
        schema = "mjobs_vol231_" + uuid4().hex
        admin = create_engine(url)
        store = None
        schema_created = False
        with tempfile.TemporaryDirectory(prefix=f"mjobs-231-{profile.name}-") as directory:
            root = Path(directory)
            primary_error = None
            try:
                with admin.begin() as connection:
                    connection.execute(text('CREATE SCHEMA "' + schema + '"'))
                    schema_created = True
                scoped = url.update_query_dict({
                    "options": (
                        "-csearch_path=" + schema + " -cstatement_timeout=300000"
                    ),
                })
                database_url = scoped.render_as_string(hide_password=False)
                config = Config(str(ROOT / "alembic.ini"))
                config.set_main_option("script_location", str(ROOT / "migrations"))
                config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
                previous_database_url = os.environ.get("MJOBS_DATABASE_URL")
                os.environ["MJOBS_DATABASE_URL"] = database_url
                try:
                    command.upgrade(config, "head")
                finally:
                    if previous_database_url is None:
                        os.environ.pop("MJOBS_DATABASE_URL", None)
                    else:
                        os.environ["MJOBS_DATABASE_URL"] = previous_database_url
                store = Store(database_url)
                store.bind_workspace_mode("PERSONAL")
                store.save_profile(copy.deepcopy(PROFILE))
                seed_observation = seed_synthetic_volume(store, profile.name)
                yield store, root, seed_observation
            except BaseException as error:
                primary_error = error
                raise
            finally:
                try:
                    if store is not None:
                        store.engine.dispose()
                    if schema_created:
                        try:
                            with admin.begin() as connection:
                                connection.execute(
                                    text('DROP SCHEMA IF EXISTS "' + schema + '" CASCADE')
                                )
                        except Exception:
                            if primary_error is None:
                                raise
                finally:
                    admin.dispose()
        return
    with tempfile.TemporaryDirectory(prefix=f"mjobs-231-{profile.name}-") as directory:
        root = Path(directory)
        store = Store(f"sqlite:///{(root / 'volume.db').as_posix()}")
        try:
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            store.save_profile(copy.deepcopy(PROFILE))
            seed_observation = seed_synthetic_volume(store, profile.name)
            yield store, root, seed_observation
        finally:
            store.engine.dispose()


def _measure_request(store, call: Callable[[], Any]) -> tuple[Any, list[tuple[str, Any, int]], float]:
    from sqlalchemy import event

    statements: list[tuple[str, Any]] = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            statements.append((statement, parameters))

    event.listen(store.engine, "before_cursor_execute", capture)
    started = time.perf_counter()
    try:
        result = call()
    finally:
        elapsed = time.perf_counter() - started
        event.remove(store.engine, "before_cursor_execute", capture)
    measured: list[tuple[str, Any, int]] = []
    with store.engine.connect() as connection:
        for statement, parameters in statements:
            params = parameters if isinstance(parameters, Mapping) else tuple(parameters)
            returned = int(
                connection.exec_driver_sql(
                    f"SELECT COUNT(*) FROM ({statement}) AS measured", params
                ).scalar_one()
            )
            measured.append((statement, params, returned))
    return result, measured, elapsed


def _timed_request(call: Callable[[], Any]) -> tuple[Any, float]:
    started = time.perf_counter()
    result = call()
    return result, time.perf_counter() - started


def run_api_checks(store, root: Path, profile_name: str) -> dict[str, Any]:
    from fastapi.testclient import TestClient
    from apps.api.main import create_app

    profile = validate_profile(profile_name)
    client = TestClient(
        create_app(
            store,
            "http://127.0.0.1:1",
            root / "api-outputs",
            redis_url="redis://127.0.0.1:1/0",
            operation_mode="PERSONAL",
        )
    )
    observations: dict[str, Any] = {"page_size": PAGE_SIZE}

    jobs_params = {"profile_id": "fixture", "limit": PAGE_SIZE}
    response, elapsed = _timed_request(
        lambda: client.get("/jobs", params=jobs_params)
    )
    if response.status_code != 200:
        raise AssertionError(f"/jobs page 1 failed: {response.status_code} {response.text[:200]}")
    jobs_body = response.json()
    jobs_ids_1 = page_row_ids(
        "jobs page 1", jobs_body, rows_key="jobs", limit=PAGE_SIZE, require_more=True
    )
    if len(jobs_ids_1) != PAGE_SIZE:
        raise AssertionError(f"jobs page 1 returned {len(jobs_ids_1)} rows, expected {PAGE_SIZE}")
    next_cursor = jobs_body.get("next_cursor")
    response2, elapsed2 = _timed_request(
        lambda: client.get(
            "/jobs", params={**jobs_params, "cursor": next_cursor}
        )
    )
    if response2.status_code != 200:
        raise AssertionError(f"/jobs page 2 failed: {response2.status_code}")
    jobs_ids_2 = page_row_ids(
        "jobs page 2", response2.json(), rows_key="jobs", limit=PAGE_SIZE, require_more=True
    )
    if len(jobs_ids_2) != PAGE_SIZE:
        raise AssertionError(f"jobs page 2 returned {len(jobs_ids_2)} rows, expected {PAGE_SIZE}")
    assert_disjoint_pages("jobs", jobs_ids_1, jobs_ids_2)
    expected_jobs = expected_job_ids(profile.jobs)
    if jobs_ids_1 != expected_jobs[:PAGE_SIZE]:
        raise AssertionError("jobs page 1 did not match deterministic seeded sort order")
    if jobs_ids_2 != expected_jobs[PAGE_SIZE:PAGE_SIZE * 2]:
        raise AssertionError("jobs page 2 did not match deterministic seeded sort order")
    observations["jobs"] = {
        "page1_rows": len(jobs_ids_1),
        "page2_rows": len(jobs_ids_2),
        "pages_disjoint": True,
        "deterministic_order": True,
        "page1_s": round(elapsed, 4),
        "page2_s": round(elapsed2, 4),
    }

    history_params = {
        "profile_id": "fixture",
        "view": "history",
        "limit": PAGE_SIZE,
    }
    response, elapsed = _timed_request(
        lambda: client.get("/applications", params=history_params)
    )
    if response.status_code != 200:
        raise AssertionError(
            f"/applications history page 1 failed: {response.status_code} {response.text[:200]}"
        )
    history_body = response.json()
    if history_body.get("limit") != PAGE_SIZE:
        raise AssertionError("application history page 1 limit metadata mismatch")
    history_ids_1 = page_row_ids(
        "application history page 1",
        history_body,
        rows_key="applications",
        limit=PAGE_SIZE,
        expected_total=profile.applications,
        require_more=True,
    )
    if len(history_ids_1) != PAGE_SIZE:
        raise AssertionError(
            f"application history page 1 returned {len(history_ids_1)} rows, expected {PAGE_SIZE}"
        )
    history_cursor = history_body.get("next_cursor")
    response2, elapsed2 = _timed_request(
        lambda: client.get(
            "/applications", params={**history_params, "cursor": history_cursor}
        )
    )
    if response2.status_code != 200:
        raise AssertionError(f"/applications history page 2 failed: {response2.status_code}")
    history_body_2 = response2.json()
    if history_body_2.get("limit") != PAGE_SIZE:
        raise AssertionError("application history page 2 limit metadata mismatch")
    history_ids_2 = page_row_ids(
        "application history page 2",
        history_body_2,
        rows_key="applications",
        limit=PAGE_SIZE,
        expected_total=profile.applications,
        require_more=True,
    )
    if len(history_ids_2) != PAGE_SIZE:
        raise AssertionError(
            f"application history page 2 returned {len(history_ids_2)} rows, expected {PAGE_SIZE}"
        )
    assert_disjoint_pages("application history", history_ids_1, history_ids_2)
    expected_history = expected_application_history_ids(profile.applications)
    if history_ids_1 != expected_history[:PAGE_SIZE]:
        raise AssertionError(
            "application history page 1 did not match deterministic newest/id order"
        )
    if history_ids_2 != expected_history[PAGE_SIZE:PAGE_SIZE * 2]:
        raise AssertionError(
            "application history page 2 did not match deterministic newest/id order"
        )

    legacy_response, _legacy_elapsed = _timed_request(
        lambda: client.get("/applications", params={"profile_id": "fixture"})
    )
    if legacy_response.status_code != 200:
        raise AssertionError(f"legacy /applications failed: {legacy_response.status_code}")
    legacy_body = legacy_response.json()
    legacy_rows = legacy_body.get("applications")
    if not isinstance(legacy_rows, list) or len(legacy_rows) > LEGACY_APPLICATION_LIMIT:
        raise AssertionError(
            f"legacy /applications returned {len(legacy_rows) if isinstance(legacy_rows, list) else 'invalid'} rows"
        )
    expected_legacy = min(LEGACY_APPLICATION_LIMIT, profile.applications)
    if len(legacy_rows) != expected_legacy:
        raise AssertionError(
            f"legacy /applications returned {len(legacy_rows)} rows, expected {expected_legacy}"
        )
    if legacy_body.get("pending_count") != profile.applications:
        raise AssertionError(
            f"legacy /applications pending_count was {legacy_body.get('pending_count')!r}, "
            f"expected {profile.applications}"
        )
    observations["application_history"] = {
        "total_count": history_body.get("total_count"),
        "page1_rows": len(history_ids_1),
        "page2_rows": len(history_ids_2),
        "pages_disjoint": True,
        "deterministic_order": True,
        "legacy_rows": len(legacy_rows),
        "legacy_pending_count": legacy_body.get("pending_count"),
        "page1_s": round(elapsed, 4),
        "page2_s": round(elapsed2, 4),
    }

    source_params = {"profile_id": "fixture", "limit": PAGE_SIZE}
    response, measured, elapsed = _measure_request(
        store, lambda: client.get("/company-sources/view", params=source_params)
    )
    if response.status_code != 200:
        raise AssertionError(
            f"/company-sources/view page 1 failed: {response.status_code} {response.text[:200]}"
        )
    source_body = response.json()
    if source_body.get("limit") != PAGE_SIZE:
        raise AssertionError("company source page 1 limit metadata mismatch")
    source_ids_1 = page_row_ids(
        "company source page 1",
        source_body,
        rows_key="company_sources",
        limit=PAGE_SIZE,
        expected_total=profile.sources,
        require_more=True,
    )
    if len(source_ids_1) != PAGE_SIZE:
        raise AssertionError(
            f"company source page 1 returned {len(source_ids_1)} rows, expected {PAGE_SIZE}"
        )
    sql_bounds = assert_company_source_sql_bounds(
        measured,
        limit=PAGE_SIZE,
        expect_history_rows=PAGE_SIZE * HISTORY_CAP,
        expect_availability_rows=PAGE_SIZE,
    )
    audit_plans = audit_query_plans(store, measured)
    # SQLite's plan shape is stable at both volumes. PostgreSQL can correctly
    # choose a sequential scan on the tiny smoke table, so index-plan
    # enforcement applies to the higher-volume profile only; both are recorded.
    if store.engine.dialect.name == "sqlite" or (
        store.engine.dialect.name == "postgresql" and profile.name == "higher"
    ):
        assert_audit_query_plans(audit_plans)
    source_cursor = source_body.get("next_cursor")
    response2, measured2, _elapsed2 = _measure_request(
        store,
        lambda: client.get(
            "/company-sources/view", params={**source_params, "cursor": source_cursor}
        ),
    )
    if response2.status_code != 200:
        raise AssertionError(
            f"/company-sources/view page 2 failed: {response2.status_code}"
        )
    source_body_2 = response2.json()
    if source_body_2.get("limit") != PAGE_SIZE:
        raise AssertionError("company source page 2 limit metadata mismatch")
    source_ids_2 = page_row_ids(
        "company source page 2",
        source_body_2,
        rows_key="company_sources",
        limit=PAGE_SIZE,
        expected_total=profile.sources,
        require_more=True,
    )
    if len(source_ids_2) != PAGE_SIZE:
        raise AssertionError(
            f"company source page 2 returned {len(source_ids_2)} rows, expected {PAGE_SIZE}"
        )
    assert_disjoint_pages("company source", source_ids_1, source_ids_2)
    expected_sources = expected_company_source_ids(profile.sources)
    if source_ids_1 != expected_sources[:PAGE_SIZE]:
        raise AssertionError("company source page 1 did not match deterministic order")
    if source_ids_2 != expected_sources[PAGE_SIZE:PAGE_SIZE * 2]:
        raise AssertionError("company source page 2 did not match deterministic order")
    assert_company_source_sql_bounds(
        measured2,
        limit=PAGE_SIZE,
        expect_history_rows=PAGE_SIZE * HISTORY_CAP,
        expect_availability_rows=PAGE_SIZE,
    )
    legacy_source_response = client.get(
        "/company-sources/view", params={"profile_id": "fixture"}
    )
    if legacy_source_response.status_code != 200:
        raise AssertionError(
            f"legacy /company-sources/view failed: {legacy_source_response.status_code}"
        )
    legacy_source_body = legacy_source_response.json()
    legacy_source_rows = legacy_source_body.get("company_sources", [])
    if len(legacy_source_rows) > LEGACY_COMPANY_SOURCE_LIMIT:
        raise AssertionError(
            f"legacy /company-sources/view returned {len(legacy_source_rows)} rows, "
            f"above {LEGACY_COMPANY_SOURCE_LIMIT}"
        )
    if profile.sources > LEGACY_COMPANY_SOURCE_LIMIT:
        if legacy_source_body.get("total_count") != profile.sources:
            raise AssertionError("legacy /company-sources/view total_count mismatch")
        if legacy_source_body.get("limit") != LEGACY_COMPANY_SOURCE_LIMIT:
            raise AssertionError("legacy /company-sources/view limit metadata mismatch")
    observations["company_source_view"] = {
        "total_count": source_body.get("total_count"),
        "page1_rows": len(source_ids_1),
        "page2_rows": len(source_ids_2),
        "pages_disjoint": True,
        "deterministic_order": True,
        "sql_bounds": sql_bounds,
        "sql_plans": audit_plans,
        "legacy_rows": len(legacy_source_rows),
        "page1_s": round(elapsed, 4),
    }
    from services.operations.source_relationship_graph import (
        MAX_GRAPH_EDGES,
        MAX_GRAPH_NODES,
    )
    graph_response, graph_elapsed = _timed_request(
        lambda: client.get("/profiles/fixture/source-relationship-graph")
    )
    if graph_response.status_code != 200:
        raise AssertionError(
            f"/profiles/fixture/source-relationship-graph failed: "
            f"{graph_response.status_code} {graph_response.text[:200]}"
        )
    graph_body = graph_response.json()
    graph_nodes = graph_body.get("nodes")
    graph_edges = graph_body.get("edges")
    if not isinstance(graph_nodes, list) or not isinstance(graph_edges, list):
        raise AssertionError("source relationship graph response is missing nodes/edges lists")
    if len(graph_nodes) > MAX_GRAPH_NODES + 1 or len(graph_edges) > MAX_GRAPH_EDGES + 1:
        raise AssertionError(
            "source relationship graph response exceeded bounded node/edge sentinels"
        )
    graph_truncated = graph_body.get("truncated") is True
    if profile.name == "higher" and not graph_truncated:
        raise AssertionError("higher-profile source relationship graph was not marked truncated")
    observations["source_relationship_graph"] = {
        "nodes": len(graph_nodes),
        "edges": len(graph_edges),
        "truncated": graph_truncated,
        "page_s": round(graph_elapsed, 4),
    }
    observations["status"] = "PASS"
    return observations


def run_browser_checks(store, root: Path, profile_name: str) -> dict[str, Any]:
    from urllib.parse import parse_qsl, urlsplit

    from playwright.sync_api import expect, sync_playwright
    import uvicorn

    from apps.api.main import create_app
    from fixtures.browser_ports import bound_browser_socket
    from services.operations.source_relationship_graph import (
        MAX_GRAPH_EDGES,
        MAX_GRAPH_NODES,
    )

    profile = validate_profile(profile_name)
    expected_jobs_page1 = min(JOBS_UI_PAGE_SIZE, profile.jobs)
    expected_jobs_page2 = min(JOBS_UI_PAGE_SIZE, profile.jobs - JOBS_UI_PAGE_SIZE)
    expected_page2 = {
        "applications": min(PAGE_SIZE, profile.applications - PAGE_SIZE),
        "sources": min(PAGE_SIZE, profile.sources - PAGE_SIZE),
    }
    app = create_app(
        store,
        "http://127.0.0.1:1",
        root / "browser-outputs",
        redis_url="redis://127.0.0.1:1/0",
        operation_mode="PERSONAL",
    )
    sock = bound_browser_socket()
    origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3)
    )
    thread = __import__("threading").Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True
    )
    api_jobs: list[dict[str, Any]] = []
    api_history: list[dict[str, Any]] = []
    api_sources: list[dict[str, Any]] = []
    api_graph: list[dict[str, Any]] = []
    api_failures: list[dict[str, Any]] = []
    legacy_application_pages: list[int] = []
    external_requests: list[str] = []
    page_errors: list[str] = []
    closing = False
    try:
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise AssertionError("Isolated browser API did not start")
            time.sleep(0.02)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1365, "height": 1000})

            def local_only(route):
                if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                    external_requests.append(route.request.url)
                    route.abort()
                else:
                    route.continue_()

            context.route("**/*", local_only)
            page = context.new_page()
            page.set_default_timeout(30000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))

            def record_api(response):
                if closing or page.is_closed() or context.is_closed():
                    return
                if response.request.method != "GET":
                    return
                parsed = urlsplit(response.url)
                if response.status >= 400 and parsed.path not in {"/readiness", "/health", "/healthz"}:
                    api_failures.append({"path": parsed.path, "status": response.status})
                if parsed.path.endswith("/source-relationship-graph"):
                    try:
                        payload = response.json()
                    except Exception:
                        payload = {}
                    nodes = payload.get("nodes") if isinstance(payload, dict) else None
                    edges = payload.get("edges") if isinstance(payload, dict) else None
                    api_graph.append({
                        "path": parsed.path,
                        "status": response.status,
                        "nodes": len(nodes) if isinstance(nodes, list) else -1,
                        "edges": len(edges) if isinstance(edges, list) else -1,
                        "truncated": (
                            payload.get("truncated") is True
                            if isinstance(payload, dict) else False
                        ),
                    })
                    return
                if parsed.path not in {"/jobs", "/applications", "/company-sources/view"}:
                    return
                query = dict(parse_qsl(parsed.query))
                try:
                    payload = response.json()
                except Exception:
                    if closing or page.is_closed() or context.is_closed():
                        return
                    raise
                if parsed.path == "/jobs":
                    rows = payload.get("jobs", [])
                    api_jobs.append({
                        "query": query,
                        "count": len(rows) if isinstance(rows, list) else -1,
                        "ids": [row.get("id") for row in rows if isinstance(row, dict)],
                        "has_more": payload.get("has_more"),
                        "next_cursor": payload.get("next_cursor"),
                    })
                elif parsed.path == "/applications":
                    if query.get("view") == "history":
                        rows = payload.get("applications", [])
                        api_history.append({
                            "query": query,
                            "count": len(rows) if isinstance(rows, list) else -1,
                            "ids": [row.get("id") for row in rows if isinstance(row, dict)],
                            "total_count": payload.get("total_count"),
                            "has_more": payload.get("has_more"),
                            "next_cursor": payload.get("next_cursor"),
                        })
                    else:
                        rows = payload.get("applications", [])
                        if isinstance(rows, list):
                            legacy_application_pages.append(len(rows))
                elif parsed.path == "/company-sources/view":
                    rows = payload.get("company_sources", [])
                    api_sources.append({
                        "query": query,
                        "count": len(rows) if isinstance(rows, list) else -1,
                        "ids": [row.get("id") for row in rows if isinstance(row, dict)],
                        "total_count": payload.get("total_count"),
                        "has_more": payload.get("has_more"),
                        "next_cursor": payload.get("next_cursor"),
                    })

            page.on("response", record_api)
            cdp = context.new_cdp_session(page)
            cdp.send("Performance.enable")
            cdp.send("HeapProfiler.enable")

            def heap_used_bytes() -> int:
                cdp.send("HeapProfiler.collectGarbage")
                metrics = {
                    item["name"]: item["value"]
                    for item in cdp.send("Performance.getMetrics")["metrics"]
                }
                return int(metrics.get("JSHeapUsedSize", 0))

            try:
                page.goto(origin, wait_until="domcontentloaded")
                page.locator("#active-profile").select_option("fixture")

                jobs_pagination = page.get_by_role("region", name="Jobs pagination")
                expect(jobs_pagination).to_contain_text(
                    f"Page 1 · showing {expected_jobs_page1} jobs"
                )
                job_cards = page.locator("button[data-job-id]")
                expect(job_cards).to_have_count(expected_jobs_page1)
                # Drop any pre-profile unscoped bootstrap reads and count only
                # profile-scoped pagination requests driven by the UI below.
                api_jobs.clear()
                api_history.clear()
                api_sources.clear()
                legacy_application_pages.clear()
                heap_before = heap_used_bytes()
                workspace_heap_samples: dict[str, list[int]] = {
                    "jobs": [heap_before],
                    "application_history": [],
                    "company_sources": [],
                }
                dom_job_rows = job_cards.count()
                if dom_job_rows > JOBS_UI_PAGE_SIZE:
                    raise AssertionError(
                        f"Jobs page rendered {dom_job_rows} rows, above {JOBS_UI_PAGE_SIZE}"
                    )

                for _cycle in range(profile.browser_cycles):
                    jobs_pagination.get_by_role("button", name="Next jobs", exact=True).click()
                    expect(jobs_pagination).to_contain_text(
                        f"Page 2 · showing {expected_jobs_page2} jobs"
                    )
                    jobs_pagination.get_by_role(
                        "button", name="Previous jobs", exact=True
                    ).click()
                    expect(jobs_pagination).to_contain_text(
                        f"Page 1 · showing {expected_jobs_page1} jobs"
                    )
                    workspace_heap_samples["jobs"].append(heap_used_bytes())

                page.locator("details.workspace-tools > summary").click()
                page.get_by_role("button", name="Pipeline", exact=True).click()
                history = page.get_by_role("region", name="Application history", exact=True)
                expect(history).to_contain_text(
                    f"Page 1 · showing {PAGE_SIZE} of {profile.applications} applications"
                )
                application_buttons = history.locator(
                    "button[aria-label^='Open application:']"
                )
                dom_application_rows = application_buttons.count()
                if dom_application_rows > PAGE_SIZE:
                    raise AssertionError(
                        f"Application history rendered {dom_application_rows} rows, "
                        f"above {PAGE_SIZE}"
                    )
                history_pagination = history.get_by_role(
                    "region", name="Application history pagination"
                )
                workspace_heap_samples["application_history"].append(heap_used_bytes())
                for _cycle in range(profile.browser_cycles):
                    history_pagination.get_by_role(
                        "button", name="Next applications", exact=True
                    ).click()
                    expect(history).to_contain_text(
                        f"Page 2 · showing {expected_page2['applications']} "
                        f"of {profile.applications} applications"
                    )
                    history_pagination.get_by_role(
                        "button", name="Previous applications", exact=True
                    ).click()
                    expect(history).to_contain_text(
                        f"Page 1 · showing {PAGE_SIZE} of {profile.applications} applications"
                    )
                    workspace_heap_samples["application_history"].append(heap_used_bytes())

                page.get_by_role("button", name="Sources", exact=True).click()
                health = page.get_by_role("region", name="Source health dashboard")
                expect(health).to_contain_text(
                    f"Company source tables show Page 1 ({PAGE_SIZE} of {profile.sources} total enrolled)."
                )
                sources_region = page.get_by_role("region", name="Companies / Sources")
                source_rows = sources_region.locator("[data-source-id]")
                dom_source_rows = source_rows.count()
                if dom_source_rows > PAGE_SIZE:
                    raise AssertionError(
                        f"Company sources rendered {dom_source_rows} rows, above {PAGE_SIZE}"
                    )
                health_pagination = health.get_by_role(
                    "region", name="Source health company pagination"
                )
                workspace_heap_samples["company_sources"].append(heap_used_bytes())
                for _cycle in range(profile.browser_cycles):
                    health_pagination.get_by_role("button", name="Next", exact=True).click()
                    expect(health).to_contain_text(
                        f"Company source tables show Page 2 ({expected_page2['sources']} "
                        f"of {profile.sources} total enrolled)."
                    )
                    health_pagination.get_by_role(
                        "button", name="Previous", exact=True
                    ).click()
                    expect(health).to_contain_text(
                        f"Company source tables show Page 1 ({PAGE_SIZE} of {profile.sources} total enrolled)."
                    )
                    workspace_heap_samples["company_sources"].append(heap_used_bytes())

                def validate_recorded_pages(
                    label: str,
                    records: Sequence[Mapping[str, Any]],
                    *,
                    expected_total: int | None,
                    page_size: int,
                    expected_page_rows: set[int],
                    expected_distinct_ids: int,
                    default_limit: bool = False,
                ) -> dict[str, Any]:
                    if not records:
                        raise AssertionError(f"{label} mounted UI made no page requests")
                    observed_ids: set[str] = set()
                    page_counts: set[int] = set()
                    for item in records:
                        query = item["query"]
                        if query.get("profile_id") != "fixture":
                            raise AssertionError(f"{label} request was not profile-scoped: {query}")
                        limit_value = query.get("limit")
                        if default_limit and limit_value is None:
                            request_limit = page_size
                        else:
                            if limit_value != str(page_size):
                                raise AssertionError(
                                    f"{label} request limit was {limit_value!r}, expected {page_size}"
                                )
                            request_limit = page_size
                        count = item["count"]
                        if count < 0 or count > request_limit:
                            raise AssertionError(
                                f"{label} response had {count} rows, above {request_limit}"
                            )
                        page_counts.add(count)
                        if expected_total is not None and item["total_count"] != expected_total:
                            raise AssertionError(
                                f"{label} total_count was {item['total_count']!r}, "
                                f"expected {expected_total}"
                            )
                        for row_id in item["ids"]:
                            if not isinstance(row_id, str) or not row_id:
                                raise AssertionError(f"{label} response row missing id")
                            observed_ids.add(row_id)
                    if page_counts != expected_page_rows:
                        raise AssertionError(
                            f"{label} observed page row counts {sorted(page_counts)}, "
                            f"expected {sorted(expected_page_rows)}"
                        )
                    if len(observed_ids) != expected_distinct_ids:
                        raise AssertionError(
                            f"{label} observed {len(observed_ids)} distinct ids across two pages, "
                            f"expected {expected_distinct_ids}"
                        )
                    return {
                        "requests": len(records),
                        "page_row_counts": sorted(page_counts),
                        "distinct_ids": len(observed_ids),
                    }

                jobs_observation = validate_recorded_pages(
                    "Jobs",
                    api_jobs,
                    expected_total=None,
                    page_size=JOBS_UI_PAGE_SIZE,
                    expected_page_rows={expected_jobs_page1, expected_jobs_page2},
                    expected_distinct_ids=expected_jobs_page1 + expected_jobs_page2,
                    default_limit=True,
                )
                history_observation = validate_recorded_pages(
                    "Application history",
                    api_history,
                    expected_total=profile.applications,
                    page_size=PAGE_SIZE,
                    expected_page_rows={PAGE_SIZE, expected_page2["applications"]},
                    expected_distinct_ids=PAGE_SIZE + expected_page2["applications"],
                )
                sources_observation = validate_recorded_pages(
                    "Company sources",
                    api_sources,
                    expected_total=profile.sources,
                    page_size=PAGE_SIZE,
                    expected_page_rows={PAGE_SIZE, expected_page2["sources"]},
                    expected_distinct_ids=PAGE_SIZE + expected_page2["sources"],
                )
                if any(count > LEGACY_APPLICATION_LIMIT for count in legacy_application_pages):
                    raise AssertionError(
                        f"legacy /applications response exceeded {LEGACY_APPLICATION_LIMIT} rows"
                    )
                if api_failures:
                    raise AssertionError(f"Mounted UI API requests failed: {api_failures}")
                if not api_graph:
                    raise AssertionError("Mounted Sources UI made no relationship graph request")
                for item in api_graph:
                    if item["status"] != 200:
                        raise AssertionError(
                            f"Source relationship graph returned {item['status']}"
                        )
                    if (item["nodes"] < 0 or item["nodes"] > MAX_GRAPH_NODES + 1
                            or item["edges"] < 0 or item["edges"] > MAX_GRAPH_EDGES + 1):
                        raise AssertionError(
                            "Mounted Source relationship graph exceeded bounded sentinels: "
                            f"{item}"
                        )
                if profile.name == "higher" and not any(
                    item["truncated"] for item in api_graph
                ):
                    raise AssertionError(
                        "Higher-profile mounted source relationship graph was not marked truncated"
                    )
                expected_workspace_samples = 1 + profile.browser_cycles
                workspace_spreads: dict[str, int] = {}
                for workspace, samples in workspace_heap_samples.items():
                    if len(samples) != expected_workspace_samples:
                        raise AssertionError(
                            f"Expected {expected_workspace_samples} heap samples for "
                            f"{workspace}, got {len(samples)}"
                        )
                    workspace_spreads[workspace] = assert_retained_heap_spread(
                        samples, label=f"{workspace} pagination cycles"
                    )
                session_heap_samples: list[int] = []
                for workspace in ("jobs", "application_history", "company_sources"):
                    session_heap_samples.extend(workspace_heap_samples[workspace])
                session_spread = assert_retained_heap_spread(
                    session_heap_samples,
                    label="session workspace switches",
                    limit=MAX_SESSION_HEAP_SPREAD_BYTES,
                )

                page.evaluate(
                    f"() => {{ window.__mjobsVolumeForcedHeap = "
                    f"new Array({FORCED_CONTROL_ENTRIES}).fill(1); }}"
                )
                forced_heap = heap_used_bytes()
                last_heap_sample = workspace_heap_samples["company_sources"][-1]
                forced_growth = forced_heap - last_heap_sample
                if forced_growth <= MAX_RETAINED_HEAP_SPREAD_BYTES:
                    raise AssertionError(
                        f"Forced allocation grew heap by {forced_growth} bytes, "
                        f"not above {MAX_RETAINED_HEAP_SPREAD_BYTES}"
                    )
                try:
                    assert_retained_heap_spread(
                        [last_heap_sample, forced_heap], label="forced allocation"
                    )
                except AssertionError as error:
                    if "forced allocation retained JS heap spread" not in str(error):
                        raise
                else:
                    raise AssertionError("Forced allocation was not rejected by heap bound")
                page.evaluate("() => { delete window.__mjobsVolumeForcedHeap; }")

                if page_errors:
                    raise AssertionError(f"Browser page errors: {page_errors}")
                if external_requests:
                    raise AssertionError(
                        f"External browser requests were blocked: {external_requests}"
                    )
                return {
                    "status": "PASS",
                    "synthetic_volume": {
                        "postings": profile.postings,
                        "jobs": profile.jobs,
                        "applications": profile.applications,
                        "sources": profile.sources,
                        "companies": profile.companies,
                    },
                    "page_size": PAGE_SIZE,
                    "jobs_ui_page_size": JOBS_UI_PAGE_SIZE,
                    "dom_rows": {
                        "jobs": dom_job_rows,
                        "applications": dom_application_rows,
                        "sources": dom_source_rows,
                    },
                    "api_pages": {
                        "jobs": jobs_observation,
                        "application_history": history_observation,
                        "company_sources": sources_observation,
                        "legacy_application_page_rows": legacy_application_pages,
                    },
                    "source_relationship_graph": api_graph[-1],
                    "api_failures": api_failures,
                    "heap": {
                        "before_bytes": heap_before,
                        "workspace_samples_bytes": workspace_heap_samples,
                        "workspace_spreads_bytes": workspace_spreads,
                        "workspace_spread_limit_bytes": MAX_RETAINED_HEAP_SPREAD_BYTES,
                        "session_samples_bytes": session_heap_samples,
                        "session_spread_bytes": session_spread,
                        "session_limit_bytes": MAX_SESSION_HEAP_SPREAD_BYTES,
                        "forced_heap_bytes": forced_heap,
                        "forced_growth_bytes": forced_growth,
                        "forced_growth_rejected": True,
                    },
                }
            finally:
                closing = True
                page.remove_listener("response", record_api)
                context.close()
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        if thread.is_alive():
            raise AssertionError("Isolated browser API did not stop")


def run_harness(profile_name: str, phase: str) -> dict[str, Any]:
    web_dist_present = (ROOT / "apps/web/dist/index.html").is_file()
    postgres_url = (os.environ.get(POSTGRES_URL_ENV) or "").strip() or None
    preflight = evaluate_preflight(
        profile_name,
        os.environ,
        free_memory_bytes=available_host_memory_bytes(),
        web_dist_present=web_dist_present,
        phase=phase,
    )
    if not preflight["allowed"]:
        return {
            "status": "NOT_RUN",
            "profile": profile_name,
            "phase": phase,
            "preflight": preflight,
        }
    started = time.perf_counter()
    observations: dict[str, Any] = {
        "requirement": "MJ-REQ-231",
        "issue": 232,
        "profile": profile_name,
        "phase": phase,
        "database": preflight.get("database"),
        "preflight": preflight,
    }
    with prepared_volume_store(
        profile_name, postgres_url=postgres_url
    ) as (store, root, seed_observation):
        observations["seed"] = seed_observation
        observations["sql_dialect"] = store.engine.dialect.name
        if phase in {"api", "both"}:
            observations["api"] = run_api_checks(store, root, profile_name)
        if phase in {"browser", "both"}:
            observations["browser"] = run_browser_checks(store, root, profile_name)
    observations["status"] = "PASS"
    observations["duration_s"] = round(time.perf_counter() - started, 4)
    return observations


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bounded synthetic volume harness for MJ-REQ-231 (#232)."
    )
    parser.add_argument(
        "--profile",
        choices=sorted(PROFILES),
        default=os.environ.get(PROFILE_ENV, "higher"),
        help="Synthetic volume profile (default: higher).",
    )
    parser.add_argument(
        "--phase",
        choices=("api", "browser", "both"),
        default="both",
        help="Which bounded verification phase to run (default: both).",
    )
    args = parser.parse_args(argv)
    try:
        result = run_harness(args.profile, args.phase)
    except Exception as error:  # pragma: no cover - exercised only on real failures
        import traceback

        traceback.print_exc(file=sys.stderr)
        print(
            RESULT_PREFIX
            + json.dumps(
                {
                    "status": "FAIL",
                    "profile": args.profile,
                    "phase": args.phase,
                    "error": f"{type(error).__name__}: {error}",
                },
                sort_keys=True,
            )
        )
        return 1
    print(RESULT_PREFIX + json.dumps(result, sort_keys=True))
    return 0 if result.get("status") == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
