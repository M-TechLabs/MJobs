"""Validated, profile-scoped transfer for explicitly allowlisted settings."""
import re
from uuid import uuid4

from sqlalchemy import delete, insert, select

from packages.persistence import models as m
from packages.persistence.store import now
from services.discovery.campaign_configuration import (
    build_campaign_configuration,
    validate_campaign_configuration,
)
from services.discovery.search_profiles import _clean_search_scheduler, save_search_profile
from services.discovery.sources.collect import configure_source


SCHEMA_VERSION = 2
SUPPORTED_SCHEMA_VERSIONS = (1, SCHEMA_VERSION)
_SETTING_KEYS = {"search_profiles", "automation_rules", "source_configuration"}
_SOURCE_POLICY_KEYS = {
    "id", "provider", "tenant", "enabled", "poll_interval", "concurrency",
    "request_timeout", "rate_limit", "jitter_seconds",
}
_CRITERIA_KEYS = {
    "include_titles", "exclude_titles", "required_keywords", "optional_keywords",
    "excluded_keywords", "exact_phrases", "technology_aliases", "required_skills",
    "optional_skills", "excluded_skills", "company_include", "company_exclude", "remote",
    "work_arrangements", "countries", "states", "cities", "remote_regions",
    "remote_residence_state", "employment_types",
    "experience_levels", "salary_min", "salary_max", "salary_period", "salary_known_only",
    "salary_unknown_allowed", "date_window", "date_start", "date_end", "clearance_levels",
    "exclude_clearance_required", "excluded_work_authorization_flags", "excluded_conditions",
    "max_travel_percent", "radius_miles", "radius_latitude", "radius_longitude", "job_filters",
    "campaign_configuration",
}


def _editable_campaign_settings(configuration):
    return {
        "document_policy": configuration["document_policy"],
        "automation_policy": {
            "allow_scheduled_discovery": configuration[
                "automation_policy"
            ]["allow_scheduled_discovery"],
        },
        "limits": configuration["limits"],
    }


def export_settings(store, profile_id):
    """Return current portable settings; scheduling is defined only by automation rules."""
    with store.engine.connect() as connection:
        exists = connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id)).scalar_one_or_none()
        if exists is None:
            raise ValueError("Career profile does not exist")
        rows = list(connection.execute(select(m.search_profiles).where(
            m.search_profiles.c.profile_id == profile_id).order_by(
                m.search_profiles.c.name, m.search_profiles.c.id)).mappings())
        sources = {row["id"]: dict(row) for row in connection.execute(
            select(m.job_sources).where(m.job_sources.c.id.in_(
                {source_id for row in rows for source_id in row["source_ids"] or []}))).mappings()}

    search_profiles = []
    source_configuration = []
    automation_rules = []
    portable_sources = {policy["id"]: policy for policy in _validate_source_policies([
        {key: source[key] for key in _SOURCE_POLICY_KEYS} for source in sources.values()])}
    for row in rows:
        criteria = dict(row["criteria"] or {})
        if "campaign_configuration" in criteria:
            effective_criteria = {
                key: value for key, value in criteria.items()
                if key != "campaign_configuration"
            }
            try:
                validate_campaign_configuration(
                    criteria["campaign_configuration"],
                    criteria=effective_criteria,
                    source_ids=list(row["source_ids"] or []),
                )
            except (TypeError, ValueError):
                raise ValueError(
                    "Stored saved search contains invalid campaign settings",
                ) from None
        scheduler = criteria.pop("scheduler", None)
        if set(criteria) - _CRITERIA_KEYS:
            raise ValueError("Stored saved search contains unsupported settings")
        search_profile = {"name": row["name"], "enabled": row["enabled"], "criteria": criteria}
        if scheduler is not None:
            scheduler = _clean_search_scheduler(scheduler)
            automation_rules.append({"kind": "scheduled_search",
                                     "search_profile_name": row["name"], **scheduler})
        search_profiles.append(search_profile)
        source_ids = list(row["source_ids"] or [])
        if set(source_ids) - sources.keys():
            raise ValueError("Stored saved search references an unavailable source")
        policies = [portable_sources[source_id] for source_id in source_ids]
        source_configuration.append({"search_profile_name": row["name"], "source_ids": source_ids,
                                     "sources": policies})

    return {"schema_version": SCHEMA_VERSION, "settings": {
        "search_profiles": search_profiles,
        "automation_rules": automation_rules,
        "source_configuration": source_configuration,
    }}


