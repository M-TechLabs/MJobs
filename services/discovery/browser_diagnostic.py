"""Bounded read-only diagnostic reruns for configured BrowserCollection DISCOVER."""
from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256
from hmac import compare_digest
import json
import re
import time

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from packages.domain.operation_errors import (
    OPERATION_ERROR_CATEGORIES,
    operation_error_category,
    source_collection_error_category,
)
from packages.domain.operation_types import validate_operation_type
from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.agents.acceptance import (
    CollectionContract,
    CollectionValidation,
    validate_collection_output,
)
from services.agents.registry import AgentToolError, PageBudget
from services.discovery.sources.browser import BrowserCollection
from services.discovery.sources.collect import (
    SourceCollectionContractError,
    _approved_source_capabilities,
)
from services.discovery.sources.contract import QuarantinedSearchBatch
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import (
    DEFAULT_SOURCE_ADAPTER_REGISTRY,
    SourceAdapterRegistry,
    source_adapter,
)

KIND = "BROWSER_COLLECTION_DIAGNOSTIC"
ADMISSION_BINDING_VERSION = 1
DIAGNOSTIC_SCHEMA_VERSION = 1

AUDIT_QUEUED = "BROWSER_COLLECTION_DIAGNOSTIC_QUEUED"
AUDIT_REFUSED = "BROWSER_COLLECTION_DIAGNOSTIC_REFUSED"
AUDIT_RECORDED = "BROWSER_COLLECTION_DIAGNOSTIC_RECORDED"

TERMINAL_OPERATION_STATES = frozenset({
    "COMPLETED",
    "BLOCKED",
    "CANCELLED",
    "DEAD_LETTERED",
    "DISCARDED",
    "FAILED",
})

_SOURCE_BINDING_FIELDS = (
    "id",
    "provider",
    "tenant",
    "strategy",
    "capabilities",
    "request_timeout",
    "rate_limit",
    "concurrency",
)
_CONTRACT_KEYS = frozenset({
    "expected_count",
    "tail_key",
    "expected_tail",
    "required_item_fields",
})
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_SAFE_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_VALIDATION_CODES = frozenset({
    "OUTPUT_VALID",
    "OUTPUT_EMPTY",
    "COUNT_MISMATCH",
    "COUNT_UNKNOWN",
    "TAIL_MISMATCH",
    "STRUCTURE_INVALID",
})
_PUBLIC_STOP_REASONS = frozenset({
    "SUCCESS_ARTIFACT_VERIFIED",
    "OUTPUT_EMPTY",
    "COUNT_MISMATCH",
    "COUNT_UNKNOWN",
    "TAIL_MISMATCH",
    "STRUCTURE_INVALID",
    "PAGE_BUDGET_EXHAUSTED",
    "SOURCE_CHANGED",
    "SOURCE_BLOCKED",
    "SOURCE_DISABLED",
    "SOURCE_UNAVAILABLE",
    "SOURCE_PAYLOAD_INVALID",
    "SOURCE_PAYLOAD_LIMIT",
    "SOURCE_NO_VALID_JOBS",
    "SOURCE_INVALID_JOB",
    "SOURCE_DUPLICATE_JOB_ID",
    "AUTH_REQUIRED",
    "NETWORK_ERROR",
    "RATE_LIMITED",
    "OPERATION_TIMEOUT",
    "OPERATION_CONTROL_UNAVAILABLE",
    "CANCEL_REQUESTED",
    "BROWSER_RUNTIME_UNAVAILABLE",
    "BROWSER_PAGE_UNAVAILABLE",
    "BROWSER_PAGE_TOO_LARGE",
    "BROWSER_ARTIFACT_TOO_LARGE",
    "BROWSER_ITEM_LIMIT",
    "BROWSER_COLLECTION_FAILED",
    "BROWSER_COLLECTION_DISABLED",
    "BROWSER_CONFIGURATION_INVALID",
    "BROWSER_ORIGIN_INVALID",
    "BROWSER_DIAGNOSTIC_BINDING_INVALID",
    "BROWSER_DIAGNOSTIC_PARENT_NOT_FOUND",
    "BROWSER_DIAGNOSTIC_PARENT_INVALID",
    "BROWSER_DIAGNOSTIC_PARENT_NOT_TERMINAL",
    "BROWSER_DIAGNOSTIC_LEGACY_PARENT_UNSUPPORTED",
    "BROWSER_DIAGNOSTIC_PROFILE_CHANGED",
    "BROWSER_DIAGNOSTIC_SOURCE_DISABLED",
    "BROWSER_DIAGNOSTIC_SOURCE_CHANGED",
    "BROWSER_DIAGNOSTIC_SCOPE_CHANGED",
    "BROWSER_DIAGNOSTIC_CONFIG_CHANGED",
    "BROWSER_DIAGNOSTIC_ADAPTER_REQUIRED",
    "COMPLETED",
    "BLOCKED",
    "CANCELLED",
    "DEAD_LETTERED",
})
_MAX_DIAGNOSTIC_MS = 660_000


class BrowserDiagnosticError(ValueError):
    """Fail-closed diagnostic admission, revalidation, or read error."""

    def __init__(self, code: str, status_code: int = 409):
        self.code = code
        self.status_code = status_code
        super().__init__(code)


def _canonical_digest(value: object) -> str:
    encoded = json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def _insert_audit_once(connection, *, audit_id: str, entity_id: str, action: str, payload: dict) -> None:
    values = {
        "id": audit_id,
        "entity_id": entity_id,
        "action": action,
        "payload": payload,
        "timestamp": now(),
    }
    dialect = connection.dialect.name
    if dialect == "sqlite":
        statement = sqlite_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id],
        )
    elif dialect == "postgresql":
        statement = postgres_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id],
        )
    else:
        if connection.execute(select(m.audit.c.id).where(m.audit.c.id == audit_id)).first() is not None:
            return
        statement = m.audit.insert().values(**values)
    connection.execute(statement)


def _normalize_collection_controls(max_pages: object, collection_contract: object) -> dict:
    if type(max_pages) is not int or not 1 <= max_pages <= 100:
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_CONTROLS_INVALID", 422)
    if not isinstance(collection_contract, Mapping):
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_CONTROLS_INVALID", 422)
    if set(collection_contract) - _CONTRACT_KEYS:
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_CONTROLS_INVALID", 422)
    fields = collection_contract.get("required_item_fields", [])
    if not isinstance(fields, list) or any(not isinstance(item, str) or not item for item in fields):
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_CONTROLS_INVALID", 422)
    expected_count = collection_contract.get("expected_count")
    tail_key = collection_contract.get("tail_key")
    expected_tail = collection_contract.get("expected_tail")
    if expected_count is not None and (type(expected_count) is not int or expected_count < 0):
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_CONTROLS_INVALID", 422)
    if tail_key is not None and (not isinstance(tail_key, str) or not tail_key):
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_CONTROLS_INVALID", 422)
    if expected_tail is not None and (tail_key is None or type(expected_tail) not in (str, int)):
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_CONTROLS_INVALID", 422)
    return {
        "max_pages": max_pages,
        "collection_contract": {
            "expected_count": expected_count,
            "tail_key": tail_key,
            "expected_tail": expected_tail,
            "required_item_fields": list(fields),
        },
    }


def _build_collection_contract(raw_contract: Mapping) -> CollectionContract:
    fields = raw_contract.get("required_item_fields", [])
    has_explicit_anchor = (
        raw_contract.get("expected_count") is not None
        or raw_contract.get("expected_tail") is not None
    )
    try:
        return CollectionContract(
            items_key="items",
            count_key=None if has_explicit_anchor else "count",
            expected_count=raw_contract.get("expected_count"),
            tail_key=raw_contract.get("tail_key"),
            expected_tail=raw_contract.get("expected_tail"),
            required_item_fields=tuple(fields),
        )
    except (TypeError, ValueError) as exc:
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_CONTROLS_INVALID", 422) from exc


def _saved_search_scope_snapshot(search_profile: Mapping | None) -> dict | None:
    if search_profile is None:
        return None
    return {
        "id": search_profile["id"],
        "profile_id": search_profile["profile_id"],
        "source_ids": list(search_profile.get("source_ids") or []),
        "criteria": search_profile["criteria"],
        "updated_at": search_profile["updated_at"],
    }


def _db_scope_digest(
    *,
    profile_id: str,
    profile_version: str,
    source: Mapping,
    max_pages: int,
    collection_contract: Mapping,
    search_profile: Mapping | None,
) -> str:
    controls = _normalize_collection_controls(max_pages, collection_contract)
    snapshot = {
        "version": ADMISSION_BINDING_VERSION,
        "profile_id": profile_id,
        "profile_version": profile_version,
        "source": {key: source[key] for key in _SOURCE_BINDING_FIELDS},
        "collection_controls": controls,
        "saved_search": _saved_search_scope_snapshot(search_profile),
    }
    return _canonical_digest(snapshot)


def _full_admission_digest(db_scope_digest: str, configured_origin: str) -> str:
    return _canonical_digest({
        "version": ADMISSION_BINDING_VERSION,
        "db_scope_digest": db_scope_digest,
        "configured_origin": configured_origin,
    })


def _parse_binding(binding: object) -> tuple[str, str] | None:
    if not isinstance(binding, Mapping):
        return None
    if set(binding) != {"version", "digest", "db_scope_digest"}:
        return None
    if type(binding.get("version")) is not int or binding["version"] != ADMISSION_BINDING_VERSION:
        return None
    digest = binding.get("digest")
    db_digest = binding.get("db_scope_digest")
    if (
        not isinstance(digest, str)
        or not _HEX64.fullmatch(digest)
        or not isinstance(db_digest, str)
        or not _HEX64.fullmatch(db_digest)
    ):
        return None
    return digest, db_digest


def browser_diagnostic_parent_hint(operation: Mapping, *, profile_id: str) -> bool:
    """Return a UI hint for a profile-owned, attempted terminal bound DISCOVER.

    This intentionally validates only saved operation shape. Admission always
    rechecks current profile/source state in ``queue_browser_collection_diagnostic``.
    """
    params = operation.get("params")
    return bool(
        operation.get("kind") == "DISCOVER"
        and operation.get("entity_id") == profile_id
        and operation.get("state") in TERMINAL_OPERATION_STATES
        and operation.get("next_attempt_at") is None
        and operation.get("lease_expires_at") is None
        and type(operation.get("attempt_count")) is int
        and operation.get("attempt_count", 0) >= 1
        and isinstance(params, Mapping)
        and isinstance(params.get("source_id"), str)
        and bool(params.get("source_id"))
        and type(params.get("max_pages")) is int
        and 1 <= params.get("max_pages", 0) <= 100
        and _parse_binding(params.get("browser_admission_binding")) is not None
    )


def validate_saved_search_for_source(
    connection,
    *,
    profile_id: str,
    source_id: str,
    search_profile_id: object,
) -> dict:
    """Load and validate an enabled saved search belonging to this profile and source."""
    if not isinstance(search_profile_id, str) or not search_profile_id:
        raise BrowserDiagnosticError("DISCOVER_SEARCH_PROFILE_ID_INVALID", 422)
    deleted = connection.execute(
        select(m.audit.c.id).where(
            m.audit.c.entity_id == search_profile_id,
            m.audit.c.action == "SEARCH_PROFILE_DELETION_REQUESTED",
        ).limit(1)
    ).first()
    if deleted is not None:
        raise BrowserDiagnosticError("SAVED_SEARCH_DELETED", 409)
    row = connection.execute(
        select(m.search_profiles).where(m.search_profiles.c.id == search_profile_id)
    ).mappings().one_or_none()
    if row is None:
        raise BrowserDiagnosticError("SEARCH_PROFILE_NOT_FOUND", 404)
    if row["profile_id"] != profile_id:
        raise BrowserDiagnosticError("DISCOVER_SEARCH_PROFILE_PROFILE_MISMATCH", 409)
    if row["enabled"] is not True:
        raise BrowserDiagnosticError("DISCOVER_SEARCH_PROFILE_DISABLED", 409)
    source_ids = row["source_ids"] or []
    if source_ids and source_id not in source_ids:
        raise BrowserDiagnosticError("DISCOVER_SEARCH_PROFILE_SOURCE_MISMATCH", 409)
    return dict(row)