def _validate_envelope(payload):
    """Normalize supported schemas to the current internal shape before any writes.

    Version 1 allowed inline schedulers as well as automation rules. Preserve
    scheduler-only files and require redundant definitions to agree. Version 2
    has one scheduling authority: automation_rules. Never guess unknown versions
    or mutate the caller's document during migration.
    """
    if not isinstance(payload, dict) or set(payload) != {"schema_version", "settings"}:
        raise ValueError("Settings document envelope is invalid")
    if (type(payload["schema_version"]) is not int
            or payload["schema_version"] not in SUPPORTED_SCHEMA_VERSIONS):
        raise ValueError("Settings document version is unsupported")
    legacy = payload["schema_version"] == 1
    settings = payload["settings"]
    if not isinstance(settings, dict) or set(settings) != _SETTING_KEYS:
        raise ValueError("Settings document categories are invalid")
    searches = settings["search_profiles"]
    automation = settings["automation_rules"]
    source_configuration = settings["source_configuration"]
    if not isinstance(searches, list) or len(searches) > 100:
        raise ValueError("Settings document has an invalid saved search list")
    if not isinstance(automation, list) or len(automation) > 100:
        raise ValueError("Settings document has an invalid automation rule list")
    if not isinstance(source_configuration, list) or len(source_configuration) > 100:
        raise ValueError("Settings document has an invalid source configuration list")

    clean_searches = []
    names = set()
    search_keys = {"name", "enabled", "criteria"} | ({"scheduler"} if legacy else set())
    for item in searches:
        if (not isinstance(item, dict) or not {"name", "enabled", "criteria"} <= set(item)
                or set(item) - search_keys):
            raise ValueError("Saved search settings have unsupported fields")
        name, enabled, criteria = item["name"], item["enabled"], item["criteria"]
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
            raise ValueError("Saved search name is invalid")
        if name.strip().casefold() in names:
            raise ValueError("Saved search names must be unique")
        names.add(name.strip().casefold())
        if type(enabled) is not bool:
            raise ValueError("Saved search enabled flag must be boolean")
        if not isinstance(criteria, dict) or set(criteria) - _CRITERIA_KEYS:
            raise ValueError("Saved search criteria have unsupported fields")
        if "scheduler" in item and not isinstance(item["scheduler"], dict):
            raise ValueError("Saved search scheduler is invalid")
        clean_searches.append({
            "name": name.strip(), "enabled": enabled, "criteria": dict(criteria),
            **({"scheduler": item["scheduler"]} if "scheduler" in item else {}),
        })

    by_name = {search["name"].casefold(): search for search in clean_searches}
    rule_names = set()
    for rule in automation:
        rule_fields = {"kind", "search_profile_name", "enabled", "interval_seconds"}
        if (not isinstance(rule, dict) or not rule_fields <= set(rule)
                or set(rule) - rule_fields - {"window"}):
            raise ValueError("Automation rule has unsupported fields")
        name = rule["search_profile_name"]
        if (rule["kind"] != "scheduled_search" or not isinstance(name, str)
                or name.strip().casefold() not in names):
            raise ValueError("Automation rule references an unsupported action or saved search")
        folded = name.strip().casefold()
        if folded in rule_names:
            raise ValueError("Automation rules contain a duplicate saved search")
        rule_names.add(folded)
        scheduler_value = {key: rule[key] for key in ("enabled", "interval_seconds")}
        if "window" in rule:
            scheduler_value["window"] = rule["window"]
        scheduler = _clean_search_scheduler(scheduler_value)
        search = by_name[folded]
        if "scheduler" in search and _clean_search_scheduler(search["scheduler"]) != scheduler:
            raise ValueError("Automation rule conflicts with saved search scheduler")
        search["scheduler"] = scheduler

    source_rows = {}
    source_policies = {}
    for item in source_configuration:
        if (not isinstance(item, dict) or not {"search_profile_name", "source_ids"} <= set(item)
                or set(item) - {"search_profile_name", "source_ids", "sources"}):
            raise ValueError("Source configuration has unsupported fields")
        name, source_ids = item["search_profile_name"], item["source_ids"]
        if not isinstance(name, str) or name.strip().casefold() not in names:
            raise ValueError("Source configuration references an unknown saved search")
        folded_name = name.strip().casefold()
        if folded_name in source_rows:
            raise ValueError("Source configuration contains a duplicate saved search")
        if not isinstance(source_ids, list) or len(source_ids) > 100 or any(
            not isinstance(value, str) or not value or len(value) > 128 for value in source_ids
        ) or len(set(source_ids)) != len(source_ids):
            raise ValueError("Source configuration source IDs are invalid")
        source_rows[folded_name] = list(source_ids)
        if "sources" in item:
            policies = item["sources"]
            if (not isinstance(policies, list) or len(policies) > 100
                    or any(not isinstance(policy, dict) or set(policy) != _SOURCE_POLICY_KEYS
                           or not isinstance(policy["id"], str) for policy in policies)):
                raise ValueError("Source policy list is invalid")
            policy_ids = [policy["id"] for policy in policies]
            if len(set(policy_ids)) != len(policy_ids) or set(policy_ids) != set(source_ids):
                raise ValueError("Source policies do not match saved search source IDs")
            for policy in policies:
                identifier = policy["id"]
                if identifier in source_policies and source_policies[identifier] != policy:
                    raise ValueError("Source configuration contains conflicting source policies")
                source_policies[identifier] = policy
            if len(source_policies) > 100:
                raise ValueError("Settings document has too many source policies")
    if set(source_rows) != names:
        raise ValueError("Each saved search must have source configuration")
    _validate_source_policies(list(source_policies.values()))
    return clean_searches, source_rows, source_policies


def _validate_source_policies(policies):
    """Reuse source admission in an isolated store, never fetching providers."""
    from packages.persistence.store import Store

    if not isinstance(policies, list) or len(policies) > 100:
        raise ValueError("Source policy list is invalid")
    if not policies:
        return []
    validator = Store("sqlite:///:memory:")
    try:
        validator.migrate()
        seen = set()
        clean = []
        for policy in policies:
            if (not isinstance(policy, dict) or set(policy) != _SOURCE_POLICY_KEYS
                    or not isinstance(policy["provider"], str)
                    or not isinstance(policy["tenant"], str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_:-]{0,127}", policy["tenant"])):
                raise ValueError("Source policy fields are invalid")
            try:
                identifier = configure_source(validator, **{key: policy[key] for key in
                                                            _SOURCE_POLICY_KEYS - {"id"}})
            except (TypeError, ValueError):
                raise ValueError("Source policy is invalid") from None
            if identifier != policy["id"] or identifier in seen:
                raise ValueError("Source policy identity is invalid or duplicated")
            seen.add(identifier)
            with validator.engine.connect() as connection:
                row = connection.execute(select(m.job_sources).where(
                    m.job_sources.c.id == identifier)).mappings().one()
                canonical = {key: row[key] for key in _SOURCE_POLICY_KEYS}
            if canonical != policy:
                raise ValueError("Source policy identity must be canonical")
            clean.append(canonical)
        return clean
    finally:
        validator.engine.dispose()


def _validate_searches_without_writes(store, profile_id, searches, source_ids_by_name=None):
    """Reuse the existing saved-search validator against an isolated in-memory store."""
    from packages.persistence.store import Store

    source_ids_by_name = source_ids_by_name or {}
    validator = Store("sqlite:///:memory:")
    try:
        validator.migrate()
        with validator.engine.begin() as connection:
            connection.execute(insert(m.profiles).values(
                id=profile_id, name="Settings import validation", email="settings@example.invalid", version="1",
            ))
        validated = []
        for search in searches:
            source_ids = list(source_ids_by_name.get(search["name"].casefold(), []))
            criteria = dict(search["criteria"])
            campaign_configuration = criteria.get("campaign_configuration")
            if "campaign_configuration" in criteria:
                if not isinstance(campaign_configuration, dict):
                    raise ValueError("Saved search criteria are invalid")
                if ("configuration_version" in campaign_configuration
                        or "schema_version" in campaign_configuration):
                    effective_criteria = {
                        key: value for key, value in criteria.items()
                        if key != "campaign_configuration"
                    }
                    if "scheduler" in search:
                        effective_criteria["scheduler"] = search["scheduler"]
                    try:
                        validated_configuration = validate_campaign_configuration(
                            campaign_configuration,
                            criteria=effective_criteria,
                            source_ids=source_ids,
                        )
                    except (TypeError, ValueError):
                        raise ValueError("Saved search criteria are invalid") from None
                    criteria["campaign_configuration"] = _editable_campaign_settings(
                        validated_configuration,
                    )
            data = {
                "id": uuid4().hex,
                "profile_id": profile_id,
                "name": search["name"],
                "enabled": search["enabled"],
                "source_ids": [],
                **criteria,
            }
            if "scheduler" in search:
                data["scheduler"] = search["scheduler"]
            try:
                identifier = save_search_profile(validator, data)
            except TypeError:
                # JSON containers in scalar criteria can fail inside the
                # shared saved-search validator. Reject them before touching
                # the target store, without exposing imported values.
                raise ValueError("Saved search criteria are invalid") from None
            with validator.engine.connect() as connection:
                row = connection.execute(select(m.search_profiles).where(
                    m.search_profiles.c.id == identifier)).mappings().one()
            row_criteria = dict(row["criteria"])
            if "campaign_configuration" in row_criteria:
                stored_configuration = row_criteria["campaign_configuration"]
                effective_criteria = {
                    key: value for key, value in row_criteria.items()
                    if key != "campaign_configuration"
                }
                try:
                    row_criteria["campaign_configuration"] = build_campaign_configuration(
                        effective_criteria,
                        source_ids,
                        settings=_editable_campaign_settings(stored_configuration),
                    )
                except (TypeError, ValueError):
                    raise ValueError("Saved search criteria are invalid") from None
            validated.append({"id": uuid4().hex, "name": row["name"], "enabled": row["enabled"],
                              "criteria": row_criteria, "source_ids": []})
        return validated
    finally:
        validator.engine.dispose()


def import_settings(store, profile_id, payload):
    """Validate then atomically replace the target profile's allowlisted settings."""
    searches, source_ids_by_name, source_policies = _validate_envelope(payload)
    clean_searches = _validate_searches_without_writes(
        store, profile_id, searches, source_ids_by_name,
    )
    all_source_ids = {source_id for values in source_ids_by_name.values() for source_id in values}
    timestamp = now()
    for row in clean_searches:
        row["source_ids"] = source_ids_by_name[row["name"].casefold()]
    with store.engine.begin() as connection:
        # Serialize profile replacement and source-policy admission across local
        # SQLite connections. PostgreSQL source rows are locked below.
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        profile_exists = connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id).with_for_update()).scalar_one_or_none()
        if profile_exists is None:
            raise ValueError("Career profile does not exist")
        # Keep durable campaign/history references attached to the same owned
        # saved search when its name is replaced by import. Rows from another
        # profile are never considered, and unmatched names still use new IDs.
        existing_searches = [dict(row) for row in connection.execute(
            select(m.search_profiles).where(
                m.search_profiles.c.profile_id == profile_id,
            ).order_by(m.search_profiles.c.id).with_for_update()).mappings()
        ]
        by_name = {row["name"]: row for row in existing_searches}
        by_folded = {}
        for row in existing_searches:
            by_folded.setdefault(row["name"].casefold(), []).append(row)
        assigned_ids = set()
        unresolved = []
        for row in clean_searches:
            previous = by_name.get(row["name"])
            if previous is None:
                matches = by_folded.get(row["name"].casefold()) or []
                if len(matches) == 1:
                    previous = matches[0]
            if previous is not None:
                row["id"] = previous["id"]
                row["created_at"] = previous["created_at"]
                assigned_ids.add(previous["id"])
            else:
                unresolved.append(row)
        if unresolved:
            # A settings import can rename a campaign and later restore its old
            # display name. Recover only previously owned identity for that
            # exact name from durable import/run history so restored lineage
            # stays attached without borrowing another campaign's pinned runs.
            requested_names = {row["name"] for row in unresolved}
            candidates = {name: [] for name in requested_names}

            def remember_identity(name, identifier):
                if (not isinstance(name, str) or name not in requested_names
                        or not isinstance(identifier, str)
                        or not identifier or len(identifier) > 128
                        or identifier in candidates[name]):
                    return
                candidates[name].append(identifier)

            for stored_payload in connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == profile_id,
                m.audit.c.action == "SETTINGS_IMPORTED",
            ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(200)).scalars():
                if not isinstance(stored_payload, dict):
                    continue
                identities = stored_payload.get("owned_search_identities")
                if not isinstance(identities, list) or len(identities) > 200:
                    continue
                for identity in identities:
                    if isinstance(identity, dict):
                        remember_identity(identity.get("name"), identity.get("id"))
            for run_payload in connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == profile_id,
                m.audit.c.action.in_((
                    "SEARCH_RUN_COMPLETED", "SEARCH_RUN_FAILED", "SEARCH_RUN_CANCELLED",
                )),
                m.audit.c.payload["campaign_snapshot"]["name"].as_string().in_(
                    list(requested_names),
                ),
            ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(200)).scalars():
                snapshot = (
                    run_payload.get("campaign_snapshot")
                    if isinstance(run_payload, dict) else None
                )
                if isinstance(snapshot, dict):
                    remember_identity(
                        snapshot.get("name"),
                        snapshot.get("id") or run_payload.get("campaign_id"),
                    )
            for operation_params in connection.execute(select(m.operations.c.params).where(
                m.operations.c.kind == "DISCOVER",
                m.operations.c.entity_id == profile_id,
                m.operations.c.params["campaign_snapshot"]["name"].as_string().in_(
                    list(requested_names),
                ),
            ).order_by(
                m.operations.c.updated_at.desc(), m.operations.c.id.desc(),
            ).limit(200)).scalars():
                snapshot = (
                    operation_params.get("campaign_snapshot")
                    if isinstance(operation_params, dict) else None
                )
                if isinstance(snapshot, dict):
                    remember_identity(snapshot.get("name"), snapshot.get("id"))

            candidate_ids = {
                identifier for identifiers in candidates.values() for identifier in identifiers
            }
            foreign_ids = set()
            tombstoned_ids = set()
            if candidate_ids:
                foreign_ids = {
                    identifier for identifier, owner in connection.execute(
                        select(m.search_profiles.c.id, m.search_profiles.c.profile_id).where(
                            m.search_profiles.c.id.in_(candidate_ids),
                        )
                    ) if owner != profile_id
                }
                # Never resurrect a deleted saved-search identity: deleting a
                # profile writes a deletion tombstone and the saved-search API
                # refuses any later reuse of that ID.
                tombstoned_ids = set(connection.execute(
                    select(m.audit.c.entity_id).where(
                        m.audit.c.entity_id.in_(candidate_ids),
                        m.audit.c.action == "SEARCH_PROFILE_DELETION_REQUESTED",
                    )
                ).scalars())
            existing_by_id = {row["id"]: row for row in existing_searches}
            for row in unresolved:
                for identifier in candidates.get(row["name"], []):
                    if (identifier in assigned_ids or identifier in foreign_ids
                            or identifier in tombstoned_ids):
                        continue
                    row["id"] = identifier
                    if identifier in existing_by_id:
                        row["created_at"] = existing_by_id[identifier]["created_at"]
                    assigned_ids.add(identifier)
                    break
        for identifier, policy in sorted(source_policies.items()):
            configure_source(store, **{key: policy[key] for key in _SOURCE_POLICY_KEYS - {"id"}},
                             connection=connection, preserve_existing=True)
            existing = connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == identifier).with_for_update()).mappings().one()
            if any(existing[key] != policy[key] for key in _SOURCE_POLICY_KEYS):
                raise ValueError("Existing shared source policy differs; review Sources before import")
        if all_source_ids:
            existing = set(connection.execute(select(m.job_sources.c.id).where(
                m.job_sources.c.id.in_(all_source_ids))).scalars())
            if existing != all_source_ids:
                raise ValueError("Source configuration references an unavailable source")

        connection.execute(delete(m.search_profiles).where(m.search_profiles.c.profile_id == profile_id))
        for row in clean_searches:
            connection.execute(insert(m.search_profiles).values(
                id=row["id"], profile_id=profile_id, name=row["name"], enabled=row["enabled"],
                criteria=row["criteria"], source_ids=row["source_ids"],
                created_at=row.get("created_at", timestamp),
                updated_at=timestamp,
            ))
        identities = []
        seen_identities = set()
        for row in [*existing_searches, *clean_searches]:
            key = (row["name"], row["id"])
            if key not in seen_identities and len(identities) < 200:
                seen_identities.add(key)
                identities.append({"name": row["name"], "id": row["id"]})
        store._audit(connection, profile_id, "SETTINGS_IMPORTED", {
            "saved_search_count": len(clean_searches),
            "owned_search_identities": identities,
        })
    rule_count = sum("scheduler" in row["criteria"] for row in clean_searches)
    return {"imported_count": len(clean_searches), "search_profile_count": len(clean_searches),
            "automation_rule_count": rule_count, "source_configuration_count": len(clean_searches)}


__all__ = ["SCHEMA_VERSION", "export_settings", "import_settings"]