def bind_browser_collection_admission(
    *,
    profile: Mapping,
    source: Mapping,
    max_pages: int,
    collection_contract: Mapping,
    search_profile: Mapping | None,
    source_registry: SourceAdapterRegistry,
) -> dict | None:
    """Compute an immutable admission binding when DISCOVER targets a BrowserCollection."""
    if source.get("strategy") != "BROWSER":
        return None
    try:
        adapter = source_adapter(dict(source), registry=source_registry)
    except SourceError as exc:
        raise BrowserDiagnosticError(exc.code, 409) from None
    if not isinstance(adapter, BrowserCollection):
        return None
    if source.get("enabled") is not True:
        raise BrowserDiagnosticError("SOURCE_DISABLED", 409)
    try:
        _approved_source_capabilities(source, adapter)
    except SourceError as exc:
        raise BrowserDiagnosticError(exc.code, 409) from None
    db_digest = _db_scope_digest(
        profile_id=profile["id"],
        profile_version=profile["version"],
        source=source,
        max_pages=max_pages,
        collection_contract=collection_contract,
        search_profile=search_profile,
    )
    full_digest = _full_admission_digest(db_digest, adapter.origin)
    return {
        "version": ADMISSION_BINDING_VERSION,
        "digest": full_digest,
        "db_scope_digest": db_digest,
    }


def _revalidate_source_and_scope(
    connection,
    *,
    profile_id: str,
    profile_version: object,
    source_id: object,
    max_pages: object,
    collection_contract: object,
    search_profile_id: object,
    has_search_profile: bool,
    expected_db_digest: str,
    expected_full_digest: str | None = None,
    source_registry: SourceAdapterRegistry | None = None,
    check=None,
) -> tuple[dict, BrowserCollection | None]:
    if not isinstance(profile_version, str) or not profile_version:
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_PROFILE_CHANGED", 409)
    profile = connection.execute(
        select(m.profiles.c.id, m.profiles.c.version).where(m.profiles.c.id == profile_id)
    ).mappings().one_or_none()
    if profile is None or profile["version"] != profile_version:
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_PROFILE_CHANGED", 409)

    if not isinstance(source_id, str) or not source_id:
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_SOURCE_CHANGED", 409)
    source = connection.execute(
        select(m.job_sources).where(m.job_sources.c.id == source_id)
    ).mappings().one_or_none()
    if source is None:
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_SOURCE_CHANGED", 409)
    if source["enabled"] is not True:
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_SOURCE_DISABLED", 409)
    if source["strategy"] != "BROWSER":
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_SOURCE_CHANGED", 409)

    search_profile = None
    if has_search_profile:
        try:
            search_profile = validate_saved_search_for_source(
                connection,
                profile_id=profile_id,
                source_id=source_id,
                search_profile_id=search_profile_id,
            )
        except BrowserDiagnosticError:
            raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_SCOPE_CHANGED", 409) from None

    actual_db_digest = _db_scope_digest(
        profile_id=profile_id,
        profile_version=profile_version,
        source=source,
        max_pages=max_pages,
        collection_contract=collection_contract,
        search_profile=search_profile,
    )
    if not compare_digest(actual_db_digest, expected_db_digest):
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_CONFIG_CHANGED", 409)

    adapter = None
    if source_registry is not None:
        try:
            adapter = source_adapter(dict(source), check=check, registry=source_registry)
        except SourceError as exc:
            raise BrowserDiagnosticError(exc.code, 409) from None
        if not isinstance(adapter, BrowserCollection):
            raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_ADAPTER_REQUIRED", 409)
        try:
            _approved_source_capabilities(source, adapter)
        except SourceError as exc:
            raise BrowserDiagnosticError(exc.code, 409) from None
        if expected_full_digest is not None:
            actual_full_digest = _full_admission_digest(actual_db_digest, adapter.origin)
            if not compare_digest(actual_full_digest, expected_full_digest):
                raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_CONFIG_CHANGED", 409)

    return dict(source), adapter


def revalidate_browser_discovery_admission(
    store,
    operation: Mapping,
    *,
    source_registry: SourceAdapterRegistry,
    check=None,
) -> None:
    """Revalidate a bounded BrowserCollection DISCOVER admission when bound."""
    params = operation.get("params")
    if not isinstance(params, Mapping) or not params.get("source_id"):
        return
    if "browser_admission_binding" not in params:
        return
    source_id = params["source_id"]
    binding = params["browser_admission_binding"]

    with store.engine.connect() as connection:
        source = connection.execute(
            select(m.job_sources).where(m.job_sources.c.id == source_id)
        ).mappings().one_or_none()
        if source is None or source["strategy"] != "BROWSER":
            if binding is not None:
                raise BrowserDiagnosticError("SOURCE_CHANGED", 409)
            return
        try:
            adapter = source_adapter(dict(source), check=check, registry=source_registry)
        except SourceError as exc:
            if binding is not None:
                raise BrowserDiagnosticError(exc.code, 409) from None
            raise
        if not isinstance(adapter, BrowserCollection):
            if binding is not None:
                raise BrowserDiagnosticError("SOURCE_CHANGED", 409)
            return

        parsed = _parse_binding(binding)
        if parsed is None:
            raise BrowserDiagnosticError("BROWSER_COLLECTION_ADMISSION_INVALID", 409)
        expected_full_digest, expected_db_digest = parsed
        profile_ids = params.get("profile_ids") or [operation["entity_id"]]
        primary = profile_ids[0] if isinstance(profile_ids, list) and profile_ids else operation["entity_id"]
        _revalidate_source_and_scope(
            connection,
            profile_id=primary,
            profile_version=params.get("profile_version"),
            source_id=source_id,
            max_pages=params.get("max_pages"),
            collection_contract=params.get("collection_contract"),
            search_profile_id=params.get("search_profile_id"),
            has_search_profile="search_profile_id" in params,
            expected_db_digest=expected_db_digest,
            expected_full_digest=expected_full_digest,
            source_registry=source_registry,
            check=check,
        )


def _validate_parent_for_diagnostic(
    connection,
    *,
    profile_id: str,
    parent_operation_id: str,
    attempt: int | None = None,
    lock: bool = False,
) -> tuple[dict, str, str]:
    query = select(m.operations).where(m.operations.c.id == parent_operation_id)
    if lock:
        query = query.with_for_update()
    parent = connection.execute(query).mappings().one_or_none()
    if parent is None or parent["entity_id"] != profile_id:
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_PARENT_NOT_FOUND", 404)
    if parent["kind"] != "DISCOVER":
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_PARENT_INVALID", 409)
    if (
        parent["state"] not in TERMINAL_OPERATION_STATES
        or parent["next_attempt_at"] is not None
        or parent["lease_expires_at"] is not None
        or type(parent["attempt_count"]) is not int
        or parent["attempt_count"] < 1
    ):
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_PARENT_NOT_TERMINAL", 409)
    if attempt is not None and attempt != parent["attempt_count"]:
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_PARENT_ATTEMPT_MISMATCH", 409)

    params = parent["params"]
    if not isinstance(params, Mapping) or not params.get("source_id"):
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_LEGACY_PARENT_UNSUPPORTED", 409)
    if "browser_admission_binding" not in params:
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_LEGACY_PARENT_UNSUPPORTED", 409)
    parsed = _parse_binding(params.get("browser_admission_binding"))
    if parsed is None:
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_BINDING_INVALID", 409)
    return dict(parent), parsed[0], parsed[1]


def _canonical_diagnostic_child_id(profile_id: str, parent_operation_id: str) -> str:
    """Return the sole durable diagnostic child identity for this parent."""
    task_key = identity("browser-diagnostic-v1", profile_id, parent_operation_id)
    return identity("operation-task", KIND, task_key)


def queue_browser_collection_diagnostic(
    store,
    *,
    profile_id: str,
    parent_operation_id: str,
    request_id: str | None = None,
    max_pages: int | None = None,
    attempt: int | None = None,
    source_registry: SourceAdapterRegistry = DEFAULT_SOURCE_ADAPTER_REGISTRY,
) -> dict:
    """Validate parent & live config, then enqueue one deduped diagnostic child."""
    validate_operation_type(KIND)
    if request_id is not None and (
        not isinstance(request_id, str)
        or not request_id
        or len(request_id) > 64
        or request_id != request_id.strip()
        or re.search(r"[\x00-\x1f\x7f]", request_id)
    ):
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_REQUEST_INVALID", 422)
    if max_pages is not None and (type(max_pages) is not int or not 1 <= max_pages <= 100):
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_CONTROLS_INVALID", 422)
    if attempt is not None and (type(attempt) is not int or attempt < 1):
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_PARENT_ATTEMPT_MISMATCH", 422)

    from workers.dispatch import enqueue_operation

    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        profile_query = select(m.profiles.c.id, m.profiles.c.version).where(m.profiles.c.id == profile_id)
        if connection.dialect.name == "postgresql":
            profile_query = profile_query.with_for_update()
        profile = connection.execute(profile_query).mappings().one_or_none()
        if profile is None:
            raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_PROFILE_NOT_FOUND", 404)

        parent, full_digest, db_digest = _validate_parent_for_diagnostic(
            connection,
            profile_id=profile_id,
            parent_operation_id=parent_operation_id,
            attempt=attempt,
            lock=connection.dialect.name == "postgresql",
        )
        parent_params = parent["params"]
        parent_max_pages = parent_params.get("max_pages")
        if type(parent_max_pages) is not int or not 1 <= parent_max_pages <= 100:
            raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_BINDING_INVALID", 409)

        _revalidate_source_and_scope(
            connection,
            profile_id=profile_id,
            profile_version=parent_params.get("profile_version"),
            source_id=parent_params.get("source_id"),
            max_pages=parent_max_pages,
            collection_contract=parent_params.get("collection_contract"),
            search_profile_id=parent_params.get("search_profile_id"),
            has_search_profile="search_profile_id" in parent_params,
            expected_db_digest=db_digest,
            expected_full_digest=full_digest,
            source_registry=source_registry,
        )

        diag_max_pages = parent_max_pages if max_pages is None else max_pages
        if diag_max_pages > parent_max_pages:
            raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_BUDGET_EXCEEDS_PARENT", 422)

        task_key = identity("browser-diagnostic-v1", profile_id, parent_operation_id)
        operation_id = _canonical_diagnostic_child_id(profile_id, parent_operation_id)
        child_params = {
            "parent_operation_id": parent_operation_id,
            "parent_attempt_count": parent["attempt_count"],
            "source_id": parent_params["source_id"],
            "profile_version": profile["version"],
            "max_pages": diag_max_pages,
            "parent_max_pages": parent_max_pages,
            "collection_contract": parent_params["collection_contract"],
            "admission_digest": full_digest,
            "db_scope_digest": db_digest,
            "request_id": request_id,
            **({"search_profile_id": parent_params["search_profile_id"]} if "search_profile_id" in parent_params else {}),
        }

        existing = connection.execute(
            select(m.operations).where(m.operations.c.id == operation_id).with_for_update()
        ).mappings().one_or_none()
        if existing is not None:
            existing_params = existing["params"] if isinstance(existing["params"], Mapping) else {}
            if (
                existing["kind"] != KIND
                or existing["entity_id"] != profile_id
                or existing_params != child_params
            ):
                raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_REQUEST_CONFLICT", 409)
            return {
                "operation_id": existing["id"],
                "parent_operation_id": parent_operation_id,
                "parent_attempt_count": parent["attempt_count"],
                "profile_id": profile_id,
                "source_id": parent_params["source_id"],
                "state": existing["state"],
                "max_pages": diag_max_pages,
                "deduplicated": True,
            }

        created_id = enqueue_operation(
            store,
            KIND,
            profile_id,
            child_params,
            connection=connection,
            task_key=task_key,
        )
        _insert_audit_once(
            connection,
            audit_id=identity("browser-diagnostic-queued-v1", created_id),
            entity_id=created_id,
            action=AUDIT_QUEUED,
            payload={
                "schema_version": DIAGNOSTIC_SCHEMA_VERSION,
                "diagnostic_operation_id": created_id,
                "parent_operation_id": parent_operation_id,
                "parent_attempt_count": parent["attempt_count"],
                "profile_id": profile_id,
                "profile_version": profile["version"],
                "source_id": parent_params["source_id"],
                "max_pages": diag_max_pages,
                "admission_digest": full_digest,
            },
        )
        return {
            "operation_id": created_id,
            "parent_operation_id": parent_operation_id,
            "parent_attempt_count": parent["attempt_count"],
            "profile_id": profile_id,
            "source_id": parent_params["source_id"],
            "state": "QUEUED",
            "max_pages": diag_max_pages,
            "deduplicated": False,
        }


def validate_diagnostic_child_claim(connection, row: Mapping) -> str | None:
    """Revalidate bound parent, source, profile, and scope at child claim."""
    params = row.get("params")
    if not isinstance(params, Mapping):
        return "BROWSER_DIAGNOSTIC_BINDING_INVALID"
    parent_operation_id = params.get("parent_operation_id")
    parent_attempt = params.get("parent_attempt_count")
    max_pages = params.get("max_pages")
    parent_max_pages = params.get("parent_max_pages")
    admission_digest = params.get("admission_digest")
    db_scope_digest = params.get("db_scope_digest")
    if (
        not isinstance(parent_operation_id, str)
        or not parent_operation_id
        or type(parent_attempt) is not int
        or parent_attempt < 1
        or type(max_pages) is not int
        or type(parent_max_pages) is not int
        or not 1 <= max_pages <= parent_max_pages <= 100
        or not isinstance(admission_digest, str)
        or not _HEX64.fullmatch(admission_digest)
        or not isinstance(db_scope_digest, str)
        or not _HEX64.fullmatch(db_scope_digest)
    ):
        return "BROWSER_DIAGNOSTIC_BINDING_INVALID"

    try:
        parent, parent_full_digest, parent_db_digest = _validate_parent_for_diagnostic(
            connection,
            profile_id=row["entity_id"],
            parent_operation_id=parent_operation_id,
            attempt=parent_attempt,
            lock=False,
        )
        parent_params = parent["params"]
        if row.get("id") != _canonical_diagnostic_child_id(row.get("entity_id"), parent_operation_id):
            return "BROWSER_DIAGNOSTIC_BINDING_INVALID"
        if (
            not compare_digest(parent_full_digest, admission_digest)
            or not compare_digest(parent_db_digest, db_scope_digest)
            or parent_params.get("source_id") != params.get("source_id")
            or parent_params.get("profile_version") != params.get("profile_version")
            or parent_params.get("max_pages") != parent_max_pages
            or parent_params.get("collection_contract") != params.get("collection_contract")
            or ("search_profile_id" in parent_params) != ("search_profile_id" in params)
            or parent_params.get("search_profile_id") != params.get("search_profile_id")
        ):
            return "BROWSER_DIAGNOSTIC_BINDING_INVALID"
        _revalidate_source_and_scope(
            connection,
            profile_id=row["entity_id"],
            profile_version=params.get("profile_version"),
            source_id=params.get("source_id"),
            max_pages=parent_max_pages,
            collection_contract=params.get("collection_contract"),
            search_profile_id=params.get("search_profile_id"),
            has_search_profile="search_profile_id" in params,
            expected_db_digest=db_scope_digest,
        )
    except BrowserDiagnosticError as exc:
        return exc.code
    return None


def _public_diagnostic_source_code(failure: SourceError) -> str:
    category = source_collection_error_category(failure.code)
    if category in {"AUTH_REQUIRED", "SOURCE_BLOCKED", "SOURCE_CHANGED", "RATE_LIMITED"}:
        return category
    if failure.code in _PUBLIC_STOP_REASONS:
        return failure.code
    if category == "NETWORK_ERROR":
        return "NETWORK_ERROR"
    return "BROWSER_COLLECTION_FAILED"


def run_browser_collection_diagnostic(
    store,
    operation: Mapping,
    *,
    check,
    source_registry: SourceAdapterRegistry,
) -> dict:
    """Execute one bounded, read-only BrowserCollection diagnostic without persistence side effects."""
    params = operation.get("params")
    if not isinstance(params, Mapping):
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_BINDING_INVALID", 409)
    if operation.get("id") != _canonical_diagnostic_child_id(
        operation.get("entity_id"), params.get("parent_operation_id")
    ):
        raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_BINDING_INVALID", 409)

    with store.engine.connect() as connection:
        parent, parent_full_digest, parent_db_digest = _validate_parent_for_diagnostic(
            connection,
            profile_id=operation["entity_id"],
            parent_operation_id=params["parent_operation_id"],
            attempt=params.get("parent_attempt_count"),
            lock=False,
        )
        parent_params = parent["params"]
        if (
            not compare_digest(parent_full_digest, params["admission_digest"])
            or not compare_digest(parent_db_digest, params["db_scope_digest"])
            or parent_params.get("source_id") != params.get("source_id")
            or parent_params.get("profile_version") != params.get("profile_version")
            or parent_params.get("max_pages") != params.get("parent_max_pages")
            or parent_params.get("collection_contract") != params.get("collection_contract")
            or ("search_profile_id" in parent_params) != ("search_profile_id" in params)
            or parent_params.get("search_profile_id") != params.get("search_profile_id")
        ):
            raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_BINDING_INVALID", 409)
        _, adapter = _revalidate_source_and_scope(
            connection,
            profile_id=operation["entity_id"],
            profile_version=params.get("profile_version"),
            source_id=params.get("source_id"),
            max_pages=params.get("parent_max_pages"),
            collection_contract=params.get("collection_contract"),
            search_profile_id=params.get("search_profile_id"),
            has_search_profile="search_profile_id" in params,
            expected_db_digest=params["db_scope_digest"],
            expected_full_digest=params["admission_digest"],
            source_registry=source_registry,
            check=check,
        )

    assert adapter is not None
    contract = _build_collection_contract(params["collection_contract"])
    budget = PageBudget(params["max_pages"])
    check.consume_page = budget.consume
    started = time.monotonic()

    def elapsed_ms() -> int:
        return max(0, int(round((time.monotonic() - started) * 1000)))

    check()
    try:
        batch = adapter.search()
        quarantined = batch.quarantined_id_count if isinstance(batch, QuarantinedSearchBatch) else 0
        complete_inventory = bool(batch.complete_inventory and not quarantined)
        normalized_valid = 0
        rejected = quarantined
        for item in batch.items:
            check()
            try:
                adapter.normalize(item.raw)
                normalized_valid += 1
            except SourceError:
                rejected += 1
        collection_output = {"items": [item.raw for item in batch.items]}
        if contract.count_key is not None and complete_inventory:
            collection_output[contract.count_key] = len(batch.items)
        validation = validate_collection_output(collection_output, contract)
        if validation.code == "OUTPUT_VALID" and rejected:
            validation = CollectionValidation("STRUCTURE_INVALID", len(batch.items), None)
        validation_dict = {
            "code": validation.code,
            "observed_count": validation.observed_count,
            "tail_matches": validation.tail_matches,
        }
        counts = {
            "items_observed": len(batch.items),
            "normalized_valid": normalized_valid,
            "rejected": rejected,
            "quarantined": quarantined,
            "complete_inventory": complete_inventory,
        }
        if validation.code == "OUTPUT_VALID":
            return {
                "state": "COMPLETED",
                "error": None,
                "stop_reason": "SUCCESS_ARTIFACT_VERIFIED",
                "collection_result": validation_dict,
                "counts": counts,
                "max_pages": budget.maximum,
                "pages_consumed": budget.consumed,
                "budget_consumed_ms": elapsed_ms(),
            }
        return {
            "state": "BLOCKED",
            "error": "REVIEW_REQUIRED",
            "stop_reason": validation.code,
            "collection_result": validation_dict,
            "counts": counts,
            "max_pages": budget.maximum,
            "pages_consumed": budget.consumed,
            "budget_consumed_ms": elapsed_ms(),
        }
    except AgentToolError as failure:
        if failure.code == "PAGE_BUDGET_EXHAUSTED":
            return {
                "state": "BLOCKED",
                "error": "PAGE_BUDGET_EXHAUSTED",
                "stop_reason": "PAGE_BUDGET_EXHAUSTED",
                "collection_result": None,
                "counts": {
                    "items_observed": None,
                    "normalized_valid": None,
                    "rejected": None,
                    "quarantined": None,
                    "complete_inventory": None,
                },
                "max_pages": budget.maximum,
                "pages_consumed": budget.consumed,
                "budget_consumed_ms": elapsed_ms(),
            }
        raise
    except SourceCollectionContractError as failure:
        result = failure.collection_result
        return {
            "state": "BLOCKED",
            "error": failure.code,
            "stop_reason": failure.stop_reason,
            "collection_result": (
                {
                    "code": result.code,
                    "observed_count": result.observed_count,
                    "tail_matches": result.tail_matches,
                }
                if result is not None
                else None
            ),
            "counts": {
                "items_observed": None,
                "normalized_valid": None,
                "rejected": None,
                "quarantined": None,
                "complete_inventory": None,
            },
            "max_pages": budget.maximum,
            "pages_consumed": budget.consumed,
            "budget_consumed_ms": elapsed_ms(),
        }
    except SourceError as failure:
        public_code = _public_diagnostic_source_code(failure)
        return {
            "state": "BLOCKED",
            "error": public_code,
            "stop_reason": public_code,
            "collection_result": None,
            "counts": {
                "items_observed": None,
                "normalized_valid": None,
                "rejected": None,
                "quarantined": None,
                "complete_inventory": None,
            },
            "max_pages": budget.maximum,
            "pages_consumed": budget.consumed,
            "budget_consumed_ms": elapsed_ms(),
        }


def _safe_parent_comparison(
    connection,
    *,
    parent_operation_id: str,
    parent_attempt: int,
    child_stop_reason: str,
    child_collection_result: dict | None,
) -> dict:
    parent = connection.execute(
        select(m.operations.c.state, m.operations.c.attempt_count).where(
            m.operations.c.id == parent_operation_id
        )
    ).mappings().one_or_none()
    if parent is None:
        return {
            "parent_state": None,
            "parent_stop_reason": None,
            "parent_collection_result": None,
            "outcome_matches_parent": None,
        }
    expected_action = (
        "OPERATION_DEAD_LETTERED" if parent["state"] == "DEAD_LETTERED" else "OPERATION_ATTEMPT_FINISHED"
    )
    events = connection.execute(
        select(m.audit.c.action, m.audit.c.payload).where(
            m.audit.c.entity_id == parent_operation_id,
            m.audit.c.action.in_(("OPERATION_ATTEMPT_FINISHED", "OPERATION_DEAD_LETTERED")),
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(10)
    ).mappings().all()
    matching = [
        event for event in events
        if event["action"] == expected_action
        and isinstance(event["payload"], Mapping)
        and event["payload"].get("attempt_count") == parent_attempt
        and event["payload"].get("state") == parent["state"]
    ]
    parent_stop_reason = None
    parent_collection_result = None
    if len(matching) == 1:
        budget = matching[0]["payload"].get("collection_budget")
        if isinstance(budget, Mapping):
            stop = budget.get("stop_reason")
            if isinstance(stop, str) and stop in _PUBLIC_STOP_REASONS:
                parent_stop_reason = stop
            raw_result = budget.get("collection_result")
            if isinstance(raw_result, Mapping):
                code = raw_result.get("code")
                observed = raw_result.get("observed_count")
                tail = raw_result.get("tail_matches")
                if (
                    isinstance(code, str)
                    and code in _VALIDATION_CODES
                    and (observed is None or (type(observed) is int and 0 <= observed <= 100_000))
                    and (tail is None or type(tail) is bool)
                ):
                    parent_collection_result = {
                        "code": code,
                        "observed_count": observed,
                        "tail_matches": tail,
                    }
    matches = (
        child_stop_reason == parent_stop_reason
        and (parent_collection_result is None or child_collection_result == parent_collection_result)
        if parent_stop_reason is not None
        else None
    )
    return {
        "parent_state": parent["state"],
        "parent_stop_reason": parent_stop_reason,
        "parent_collection_result": parent_collection_result,
        "outcome_matches_parent": matches,
    }


def record_diagnostic_result_audit(
    connection,
    store,
    *,
    operation: Mapping,
    state: str,
    error: str | None,
    error_category: str | None,
    diagnostic_outcome: Mapping | None,
    elapsed_ms: int,
) -> None:
    """Persist one bounded, value-free typed audit record for a diagnostic run."""
    params = operation.get("params") if isinstance(operation.get("params"), Mapping) else {}
    max_pages = params.get("max_pages")
    if type(max_pages) is not int or not 1 <= max_pages <= 100:
        max_pages = 1
    if diagnostic_outcome is not None:
        stop_reason = diagnostic_outcome["stop_reason"]
        pages_consumed = diagnostic_outcome["pages_consumed"]
        budget_ms = diagnostic_outcome["budget_consumed_ms"]
        collection_result = diagnostic_outcome["collection_result"]
        counts = diagnostic_outcome["counts"]
    else:
        stop_reason = error if isinstance(error, str) and error in _PUBLIC_STOP_REASONS else state
        pages_consumed = 0
        budget_ms = min(_MAX_DIAGNOSTIC_MS, max(0, int(elapsed_ms)))
        collection_result = None
        counts = {
            "items_observed": None,
            "normalized_valid": None,
            "rejected": None,
            "quarantined": None,
            "complete_inventory": None,
        }
    parent_comparison = _safe_parent_comparison(
        connection,
        parent_operation_id=params.get("parent_operation_id"),
        parent_attempt=params.get("parent_attempt_count"),
        child_stop_reason=stop_reason,
        child_collection_result=collection_result,
    )
    payload = {
        "schema_version": DIAGNOSTIC_SCHEMA_VERSION,
        "diagnostic_operation_id": operation["id"],
        "parent_operation_id": params.get("parent_operation_id"),
        "parent_attempt_count": params.get("parent_attempt_count"),
        "profile_id": operation["entity_id"],
        "profile_version": params.get("profile_version"),
        "source_id": params.get("source_id"),
        "admission_digest": params.get("admission_digest"),
        "state": state,
        "stop_reason": stop_reason,
        "error_category": error_category,
        "budget": {
            "max_pages": max_pages,
            "pages_consumed": pages_consumed,
            "budget_consumed_ms": min(_MAX_DIAGNOSTIC_MS, max(0, int(budget_ms))),
        },
        "collection_result": collection_result,
        "counts": counts,
        "parent_comparison": parent_comparison,
        "correctness": "NOT_ESTABLISHED",
        "interpretation": "AGREEMENT_IS_NOT_CORRECTNESS",
    }
    _insert_audit_once(
        connection,
        audit_id=identity("browser-diagnostic-result-v1", operation["id"]),
        entity_id=operation["id"],
        action=AUDIT_RECORDED,
        payload=payload,
    )


def _sanitize_diagnostic_audit(payload: object, *, row: Mapping) -> dict | None:
    if not isinstance(payload, Mapping):
        return None
    params = row.get("params") if isinstance(row.get("params"), Mapping) else {}
    if (
        payload.get("schema_version") != DIAGNOSTIC_SCHEMA_VERSION
        or payload.get("diagnostic_operation_id") != row["id"]
        or payload.get("parent_operation_id") != params.get("parent_operation_id")
        or payload.get("parent_attempt_count") != params.get("parent_attempt_count")
        or payload.get("profile_id") != row["entity_id"]
        or payload.get("source_id") != params.get("source_id")
        or payload.get("admission_digest") != params.get("admission_digest")
        or payload.get("state") != row["state"]
        or payload.get("correctness") != "NOT_ESTABLISHED"
        or payload.get("interpretation") != "AGREEMENT_IS_NOT_CORRECTNESS"
    ):
        return None
    stop_reason = payload.get("stop_reason")
    if not isinstance(stop_reason, str) or stop_reason not in _PUBLIC_STOP_REASONS:
        return None
    budget = payload.get("budget")
    if not isinstance(budget, Mapping):
        return None
    max_pages = budget.get("max_pages")
    pages_consumed = budget.get("pages_consumed")
    budget_ms = budget.get("budget_consumed_ms")
    if (
        type(max_pages) is not int
        or not 1 <= max_pages <= 100
        or type(pages_consumed) is not int
        or not 0 <= pages_consumed <= max_pages
        or type(budget_ms) is not int
        or not 0 <= budget_ms <= _MAX_DIAGNOSTIC_MS
    ):
        return None
    collection_result = payload.get("collection_result")
    clean_result = None
    if collection_result is not None:
        if not isinstance(collection_result, Mapping):
            return None
        code = collection_result.get("code")
        observed = collection_result.get("observed_count")
        tail = collection_result.get("tail_matches")
        if (
            not isinstance(code, str)
            or code not in _VALIDATION_CODES
            or (observed is not None and (type(observed) is not int or not 0 <= observed <= 100_000))
            or (tail is not None and type(tail) is not bool)
        ):
            return None
        clean_result = {"code": code, "observed_count": observed, "tail_matches": tail}
    counts = payload.get("counts")
    if not isinstance(counts, Mapping):
        return None
    clean_counts = {}
    for key in ("items_observed", "normalized_valid", "rejected", "quarantined"):
        val = counts.get(key)
        if val is not None and (type(val) is not int or not 0 <= val <= 100_000):
            return None
        clean_counts[key] = val
    complete_inv = counts.get("complete_inventory")
    if complete_inv is not None and type(complete_inv) is not bool:
        return None
    clean_counts["complete_inventory"] = complete_inv

    comparison = payload.get("parent_comparison")
    if not isinstance(comparison, Mapping):
        return None
    parent_stop = comparison.get("parent_stop_reason")
    if parent_stop is not None and (not isinstance(parent_stop, str) or parent_stop not in _PUBLIC_STOP_REASONS):
        return None
    parent_state = comparison.get("parent_state")
    if parent_state is not None and (not isinstance(parent_state, str) or parent_state not in TERMINAL_OPERATION_STATES):
        return None
    matches = comparison.get("outcome_matches_parent")
    if matches is not None and type(matches) is not bool:
        return None
    parent_res = comparison.get("parent_collection_result")
    clean_parent_res = None
    if parent_res is not None:
        if not isinstance(parent_res, Mapping):
            return None
        p_code = parent_res.get("code")
        p_obs = parent_res.get("observed_count")
        p_tail = parent_res.get("tail_matches")
        if (
            not isinstance(p_code, str)
            or p_code not in _VALIDATION_CODES
            or (p_obs is not None and (type(p_obs) is not int or not 0 <= p_obs <= 100_000))
            or (p_tail is not None and type(p_tail) is not bool)
        ):
            return None
        clean_parent_res = {"code": p_code, "observed_count": p_obs, "tail_matches": p_tail}

    error_cat = payload.get("error_category")
    if error_cat is not None and (not isinstance(error_cat, str) or error_cat not in OPERATION_ERROR_CATEGORIES):
        return None

    return {
        "schema_version": DIAGNOSTIC_SCHEMA_VERSION,
        "stop_reason": stop_reason,
        "error_category": error_cat,
        "budget": {
            "max_pages": max_pages,
            "pages_consumed": pages_consumed,
            "budget_consumed_ms": budget_ms,
        },
        "collection_result": clean_result,
        "counts": clean_counts,
        "parent_comparison": {
            "parent_state": parent_state,
            "parent_stop_reason": parent_stop,
            "parent_collection_result": clean_parent_res,
            "outcome_matches_parent": matches,
        },
        "correctness": "NOT_ESTABLISHED",
        "interpretation": "AGREEMENT_IS_NOT_CORRECTNESS",
    }


def _project_diagnostic_row(connection, row: Mapping) -> dict:
    params = row.get("params") if isinstance(row.get("params"), Mapping) else {}
    safe_error = row.get("error")
    if safe_error is not None and (not isinstance(safe_error, str) or not _SAFE_CODE.fullmatch(safe_error)):
        safe_error = "BROWSER_DIAGNOSTIC_FAILED"
    error_cat = operation_error_category(safe_error)
    if row["state"] in {"COMPLETED", "CANCELLED"}:
        error_cat = None

    recorded_rows = connection.execute(
        select(m.audit).where(
            m.audit.c.entity_id == row["id"],
            m.audit.c.action == AUDIT_RECORDED,
        ).limit(2)
    ).mappings().all()
    diagnostic_result = (
        _sanitize_diagnostic_audit(recorded_rows[0]["payload"], row=row)
        if len(recorded_rows) == 1
        else None
    )

    refusal_rows = connection.execute(
        select(m.audit).where(
            m.audit.c.entity_id == row["id"],
            m.audit.c.action == AUDIT_REFUSED,
        ).limit(2)
    ).mappings().all()
    refusal_reason = None
    if len(refusal_rows) == 1:
        reason = refusal_rows[0]["payload"].get("reason") if isinstance(refusal_rows[0]["payload"], Mapping) else None
        if isinstance(reason, str) and reason in _PUBLIC_STOP_REASONS:
            refusal_reason = reason

    return {
        "schema_version": DIAGNOSTIC_SCHEMA_VERSION,
        "operation_id": row["id"],
        "operation_type": row["kind"],
        "profile_id": row["entity_id"],
        "parent_operation_id": params.get("parent_operation_id"),
        "parent_attempt_count": params.get("parent_attempt_count"),
        "source_id": params.get("source_id"),
        "max_pages": params.get("max_pages"),
        "state": row["state"],
        "error": safe_error,
        "error_category": error_cat,
        "attempt_count": row["attempt_count"],
        "retry_count": row["retry_count"],
        "started_at": row["started_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
        "refusal_reason": refusal_reason,
        "diagnostic_result": diagnostic_result,
        "correctness": "NOT_ESTABLISHED",
        "interpretation": "AGREEMENT_IS_NOT_CORRECTNESS",
    }


def read_browser_diagnostic_result(store, *, profile_id: str, diagnostic_operation_id: str) -> dict:
    """Profile-scoped read of one BrowserCollection diagnostic child operation."""
    with store.read_snapshot() as connection:
        if connection.execute(select(m.profiles.c.id).where(m.profiles.c.id == profile_id)).first() is None:
            raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_PROFILE_NOT_FOUND", 404)
        row = connection.execute(
            select(m.operations).where(m.operations.c.id == diagnostic_operation_id)
        ).mappings().one_or_none()
        if row is None or row["kind"] != KIND or row["entity_id"] != profile_id:
            raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_NOT_FOUND", 404)
        return _project_diagnostic_row(connection, row)


def list_parent_browser_diagnostics(store, *, profile_id: str, parent_operation_id: str) -> dict:
    """Profile-scoped list of diagnostic child operations for one parent DISCOVER."""
    with store.read_snapshot() as connection:
        if connection.execute(select(m.profiles.c.id).where(m.profiles.c.id == profile_id)).first() is None:
            raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_PROFILE_NOT_FOUND", 404)
        parent = connection.execute(
            select(m.operations).where(m.operations.c.id == parent_operation_id)
        ).mappings().one_or_none()
        if parent is None or parent["entity_id"] != profile_id or parent["kind"] != "DISCOVER":
            raise BrowserDiagnosticError("BROWSER_DIAGNOSTIC_PARENT_NOT_FOUND", 404)
        rows = connection.execute(
            select(m.operations).where(
                m.operations.c.kind == KIND,
                m.operations.c.entity_id == profile_id,
                m.operations.c.params["parent_operation_id"].as_string() == parent_operation_id,
            ).order_by(m.operations.c.updated_at.desc(), m.operations.c.id.desc()).limit(50)
        ).mappings().all()
        return {
            "profile_id": profile_id,
            "parent_operation_id": parent_operation_id,
            "diagnostics": [_project_diagnostic_row(connection, row) for row in rows],
        }
