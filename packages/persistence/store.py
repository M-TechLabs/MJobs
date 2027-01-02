"""Transactional store with immutable fact versions and deterministic identity."""
from __future__ import annotations

from dataclasses import asdict
from contextlib import closing, contextmanager, nullcontext, suppress
from datetime import datetime, timezone
import hashlib
from heapq import merge
from itertools import groupby, islice
import json
import sqlite3
import sys
from uuid import uuid4

from sqlalchemy import (
    JSON, BigInteger, DateTime, Numeric, String, Text, and_, case, cast, create_engine, event, extract, func, literal,
    literal_column, or_, select, text, update,
)
from sqlalchemy.exc import NoResultFound
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import make_url
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool
from sqlalchemy.sql import ClauseElement, Executable

from packages.domain.safety import Fact
from packages.domain.profile import (
    AutomationGlobalSwitches,
    ContactDetails,
    JobPreferences,
    LEGAL_DECLARATION_FIELDS,
)
from packages.domain.operation_mode import WorkspaceModeError, parse_operation_mode
from packages.persistence import models as m
from packages.persistence.bounds import bounded_pool_class, install_database_bounds
from services.normalization.jobs import canonical_job_view, raw_posting_view
from services.discovery.search_semantics import EMPLOYMENT_TYPES, effective_job_timestamp
from services.discovery.skill_taxonomy import skill_label


class ProfileVersionConflict(Exception):
    """A profile changed after the caller's snapshot was loaded."""


def now():
    return datetime.now(timezone.utc).isoformat()


def identity(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def lock_profile_advisory(connection, profile_id):
    """Fence profile mutations on PostgreSQL with one transaction-scoped key.

    SQLite already serializes writers through its write transaction, so the
    helper is a no-op there. This is an advisory lock only; it takes no row
    lock and cannot invert with application/profile row lock orders.
    """
    if connection.dialect.name == "postgresql":
        digest = hashlib.sha256(
            f"mjobs-profile-advisory-v1\0{profile_id}".encode("utf-8")
        ).digest()[:8]
        key = int.from_bytes(digest, "big", signed=True)
        connection.execute(
            text("SELECT pg_advisory_xact_lock(:profile_lock_key)"),
            {"profile_lock_key": key},
        )
    elif connection.dialect.name != "sqlite":
        raise ValueError("Unsupported persistence backend")


_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_NEWEST_BATCH_SIZE = 100


def _effective_job_microseconds(attributes):
    timestamp = effective_job_timestamp({"attributes": attributes})
    if timestamp is None:
        return None
    elapsed = timestamp - _UTC_EPOCH
    return (elapsed.days * 86400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds


def _sqlite_job_microseconds(attributes_json):
    return _effective_job_microseconds(json.loads(attributes_json) if attributes_json is not None else None)


def _postgres_newest_statement(statement):
    stored_attributes = m.jobs.c.attributes
    # JSON (unlike JSONB) can store escapes that PostgreSQL cannot decode to
    # text. Even extracting an unrelated key parses those escapes. Replace the
    # operator input with NULL for unsafe documents and rank them in Python.
    attributes_text = cast(stored_attributes, Text)
    unsafe = case((func.strpos(attributes_text, r"\u") > 0,
                   ~func.pg_input_is_valid(attributes_text, "jsonb")), else_=False)
    attributes = case((~unsafe, stored_attributes))
    reported = func.nullif(attributes["reported_posted_at"].as_string(), "")
    raw = func.nullif(attributes["reported_posted_at_raw"].as_string(), "")
    first_seen = func.nullif(attributes["first_seen_at"].as_string(), "")
    claim = case((reported.is_not(None), reported), (raw.is_(None), first_seen))
    # Only the UTC subset that both parsers interpret identically is safe to
    # rank in SQL. In particular PostgreSQL normalizes 24:00 and rounds excess
    # fractional digits, whereas the effective timestamp parser does neither.
    normalized = claim.op("~")(
        r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
        r"(\.[0-9]{1,6})?(Z|\+00:00)$"
    ) & func.pg_input_is_valid(claim, "timestamp with time zone")
    legacy = (unsafe | (claim.is_not(None) & ~func.coalesce(normalized, False))).label("newest_legacy")
    microseconds = case((normalized, cast(
        extract("epoch", cast(claim, DateTime(timezone=True))) * 1_000_000, BigInteger,
    ))).label("newest_microseconds")
    return statement.add_columns(legacy, microseconds).order_by(
        legacy.desc(), microseconds.desc().nulls_last(), m.jobs.c.id.collate("C"),
    )


class _DeclareNewestCursor(Executable, ClauseElement):
    inherit_cache = False

    def __init__(self, name, statement):
        self.name = name
        self.statement = statement


@compiles(_DeclareNewestCursor, "postgresql")
def _compile_newest_cursor(command, compiler, **kwargs):
    query = compiler.process(command.statement, **kwargs)
    return f"DECLARE {command.name} SCROLL CURSOR WITH HOLD FOR {query}"


class _FetchNewestCursor(Executable, ClauseElement):
    inherit_cache = False

    def __init__(self, name, position, *, absolute=False):
        self.name = name
        self.position = position
        self.absolute = absolute


@compiles(_FetchNewestCursor, "postgresql")
def _compile_fetch_newest_cursor(command, compiler, **kwargs):
    mode = "ABSOLUTE" if command.absolute else "FORWARD"
    return f"FETCH {mode} {int(command.position)} FROM {command.name}"


class _MoveNewestCursor(Executable, ClauseElement):
    inherit_cache = False

    def __init__(self, name, position):
        self.name = name
        self.position = position


@compiles(_MoveNewestCursor, "postgresql")
def _compile_move_newest_cursor(command, compiler, **kwargs):
    return f"MOVE ABSOLUTE {int(command.position)} IN {command.name}"


class _CloseNewestCursor(Executable, ClauseElement):
    inherit_cache = False

    def __init__(self, name):
        self.name = name


@compiles(_CloseNewestCursor, "postgresql")
def _compile_close_newest_cursor(command, compiler, **kwargs):
    return f"CLOSE {command.name}"


@contextmanager
def _postgres_newest_source(connection, payload_statement, *, owned_snapshot):
    ranked_statement = _postgres_newest_statement(payload_statement)
    # PostgreSQL cursors are insensitive, so hydration from this portal keeps
    # rows at their ranked version even after a caller's same-transaction write
    # under any isolation level. WITH HOLD also keeps the cursor valid across
    # autocommit statements, where DECLARE would otherwise lack a transaction.
    name = f"newest_{uuid4().hex}"
    connection.execute(_DeclareNewestCursor(name, ranked_statement))
    position = 0

    def stream():
        nonlocal position
        while True:
            with connection.execute(_FetchNewestCursor(name, _NEWEST_BATCH_SIZE)) as result:
                batch = result.mappings().all()
            position += len(batch)
            yield from batch
            if len(batch) < _NEWEST_BATCH_SIZE:
                return

    def load_legacy(keys):
        if owned_snapshot:
            # Nothing can write in our own REPEATABLE READ snapshot, so one query per batch reads the ranked versions.
            ids = [job_id for _, job_id, _ in keys]
            with connection.execute(payload_statement.where(m.jobs.c.id.in_(ids))) as result:
                return {row["id"]: row for row in result.mappings()}
        rows = {}
        # SQLite rowids are positions in the portal's leading legacy group.
        for _, job_id, row_position in keys:
            with connection.execute(_FetchNewestCursor(name, row_position, absolute=True)) as result:
                rows[job_id] = result.mappings().one()
        connection.execute(_MoveNewestCursor(name, position))
        return rows

    try:
        with closing(_postgres_newest_rows(stream(), load_legacy)) as rows:
            yield rows
    except BaseException:
        # An aborted PostgreSQL transaction closes the portal on rollback.
        # Closing can itself fail (for example PendingRollbackError on an
        # invalidated connection); never replace the original error.
        with suppress(Exception):
            connection.execute(_CloseNewestCursor(name))
        raise
    else:
        connection.execute(_CloseNewestCursor(name))


def _postgres_newest_rows(mappings, load_legacy):
    def normalized_rows(rows):
        for mapping in rows:
            row = dict(mapping)
            row.pop("newest_legacy")
            yield row.pop("newest_microseconds"), row

    groups = groupby(mappings, key=lambda row: row["newest_legacy"])
    first = next(groups, None)
    if first is None:
        return
    is_legacy, rows = first
    if not is_legacy:
        yield from (row for _, row in normalized_rows(rows))
        return

    # Older timestamps need the search parser. The application-host spill holds
    # only ranking keys. Applicant payloads are refetched from PostgreSQL.
    with closing(sqlite3.connect("")) as ranked:
        ranked.execute("PRAGMA temp_store=FILE")
        ranked.execute("CREATE TABLE legacy (microseconds INTEGER, job_id TEXT)")
        ranked.executemany("INSERT INTO legacy VALUES (?, ?)", (
            (_effective_job_microseconds(row["attributes"]), row["id"])
            for _, row in normalized_rows(rows)
        ))

        def legacy_rows():
            with closing(ranked.execute(
                "SELECT microseconds, job_id, rowid FROM legacy ORDER BY microseconds DESC, job_id"
            )) as keys:
                while batch := list(islice(keys, _NEWEST_BATCH_SIZE)):
                    payloads = load_legacy(batch)
                    for timestamp, job_id, _ in batch:
                        row = dict(payloads[job_id])
                        row.pop("newest_legacy", None)
                        row.pop("newest_microseconds", None)
                        yield timestamp, row

        _, remaining = next(groups, (False, ()))
        for _, row in merge(legacy_rows(), normalized_rows(remaining), key=lambda item: (
            item[0] is None, -(item[0] or 0), item[1]["id"],
        )):
            yield row


def _finite_salary_amount(attributes, key, is_number, dialect):
    """Guard JSON type and backend float conversion before evaluating the cast."""
    amount = attributes[key].as_float()
    if dialect == "postgresql":
        # A JSON number can exceed DOUBLE PRECISION's range. PostgreSQL 17's
        # soft input validation must run inside the CASE condition, before CAST.
        convertible = func.pg_input_is_valid(attributes[key].as_string(), "double precision")
    else:
        # SQLite exposes an overflowing JSON number as infinity instead of an
        # error. Keep such values outside disclosed, comparable salary bands.
        convertible = amount.between(-sys.float_info.max, sys.float_info.max)
    return case((is_number & convertible, amount), else_=None)


def upsert(connection, table, data, replace=False):
    insert = {"postgresql": postgres_insert, "sqlite": sqlite_insert}.get(connection.dialect.name)
    if insert is None:
        raise ValueError("Unsupported persistence backend")
    statement = insert(table).values(**data)
    statement = statement.on_conflict_do_update(index_elements=[table.c.id], set_=data) if replace else statement.on_conflict_do_nothing(index_elements=[table.c.id])
    connection.execute(statement)


class Store:
    def __init__(self, url):
        self.url = url
        database_url = make_url(url)
        sqlite = database_url.get_backend_name() == "sqlite"
        options = {"connect_args": {"check_same_thread": False, "timeout": 15}} if sqlite else {"connect_args": {"connect_timeout": 10}}
        # Bound capacity waiting at construction, without mutating a shared pool
        # around individual reads. Preserve the dialect's memory-pool identity.
        pool_class = database_url.get_dialect().get_pool_class(database_url)
        if issubclass(pool_class, QueuePool):
            options["pool_timeout"] = 1
        self.engine = create_engine(
            url,
            poolclass=bounded_pool_class(pool_class),
            pool_pre_ping=True,
            hide_parameters=True,
            **options,
        )
        # Bound connection creation (connect/DNS/network), pre-ping, reset,
        # recovery and finalization; see packages.persistence.bounds.
        self.database_bounds = install_database_bounds(self.engine)
        if sqlite:
            @event.listens_for(self.engine, "connect")
            def configure_sqlite(dbapi_connection, _):
                dbapi_connection.execute("PRAGMA foreign_keys=ON")
                dbapi_connection.create_function("effective_job_microseconds", 1, _sqlite_job_microseconds,
                                                 deterministic=True)

    @contextmanager
    def read_snapshot(self):
        """Yield an owned consistent read connection, rolled back on every exit.

        Nested scopes acquire independent snapshots rather than joining a caller's
        transaction. SQLite pools sharing an already active DBAPI transaction
        are rejected before any SQL; no caller-owned transaction is ended here.
        PostgreSQL isolation is set only on this checkout and reset by the pool.
        """
        with self.engine.connect() as connection:
            if connection.dialect.name == "sqlite":
                # In-memory pools may share a DBAPI connection with another
                # scope. Never begin or roll back that scope's transaction.
                if connection.connection.driver_connection.in_transaction:
                    raise RuntimeError("Snapshot requires an independent SQLite connection")
                connection.exec_driver_sql("BEGIN")
            elif connection.dialect.name == "postgresql":
                connection = connection.execution_options(isolation_level="REPEATABLE READ")
            else:
                raise ValueError("Unsupported persistence backend")
            yield connection

    def migrate(self):
        """Test-only schema setup; deployment uses versioned Alembic migrations."""
        if not self.url.startswith("sqlite:"):
            raise ValueError("Use alembic upgrade head for PostgreSQL")
        # Register tables declared outside models.py before creating the shared metadata.
        from packages.persistence import (ats_compatibility, profile_section_recommendations,
                                         resume_impact, resume_outcomes, resume_workspace,
                                         job_decision_briefs)  # noqa: F401

        # Python's legacy SQLite transaction control does not implicitly begin
        # a transaction for DDL. Explicitly batch the fixture schema so each
        # table/index does not require its own durable commit. Keep the same
        # journal and foreign-key settings, restore synchronous before the
        # connection is reused, and preserve atomic rollback of partial DDL.
        # Only this throwaway fixture schema commit skips durable fsync: under
        # CI disk contention its fsync can exceed the production 5s database
        # network bound (issue #2391). Test data commits keep normal
        # synchronous durability; production bounds are unchanged.
        with self.engine.connect() as connection:
            raw = connection.connection.driver_connection
            previous_synchronous = raw.execute("PRAGMA synchronous").fetchone()[0]
            raw.execute("PRAGMA synchronous=OFF")
            try:
                with connection.begin():
                    connection.exec_driver_sql("BEGIN")
                    m.metadata.create_all(connection)
            finally:
                if not connection.invalidated:
                    if int(previous_synchronous) == 1:
                        raw.execute("PRAGMA synchronous=NORMAL")
                    elif int(previous_synchronous) == 2:
                        raw.execute("PRAGMA synchronous=FULL")
                    elif int(previous_synchronous) == 3:
                        raw.execute("PRAGMA synchronous=EXTRA")
                    else:
                        raw.execute("PRAGMA synchronous=OFF")

    @staticmethod
    def _business_tables():
        return sorted((table for table in m.metadata.tables.values() if table is not m.workspace_identity),
                      key=lambda table: table.name)

    @staticmethod
    def _workspace_snapshot(connection):
        digest = hashlib.sha256(b"MJobs workspace snapshot v1\0")
        counts = {}
        for table in Store._business_tables():
            count = 0
            digest.update(table.name.encode("utf-8") + b"\0")
            for row in connection.execute(select(table).order_by(table.c.id)).mappings():
                digest.update(json.dumps(dict(row), sort_keys=True, default=str, ensure_ascii=False,
                                         separators=(",", ":")).encode("utf-8") + b"\0")
                count += 1
            counts[table.name] = count
        return {"fingerprint": digest.hexdigest(), "counts": counts}

    def workspace_status(self):
        """Return a sanitized inventory and fingerprint for explicit legacy review."""
        with self.engine.connect() as connection:
            row = connection.execute(select(m.workspace_identity).where(
                m.workspace_identity.c.id == "workspace")).mappings().one_or_none()
            snapshot = self._workspace_snapshot(connection)
        return {"state": "ACTIVE" if row else "UNBOUND", "operation_mode": row["operation_mode"] if row else None,
                **snapshot}

    def adopt_legacy_workspace_mode(self, mode, expected_fingerprint):
        """Bind reviewed legacy data only when its complete snapshot still matches."""
        mode = parse_operation_mode(mode)
        if not isinstance(expected_fingerprint, str) or len(expected_fingerprint) != 64 or any(
                character not in "0123456789abcdef" for character in expected_fingerprint.lower()):
            raise ValueError("Expected a 64-character workspace snapshot fingerprint")
        with self.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text("SET LOCAL lock_timeout = '10s'"))
                connection.execute(text("SELECT pg_advisory_xact_lock(73041516369901)"))
                for table in self._business_tables():
                    connection.execute(text(f'LOCK TABLE "{table.name}" IN SHARE MODE'))
            elif connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                raise ValueError("Unsupported persistence backend")
            if connection.execute(select(m.workspace_identity.c.id).where(
                    m.workspace_identity.c.id == "workspace")).first():
                raise WorkspaceModeError("WORKSPACE_ALREADY_BOUND", "Database already has a durable operation mode")
            snapshot = self._workspace_snapshot(connection)
            if snapshot["fingerprint"] != expected_fingerprint.lower():
                raise WorkspaceModeError("WORKSPACE_SNAPSHOT_CHANGED", "Legacy data changed after inspection; inspect again before binding")
            upsert(connection, m.workspace_identity, {"id": "workspace", "operation_mode": mode, "bound_at": now()})
            return {"state": "ACTIVE", "operation_mode": mode, **snapshot}

    def bind_workspace_mode(self, mode):
        """Bind an empty database once; never infer a legacy database's mode."""
        mode = parse_operation_mode(mode)
        with self.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text("SELECT pg_advisory_xact_lock(73041516369901)"))
            elif connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                raise ValueError("Unsupported persistence backend")
            row = connection.execute(select(m.workspace_identity).where(
                m.workspace_identity.c.id == "workspace")).mappings().one_or_none()
            if row is None:
                for table in m.metadata.sorted_tables:
                    if table is not m.workspace_identity and connection.execute(
                            select(table.c.id).limit(1)).first():
                        raise WorkspaceModeError("WORKSPACE_MODE_UNBOUND",
                            "Existing data has no durable operation-mode identity; preserve it for review and use a separate Compose project")
                upsert(connection, m.workspace_identity, {"id": "workspace", "operation_mode": mode, "bound_at": now()})
                row = connection.execute(select(m.workspace_identity).where(
                    m.workspace_identity.c.id == "workspace")).mappings().one()
            if row["operation_mode"] != mode:
                raise WorkspaceModeError("WORKSPACE_MODE_MISMATCH",
                    f"Database is bound to {row['operation_mode']}; requested {mode}. Use a separate Compose project")
            return dict(row)

    def assert_workspace_mode(self, mode):
        """Read-only guard before claiming an operation or exposing data."""
        mode = parse_operation_mode(mode)
        with self.engine.connect() as connection:
            row = connection.execute(select(m.workspace_identity.c.operation_mode).where(
                m.workspace_identity.c.id == "workspace")).scalar_one_or_none()
        if row is None:
            raise WorkspaceModeError("WORKSPACE_MODE_UNBOUND", "Database has no durable operation-mode identity")
        if row != mode:
            raise WorkspaceModeError("WORKSPACE_MODE_MISMATCH",
                f"Database is bound to {row}; requested {mode}. Use a separate Compose project")

    def save_profile(self, profile, expected_version=None, require_expected_version=False,
                     expected_automation_version=None):
        if not all(isinstance(profile.get(field), str) and profile[field].strip() for field in ("id", "name", "email")):
            raise ValueError("Profile identity/contact fields are required")
        if not isinstance(profile.get("facts"), list) or len(profile["facts"]) > 200:
            raise ValueError("Provide up to 200 explicit career facts")
        profile = dict(profile)
        # Older clients omit these fields. Preserve existing values on their updates.
        with self.engine.connect() as connection:
            current = connection.execute(select(m.profiles.c.version).where(m.profiles.c.id == profile['id'])).scalar_one_or_none()
        if current is not None and require_expected_version and expected_version is None:
            raise ProfileVersionConflict("Profile version is required for updates; reload before saving")
        if expected_version is not None and expected_version != current:
            raise ProfileVersionConflict("Profile changed since this editor was loaded; reload before saving")
        previous = self.profile(profile['id']) if current else {}
        profile['contact'] = ContactDetails.model_validate(profile.get('contact', previous.get('contact', {}))).model_dump()
        # Pre-existing clients may omit Lever entirely. Preserve its stored grant or
        # revocation rather than silently defaulting it on every legacy profile save.
        previous_preferences = previous.get('preferences', {})
        incoming_preferences = profile.get('preferences', previous_preferences)
        automation_switches_supplied = (
            isinstance(incoming_preferences, dict)
            and 'automation_switches' in incoming_preferences
        )
        # An older client may edit other preferences while this setting is off.
        if ('form_preparation_enabled' not in incoming_preferences
                and 'form_preparation_enabled' in previous_preferences):
            incoming_preferences = {
                **incoming_preferences,
                'form_preparation_enabled': previous_preferences['form_preparation_enabled'],
            }
        if ('application_channel_policy' not in incoming_preferences
                and 'application_channel_policy' in previous_preferences):
            incoming_preferences = {
                **incoming_preferences,
                'application_channel_policy': previous_preferences['application_channel_policy'],
            }
        if ('automation_switches' not in incoming_preferences
                and 'automation_switches' in previous_preferences):
            incoming_preferences = {
                **incoming_preferences,
                'automation_switches': previous_preferences['automation_switches'],
            }
        # A client that does not know the legal declarations must not erase them.
        # Withdrawal is explicit: send an empty string.
        preserved = {field: previous_preferences[field] for field in LEGAL_DECLARATION_FIELDS
                     if field not in incoming_preferences and field in previous_preferences}
        if preserved:
            incoming_preferences = {**incoming_preferences, **preserved}
        if ('application_rules' not in incoming_preferences
                and 'application_rules' in previous_preferences):
            incoming_preferences = {
                **incoming_preferences,
                'application_rules': previous_preferences['application_rules'],
            }
        if ('source_submission_policy' not in incoming_preferences
                and 'source_submission_policy' in previous_preferences):
            incoming_preferences = {
                **incoming_preferences,
                'source_submission_policy': previous_preferences[
                    'source_submission_policy'
                ],
            }
        incoming_discovery = incoming_preferences.get('company_discovery', {})
        previous_discovery = previous_preferences.get('company_discovery') or {}
        if ('lever_employer_verification' not in incoming_discovery
                and 'lever_employer_verification' in previous_discovery):
            incoming_preferences = dict(incoming_preferences)
            incoming_discovery = dict(incoming_discovery)
            incoming_discovery['lever_employer_verification'] = previous_discovery['lever_employer_verification']
            incoming_preferences['company_discovery'] = incoming_discovery
        profile['preferences'] = JobPreferences.model_validate(incoming_preferences).model_dump()
        from packages.domain.employer_verification import normalize_activation
        from packages.domain.lever_employer_verification import normalize_lever_activation
        discovery = profile['preferences']['company_discovery']
        discovery['employer_verification'] = normalize_activation(
            discovery['employer_verification'], previous_discovery.get('employer_verification'),
            company_discovery_enabled=discovery['company_discovery_enabled'],
        )
        discovery['lever_employer_verification'] = normalize_lever_activation(
            discovery['lever_employer_verification'], previous_discovery.get('lever_employer_verification'),
            company_discovery_enabled=discovery['company_discovery_enabled'],
        )
        preferences_changed = current is not None and previous.get('preferences', {}) != profile['preferences']
        verified = [Fact(**{key: row[key] for key in ("id", "text", "source", "verified", "user_approved", "confidence")}) for row in profile["facts"]]
        if len({fact.id for fact in verified}) != len(verified):
            raise ValueError("Duplicate fact identity")
        answers = profile.get("answers", previous.get("answers", []))
        if not isinstance(answers, list) or len(answers) > 200:
            raise ValueError("Provide up to 200 reusable answers")
        old_answers = {row["id"]: row for row in previous.get("answers", [])}
        normalized_answers = []
        for answer in answers:
            if not isinstance(answer, dict):
                raise ValueError("Reusable answers must be objects")
            validated = {key: answer[key] for key in ("id", "text", "source", "verified", "user_approved", "confidence")}
            Fact(**validated)
            if answer.get("question") is not None:
                if not isinstance(answer["question"], str) or not answer["question"].strip() or len(answer["question"]) > 2000:
                    raise ValueError("Reusable answer questions must be nonempty and at most 2000 characters")
                validated["question"] = answer["question"]
            old = old_answers.get(validated["id"])
            substantive = ("question", "text", "source", "confidence")
            if old and any(old.get(key) != validated.get(key) for key in substantive):
                validated["verified"] = False
                validated["user_approved"] = False
            normalized_answers.append(validated)
        answers = normalized_answers
        profile["answers"] = answers
        version = identity(profile)
        if current is not None and (self._profile_version_projection(previous)
                                    == self._profile_version_projection(profile)):
            # The read model contains generated fact IDs and version metadata.
            # A no-op round trip must not revoke an already staged Lever intent.
            version = current
        same_match_inputs = bool(current) and self._match_input_projection(previous) == self._match_input_projection(profile)
        with self.engine.begin() as connection:
            lock_profile_advisory(connection, profile["id"])
            if current is not None:
                # Atomic compare-and-lock prevents an overlapping full-profile
                # save from committing a snapshot based on an older approval.
                claimed = connection.execute(update(m.profiles).where(
                    m.profiles.c.id == profile['id'], m.profiles.c.version == current,
                ).values(version=current))
                if claimed.rowcount != 1:
                    raise ProfileVersionConflict("Profile changed while this save was being prepared; reload before saving")
                if expected_automation_version is not None or (
                        expected_version is not None and automation_switches_supplied):
                    from services.automation.global_switches import automation_switches_version
                    contact = connection.execute(select(m.profile_versions.c.contact).where(
                        m.profile_versions.c.id == identity(profile["id"], current),
                    )).scalar_one_or_none()
                    preferences = contact.get("preferences") if isinstance(contact, dict) else {}
                    current_switches = (
                        preferences.get("automation_switches")
                        if isinstance(preferences, dict) else {}
                    )
                    stored_switches = AutomationGlobalSwitches.model_validate(
                        current_switches or {},
                    ).model_dump()
                    if expected_automation_version is not None:
                        if automation_switches_version(
                                profile["id"], current, stored_switches,
                        ) != expected_automation_version:
                            raise ProfileVersionConflict(
                                "Automation switches changed; reload before saving",
                            )
                    elif stored_switches != profile['preferences']['automation_switches']:
                        raise ProfileVersionConflict(
                            "Automation switches changed; reload before saving",
                        )
            profile_row = {"id": profile["id"], "name": profile["name"], "email": profile["email"], "version": version}
            if current is None:
                # Absence was observed before this transaction. Another creator
                # may have committed since then; never turn creation into an
                # unversioned overwrite of that newly durable profile.
                insert = {"postgresql": postgres_insert, "sqlite": sqlite_insert}[connection.dialect.name]
                created = connection.execute(insert(m.profiles).values(**profile_row)
                    .on_conflict_do_nothing(index_elements=[m.profiles.c.id])
                    .returning(m.profiles.c.id)).scalar_one_or_none()
                # INSERT rowcount can be unavailable (-1) with psycopg.
                # A returned identity distinguishes creation from a conflict.
                if created is None:
                    raise ProfileVersionConflict("Profile was created while this save was being prepared; reload before saving")
            else:
                upsert(connection, m.profiles, profile_row, replace=True)
            if len({answer["id"] for answer in answers}) != len(answers):
                raise ValueError("Duplicate approved answer identity")
            upsert(connection, m.profile_versions, {"id": identity(profile["id"], version), "profile_id": profile["id"], "version": version,
                   "contact": {"name": profile["name"], "email": profile["email"],
                               "contact": profile['contact'], "preferences": profile['preferences']}, "answers": answers},
                   replace=True)
            # A queued Lever intent is bound to an exact profile version and
            # independent opt-in. Invalidate old intent rows in the same commit
            # as any profile change; no worker consumes the ledger yet.
            if current is not None and current != version:
                connection.execute(update(m.lever_bootstrap_pending_intents).where(
                    m.lever_bootstrap_pending_intents.c.profile_id == profile['id'],
                    m.lever_bootstrap_pending_intents.c.profile_version != version,
                    m.lever_bootstrap_pending_intents.c.state == 'PENDING',
                ).values(state='REVOKED'))
            for row, fact in zip(profile["facts"], verified):
                data = asdict(fact)
                data.update(id=identity(profile["id"], version, fact.id), fact_id=fact.id,
                            kind=row.get("kind", "skill"), profile_id=profile["id"], version=version)
                upsert(connection, m.facts, data)
            if same_match_inputs and previous["version"] != version:
                prior_matches = connection.execute(select(m.matches).where(
                    m.matches.c.profile_id == profile["id"],
                    m.matches.c.profile_version == previous["version"])).mappings().all()
                for row in prior_matches:
                    data = dict(row)
                    data.update(id=identity(row["job_id"], profile["id"], version), profile_version=version)
                    upsert(connection, m.matches, data)
                if prior_matches:
                    self._audit(connection, profile["id"], "MATCHES_SNAPSHOT_REBOUND",
                                {"from_profile_version": previous["version"], "to_profile_version": version,
                                 "count": len(prior_matches)})
            # The profile row lock serializes writers, so a monotonic save
            # sequence provides durable ordering even when the wall clock moves
            # backward. Legacy receipts without a sequence remain unordered.
            prior_saves = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == profile["id"],
                m.audit.c.action == "PROFILE_SAVED",
            )).scalars()
            save_sequence = 1 + max(
                (payload.get("save_sequence", 0)
                 for payload in prior_saves
                 if isinstance(payload, dict)
                 and type(payload.get("save_sequence")) is int
                 and payload["save_sequence"] > 0),
                default=0,
            )
            self._audit(connection, profile["id"], "PROFILE_SAVED", {
                "version": version, "save_sequence": save_sequence,
            })
            if preferences_changed:
                self._audit(connection, profile["id"], "SETTING_CHANGED", {})
        return version

    @staticmethod
    def _profile_version_projection(profile):
        # Compare durable user input, not generated snapshot/version fields.
        fact_fields = ('text', 'source', 'verified', 'user_approved', 'confidence')
        facts = [dict(id=row.get('fact_id', row.get('id')),
                      kind=row.get('kind', 'skill'),
                      **{key: row.get(key) for key in fact_fields})
                 for row in profile.get('facts', [])]
        facts.sort(key=lambda row: row['id'])
        answer_fields = ('id', 'question', 'text', 'source', 'verified',
                         'user_approved', 'confidence')
        answers = [{key: row.get(key) for key in answer_fields}
                   for row in profile.get('answers', [])]
        answers.sort(key=lambda row: row['id'])
        preferences = dict(profile.get('preferences') or {})
        preferences.pop('automation_switches', None)
        return {'name': profile['name'], 'email': profile['email'],
                'contact': profile.get('contact'),
                'preferences': preferences,
                'facts': facts, 'answers': answers}

    @staticmethod
    def _match_input_projection(profile):
        facts = [{
            "id": row.get("fact_id", row.get("id")),
            "kind": row.get("kind", "skill"),
            "text": row["text"],
            "source": row["source"],
            "verified": row["verified"],
            "user_approved": row["user_approved"],
            "confidence": row["confidence"],
        } for row in profile.get("facts", [])]
        facts.sort(key=lambda row: row["id"])
        # Document exclusions, local preparation and legal declarations do not
        # affect job relevance.
        ignored = {"avoid_terms", "form_preparation_enabled",
                   "application_channel_policy", "application_rules",
                   *LEGAL_DECLARATION_FIELDS}
        stored_preferences = profile.get("preferences", {})
        if not isinstance(stored_preferences, dict):
            raise ValueError("Stored profile preferences must be a mapping")
        preferences = {key: value for key, value in stored_preferences.items()
                      if key not in ignored}
        return {"facts": facts, "preferences": preferences}

    def profile(self, profile_id, version=None, connection=None):
        if connection is not None:
            return self._profile_on(connection, profile_id, version)
        with self.engine.connect() as owned_connection:
            return self._profile_on(owned_connection, profile_id, version)

    @staticmethod
    def _profile_on(connection, profile_id, version=None):
        from packages.persistence.profile_records import (
            CareerFactRecord, CareerProfileRecord, ProfileVersionRecord, snapshot,
        )

        # Core callers can hold locks, a snapshot or uncommitted writes. Explicit
        # Connection ownership also preserves the existing autobegin behavior
        # for an idle caller. Closing this read Session must not end that scope.
        if not connection.in_transaction():
            connection.begin()
        with Session(bind=connection, autoflush=False, expire_on_commit=False,
                     join_transaction_mode="rollback_only") as session:
            record = session.scalars(select(CareerProfileRecord).where(
                CareerProfileRecord.id == profile_id)).one()
            data = snapshot(record)
            data["version"] = version or data["version"]
            saved = session.scalars(select(ProfileVersionRecord).where(
                ProfileVersionRecord.id == identity(profile_id, data["version"]),
                ProfileVersionRecord.profile_id == profile_id)).one()
            values = snapshot(saved)
            data.update(values["contact"])
            data.setdefault('contact', ContactDetails().model_dump())
            if 'preferences' in data and not isinstance(data['preferences'], dict):
                raise ValueError("Stored profile preferences must be a mapping")
            data.setdefault('preferences', JobPreferences().model_dump())
            data['preferences'].setdefault('form_preparation_enabled', True)
            data['preferences'].setdefault(
                'source_submission_policy',
                JobPreferences().source_submission_policy.model_dump(),
            )
            data["answers"] = values["answers"]
            data["facts"] = [snapshot(fact) for fact in session.scalars(
                select(CareerFactRecord).where(CareerFactRecord.profile_id == profile_id,
                                              CareerFactRecord.version == data["version"]))]
            return data

    def profiles(self):
        with self.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.profiles).order_by(m.profiles.c.name)).mappings()]

    def ai_task_settings(self, profile_id, *, connection=None):
        """Read non-secret selections for an existing profile in the caller's snapshot if supplied."""
        # Restored legacy backups may replay task rows whose names are no
        # longer part of the current AI task contract. Keep those rows
        # archived in persistence, but never surface them as active task
        # selections or let them block well-formed task configurations.
        from services.ai.tasks import AI_TASKS
        with (self.engine.connect() if connection is None else nullcontext(connection)) as connection:
            self.profile(profile_id, connection=connection)
            rows = connection.execute(
                select(m.ai_task_settings.c.task, m.ai_task_settings.c.provider,
                       m.ai_task_settings.c.model)
                .where(m.ai_task_settings.c.profile_id == profile_id)
                .order_by(m.ai_task_settings.c.task)
            ).mappings()
            return {row["task"]: {"provider": row["provider"], "model": row["model"]}
                    for row in rows if row["task"] in AI_TASKS}

    def save_ai_task_settings(self, profile_id, selections):
        """Persist a validated task-keyed mapping atomically for one profile."""
        from services.ai.tasks import AI_TASKS
        self.profile(profile_id)
        if not isinstance(selections, dict):
            raise ValueError("AI_TASK_CONFIG_INVALID")
        with self.engine.begin() as connection:
            insert = {"postgresql": postgres_insert, "sqlite": sqlite_insert}.get(connection.dialect.name)
            if insert is None:
                raise ValueError("Unsupported persistence backend")
            if connection.dialect.name == "postgresql":
                # Lock the profile before reading settings: a first save has no
                # setting rows to lock and concurrent inserts share both keys.
                # NO KEY UPDATE serializes saves without blocking FK readers.
                connection.execute(select(m.profiles.c.id).where(
                    m.profiles.c.id == profile_id).with_for_update(key_share=True)).scalar_one()
            timestamp = now()
            current_rows = connection.execute(
                select(m.ai_task_settings.c.task, m.ai_task_settings.c.provider,
                       m.ai_task_settings.c.model)
                .where(m.ai_task_settings.c.profile_id == profile_id)
            ).mappings()
            current = {
                row["task"]: {"provider": row["provider"], "model": row["model"]}
                for row in current_rows
            }
            changed = False
            for task, selection in selections.items():
                if not isinstance(task, str):
                    raise ValueError("AI_TASK_CONFIG_INVALID")
                if task not in AI_TASKS:
                    # Archived legacy rows are retain-only; stale replay of
                    # their keys must not rewrite stored old settings or
                    # displace current task selections.
                    continue
                if (not isinstance(selection, dict)
                        or set(selection) != {"provider", "model"}):
                    raise ValueError("AI_TASK_CONFIG_INVALID")
                effective_current = current.get(
                    task, {"provider": "disabled", "model": None})
                changed = changed or selection != effective_current
                statement = insert(m.ai_task_settings).values(
                    id=identity(profile_id, task), profile_id=profile_id, task=task,
                    provider=selection["provider"], model=selection["model"],
                    updated_at=timestamp,
                )
                # Restores remap row IDs. The logical setting is still identified
                # by profile/task; preserve its existing ID when saving again.
                connection.execute(statement.on_conflict_do_update(
                    index_elements=[m.ai_task_settings.c.profile_id, m.ai_task_settings.c.task],
                    set_={"provider": selection["provider"], "model": selection["model"],
                          "updated_at": timestamp},
                ))
            if changed:
                self._audit(connection, profile_id, "SETTING_CHANGED", {})
        return self.ai_task_settings(profile_id)

    def provider_credentials(self, profile_id):
        """Return credential metadata only; encrypted values stay in the store boundary."""
        self.profile(profile_id)
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(m.provider_credentials.c.provider, m.provider_credentials.c.created_at,
                       m.provider_credentials.c.updated_at, m.provider_credentials.c.last_tested_at,
                       m.provider_credentials.c.last_test_status, m.provider_credentials.c.rotation_count)
                .where(m.provider_credentials.c.profile_id == profile_id)
                .order_by(m.provider_credentials.c.provider)
            ).mappings()
            return [dict(row, configured=True, masked="********") for row in rows]

    def encrypted_provider_credential(self, profile_id, provider):
        """Return ciphertext only to the server-side credential service."""
        self.profile(profile_id)
        with self.engine.connect() as connection:
            row = connection.execute(select(m.provider_credentials.c.encrypted_secret).where(
                m.provider_credentials.c.profile_id == profile_id,
                m.provider_credentials.c.provider == provider)).first()
        return row[0] if row else None

    def save_provider_credential(self, profile_id, provider, encrypted_secret):
        """Insert or rotate one encrypted profile/provider credential atomically."""
        if not isinstance(encrypted_secret, bytes) or not encrypted_secret:
            raise ValueError("CREDENTIAL_INPUT_INVALID")
        self.profile(profile_id)
        timestamp = now()
        credential_id = identity(profile_id, provider)
        with self.engine.begin() as connection:
            existing = connection.execute(select(m.provider_credentials).where(
                m.provider_credentials.c.profile_id == profile_id,
                m.provider_credentials.c.provider == provider)).mappings().one_or_none()
            upsert(connection, m.provider_credentials, {
                "id": credential_id,
                "profile_id": profile_id,
                "provider": provider,
                "encrypted_secret": encrypted_secret,
                "created_at": existing["created_at"] if existing else timestamp,
                "updated_at": timestamp,
                "last_tested_at": None,
                "last_test_status": "NOT_TESTED",
                "rotation_count": int(existing["rotation_count"] + 1) if existing else 0,
            }, replace=True)
        return next(item for item in self.provider_credentials(profile_id) if item["provider"] == provider)

    def record_provider_credential_test(self, profile_id, provider, status):
        """Persist only a bounded result code and timestamp from a connection check."""
        if status not in ("CONNECTED", "FAILED"):
            raise ValueError("CREDENTIAL_TEST_RESULT_INVALID")
        timestamp = now()
        with self.engine.begin() as connection:
            result = connection.execute(update(m.provider_credentials).where(
                m.provider_credentials.c.profile_id == profile_id,
                m.provider_credentials.c.provider == provider).values(
                    last_tested_at=timestamp, last_test_status=status))
            if result.rowcount != 1:
                return None
        return next(item for item in self.provider_credentials(profile_id) if item["provider"] == provider)

    def delete_provider_credential(self, profile_id, provider):
        """Delete a credential for its owning profile without returning ciphertext."""
        self.profile(profile_id)
        with self.engine.begin() as connection:
            result = connection.execute(m.provider_credentials.delete().where(
                m.provider_credentials.c.profile_id == profile_id,
                m.provider_credentials.c.provider == provider))
        return result.rowcount == 1

    def gmail_credential(self, profile_id):
        """Return only masked Gmail connection metadata for one profile."""
        self.profile(profile_id)
        with self.engine.connect() as connection:
            row = connection.execute(select(
                m.profile_gmail_credentials.c.created_at,
                m.profile_gmail_credentials.c.updated_at,
            ).where(m.profile_gmail_credentials.c.profile_id == profile_id)).mappings().one_or_none()
        if row is None:
            return {"profile_id": profile_id, "configured": False}
        return {"profile_id": profile_id, "configured": True, "masked": "********",
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def encrypted_gmail_refresh_token(self, profile_id):
        """Return encrypted mailbox material only to the server-side mailbox service."""
        self.profile(profile_id)
        with self.engine.connect() as connection:
            return connection.execute(select(
                m.profile_gmail_credentials.c.encrypted_refresh_token,
            ).where(m.profile_gmail_credentials.c.profile_id == profile_id)).scalar_one_or_none()

    def save_gmail_refresh_token(self, profile_id, encrypted_refresh_token):
        if not isinstance(encrypted_refresh_token, bytes) or not encrypted_refresh_token:
            raise ValueError("GMAIL_CREDENTIAL_INVALID")
        self.profile(profile_id)
        timestamp = now()
        with self.engine.begin() as connection:
            existing = connection.execute(select(m.profile_gmail_credentials).where(
                m.profile_gmail_credentials.c.profile_id == profile_id)).mappings().one_or_none()
            upsert(connection, m.profile_gmail_credentials, {
                "id": existing["id"] if existing else identity("profile-gmail", profile_id),
                "profile_id": profile_id,
                "encrypted_refresh_token": encrypted_refresh_token,
                "created_at": existing["created_at"] if existing else timestamp,
                "updated_at": timestamp,
            }, replace=True)
        return self.gmail_credential(profile_id)

    def delete_gmail_refresh_token(self, profile_id):
        self.profile(profile_id)
        with self.engine.begin() as connection:
            result = connection.execute(m.profile_gmail_credentials.delete().where(
                m.profile_gmail_credentials.c.profile_id == profile_id))
        return result.rowcount == 1

    def record_gmail_verification_scan(self, profile_id, application_id,
                                       headers_scanned, candidates_found):
        """Append value-free counts only after confirming profile/application ownership."""
        if (type(headers_scanned) is not int or not 0 <= headers_scanned <= 10
                or type(candidates_found) is not int or not 0 <= candidates_found <= 10):
            raise ValueError("GMAIL_SCAN_AUDIT_INVALID")
        with self.engine.begin() as connection:
            application = connection.execute(select(m.applications.c.profile_id).where(
                m.applications.c.id == application_id)).scalar_one_or_none()
            if application != profile_id:
                raise NoResultFound()
            connection.execute(m.audit.insert().values(
                id=uuid4().hex,
                entity_id=application_id,
                action="GMAIL_VERIFICATION_SCAN",
                payload={"provider": "gmail", "headers_scanned": headers_scanned,
                         "candidates_found": candidates_found},
                timestamp=now(),
            ))

    def ai_cost_policy(self, profile_id):
        """Return the explicitly stored funnel policy for one profile, if set."""
        self.profile(profile_id)
        with self.engine.connect() as connection:
            row = connection.execute(
                select(m.ai_cost_policies).where(
                    m.ai_cost_policies.c.profile_id == profile_id)
            ).mappings().first()
        if row is None:
            return None
        return {key: row[key] for key in (
            "minimum_score", "max_input_candidates", "max_ai_candidates",
            "max_document_candidates")}

    def save_ai_cost_policy(self, profile_id, policy):
        """Persist deterministic AI-work limits atomically for one profile."""
        self.profile(profile_id)
        fields = ("minimum_score", "max_input_candidates", "max_ai_candidates",
                  "max_document_candidates")
        if not isinstance(policy, dict) or set(policy) != set(fields):
            raise ValueError("AI_FUNNEL_POLICY_INVALID")
        values = {key: policy[key] for key in fields}
        with self.engine.begin() as connection:
            row = connection.execute(select(m.ai_cost_policies).where(
                m.ai_cost_policies.c.profile_id == profile_id).with_for_update()
            ).mappings().one_or_none()
            current = ({key: row[key] for key in fields} if row is not None else {
                "minimum_score": 75,
                "max_input_candidates": 5000,
                "max_ai_candidates": 75,
                "max_document_candidates": 20,
            })
            upsert(connection, m.ai_cost_policies, {
                "id": identity(profile_id, "ai-cost-policy"),
                "profile_id": profile_id,
                **values,
                "updated_at": now(),
            }, replace=True)
            if values != current:
                self._audit(connection, profile_id, "SETTING_CHANGED", {})
        return values

    def save_ai_evaluation_run(self, profile_id, profile_version, policy,
                               task_provider, task_model, evaluations, *, connection=None, run_id=None,
                               job_fingerprints=None):
        """Atomically persist bounded advisory evaluations for the profile snapshot."""
        policy_fields = {"minimum_score", "max_input_candidates", "max_ai_candidates",
                         "max_document_candidates"}
        if (not isinstance(profile_version, str) or not profile_version
                or not isinstance(policy, dict) or set(policy) != policy_fields
                or any(type(value) is not int for value in policy.values())
                or not 0 <= policy["minimum_score"] <= 100
                or not 1 <= policy["max_input_candidates"] <= 100000
                or not 0 <= policy["max_ai_candidates"] <= 75
                or not 0 <= policy["max_document_candidates"] <= min(20, policy["max_ai_candidates"])
                or not isinstance(task_provider, str) or not task_provider or len(task_provider) > 64
                or not isinstance(task_model, str) or not task_model or len(task_model) > 128
                or not isinstance(evaluations, list) or len(evaluations) > 75):
            raise ValueError("AI_EVALUATION_INPUT_INVALID")
        values = []
        seen_job_ids = set()
        for item in evaluations:
            if not isinstance(item, dict) or set(item) != {
                    "job_id", "title", "company", "deterministic_score", "category", "rationale"}:
                raise ValueError("AI_EVALUATION_INPUT_INVALID")
            if (not isinstance(item["job_id"], str) or not item["job_id"]
                    or len(item["job_id"]) > 200 or item["job_id"] in seen_job_ids
                    or not isinstance(item["title"], str) or len(item["title"]) > 512
                    or not isinstance(item["company"], str) or len(item["company"]) > 512
                    or type(item["deterministic_score"]) is not int
                    or not 0 <= item["deterministic_score"] <= 100
                    or item["category"] not in ("STRONG", "REVIEW", "WEAK")
                    or not isinstance(item["rationale"], str)
                    or not item["rationale"].strip() or len(item["rationale"]) > 1000):
                raise ValueError("AI_EVALUATION_INPUT_INVALID")
            seen_job_ids.add(item["job_id"])
            values.append(item)
        if job_fingerprints is not None and (
                not isinstance(job_fingerprints, dict) or set(job_fingerprints) != seen_job_ids):
            raise ValueError("AI_EVALUATION_INPUT_INVALID")

        run_id = run_id or identity(profile_id, "ai-evaluation-run", uuid4().hex)
        created_at = now()
        with (self.engine.begin() if connection is None else nullcontext(connection)) as connection:
            current_version = connection.execute(
                select(m.profiles.c.version).where(m.profiles.c.id == profile_id)
                .with_for_update()
            ).scalar_one()
            if current_version != profile_version:
                raise ValueError("AI_EVALUATION_PROFILE_CHANGED")
            if job_fingerprints is not None:
                from services.ai.input_freshness import require_current
                require_current(connection, job_fingerprints)
            upsert(connection, m.ai_evaluation_runs, {
                "id": run_id,
                "profile_id": profile_id,
                "profile_version": profile_version,
                "policy": policy,
                "task_provider": task_provider,
                "task_model": task_model,
                "evaluated_candidate_count": len(values),
                "created_at": created_at,
            })
            for item in values:
                upsert(connection, m.ai_job_evaluations, {
                    "id": identity(run_id, item["job_id"]),
                    "run_id": run_id,
                    "profile_id": profile_id,
                    "job_id": item["job_id"],
                    "title": item["title"],
                    "company": item["company"],
                    "deterministic_score": item["deterministic_score"],
                    "category": item["category"],
                    "rationale": item["rationale"],
                    "job_fingerprint": (job_fingerprints or {}).get(item["job_id"]),
                    "created_at": created_at,
                })
        return {"run_id": run_id, "profile_version": profile_version,
                "policy": policy, "task_provider": task_provider,
                "task_model": task_model,
                "evaluated_candidate_count": len(values), "created_at": created_at}

    def ai_evaluation_history(self, profile_id, limit=20, *, run_id=None):
        """Read the newest persisted advisory evaluations for one profile."""
        profile = self.profile(profile_id)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("AI_EVALUATION_HISTORY_LIMIT_INVALID")
        with self.engine.connect() as connection:
            runs = [dict(row) for row in connection.execute(
                select(m.ai_evaluation_runs).where(
                    m.ai_evaluation_runs.c.profile_id == profile_id,
                    m.ai_evaluation_runs.c.id == run_id if run_id is not None else True,
                ).order_by(m.ai_evaluation_runs.c.created_at.desc(),
                           m.ai_evaluation_runs.c.id.desc()).limit(limit)
            ).mappings()]
            if not runs:
                return []
            run_ids = [row["id"] for row in runs]
            evaluations = [dict(row) for row in connection.execute(
                select(m.ai_job_evaluations).where(
                    m.ai_job_evaluations.c.profile_id == profile_id,
                    m.ai_job_evaluations.c.run_id.in_(run_ids),
                ).order_by(m.ai_job_evaluations.c.deterministic_score.desc(),
                           m.ai_job_evaluations.c.id)
            ).mappings()]
            from services.ai.input_freshness import current_fingerprints
            fingerprints = current_fingerprints(connection, list({row['job_id'] for row in evaluations}))
            reviewed = {(row["run_id"], row["job_id"]) for row in connection.execute(
                select(m.ai_document_reviews.c.run_id, m.ai_document_reviews.c.job_id).where(
                    m.ai_document_reviews.c.profile_id == profile_id,
                    m.ai_document_reviews.c.run_id.in_(run_ids),
                )
            ).mappings()}
        by_run = {run_id: [] for run_id in run_ids}
        versions = {row['id']: row['profile_version'] for row in runs}
        for row in evaluations:
            input_status = ('UNKNOWN' if not row['job_fingerprint'] else
                            'CURRENT' if fingerprints.get(row['job_id']) == row['job_fingerprint'] else 'STALE')
            if versions[row['run_id']] != profile['version']:
                input_status = 'STALE'
            by_run[row["run_id"]].append({key: row[key] for key in (
                "job_id", "title", "company", "deterministic_score", "category", "rationale")}
                | {"document_reviewed": (row["run_id"], row["job_id"]) in reviewed,
                   "input_status": input_status})
        return [{
            "run_id": row["id"],
            "profile_version": row["profile_version"],
            "policy": row["policy"],
            "task_provider": row["task_provider"],
            "task_model": row["task_model"],
            "evaluated_candidate_count": row["evaluated_candidate_count"],
            "created_at": row["created_at"],
            "evaluations": by_run[row["id"]],
        } for row in runs]

    def review_ai_document_candidates(self, profile_id, run_id, job_ids):
        """Persist explicit review for at most the run's document-candidate cap."""
        if (not isinstance(run_id, str) or not run_id or len(run_id) > 128
                or not isinstance(job_ids, list) or not 1 <= len(job_ids) <= 20
                or any(not isinstance(job_id, str) or not job_id or len(job_id) > 128
                       for job_id in job_ids)
                or len(set(job_ids)) != len(job_ids)):
            raise ValueError("AI_DOCUMENT_REVIEW_INPUT_INVALID")
        reviewed_at = now()
        with self.engine.begin() as connection:
            if connection.dialect.name == 'sqlite':
                connection.exec_driver_sql('BEGIN IMMEDIATE')
            current_version = connection.execute(
                select(m.profiles.c.version).where(m.profiles.c.id == profile_id).with_for_update()
            ).scalar_one()
            run = connection.execute(
                select(m.ai_evaluation_runs).where(
                    m.ai_evaluation_runs.c.id == run_id,
                    m.ai_evaluation_runs.c.profile_id == profile_id,
                ).with_for_update()
            ).mappings().first()
            if run is None:
                raise ValueError("AI_EVALUATION_RUN_NOT_FOUND")
            if current_version != run["profile_version"]:
                raise ValueError("AI_EVALUATION_PROFILE_CHANGED")
            allowed = set(connection.execute(
                select(m.ai_job_evaluations.c.job_id).where(
                    m.ai_job_evaluations.c.profile_id == profile_id,
                    m.ai_job_evaluations.c.run_id == run_id,
                )
            ).scalars())
            if not set(job_ids).issubset(allowed):
                raise ValueError("AI_DOCUMENT_CANDIDATE_NOT_EVALUATED")
            self._require_ai_job_inputs(connection, profile_id, run_id, job_ids)
            existing = set(connection.execute(
                select(m.ai_document_reviews.c.job_id).where(
                    m.ai_document_reviews.c.profile_id == profile_id,
                    m.ai_document_reviews.c.run_id == run_id,
                )
            ).scalars())
            new_ids = set(job_ids) - existing
            cap = int(run["policy"]["max_document_candidates"])
            if len(existing) + len(new_ids) > cap:
                raise ValueError("AI_DOCUMENT_CANDIDATE_LIMIT")
            for job_id in job_ids:
                if job_id in new_ids:
                    upsert(connection, m.ai_document_reviews, {
                        "id": identity(run_id, job_id, "ai-document-review"),
                        "profile_id": profile_id,
                        "run_id": run_id,
                        "job_id": job_id,
                        "reviewed_at": reviewed_at,
                    })
        return {"run_id": run_id, "reviewed_job_ids": job_ids,
                "reviewed_candidate_count": len(existing | set(job_ids)),
                "max_document_candidates": cap}

    def _require_ai_job_inputs(self, connection, profile_id, run_id, job_ids):
        from services.ai.input_freshness import require_current
        fingerprints = {row['job_id']: row['job_fingerprint'] for row in connection.execute(
            select(m.ai_job_evaluations.c.job_id, m.ai_job_evaluations.c.job_fingerprint).where(
                m.ai_job_evaluations.c.profile_id == profile_id,
                m.ai_job_evaluations.c.run_id == run_id,
                m.ai_job_evaluations.c.job_id.in_(job_ids))).mappings()}
        if set(fingerprints) != set(job_ids):
            raise ValueError('AI_DOCUMENT_CANDIDATE_NOT_EVALUATED')
        require_current(connection, fingerprints)

    def require_reviewed_ai_document_candidate(self, profile_id, run_id, job_id, *, connection=None):
        """Guard document preparation against stale, cross-profile, or unreviewed AI runs."""
        with (self.engine.begin() if connection is None else nullcontext(connection)) as connection:
            if connection.dialect.name == 'sqlite' and not connection.connection.driver_connection.in_transaction:
                connection.exec_driver_sql('BEGIN IMMEDIATE')
            current_version = connection.execute(
                select(m.profiles.c.version).where(m.profiles.c.id == profile_id).with_for_update()
            ).scalar_one()
            run = connection.execute(
                select(m.ai_evaluation_runs.c.profile_version).where(
                    m.ai_evaluation_runs.c.id == run_id,
                    m.ai_evaluation_runs.c.profile_id == profile_id,
                )
            ).first()
            if run is None:
                raise ValueError("AI_EVALUATION_RUN_NOT_FOUND")
            if current_version != run.profile_version:
                raise ValueError("AI_EVALUATION_PROFILE_CHANGED")
            reviewed = connection.execute(
                select(m.ai_document_reviews.c.id).where(
                    m.ai_document_reviews.c.profile_id == profile_id,
                    m.ai_document_reviews.c.run_id == run_id,
                    m.ai_document_reviews.c.job_id == job_id,
                )
            ).first()
            if reviewed is None:
                raise ValueError("AI_DOCUMENT_CANDIDATE_NOT_REVIEWED")
            self._require_ai_job_inputs(connection, profile_id, run_id, [job_id])

    def jobs(self, profile_id=None, q="", remote_type=None, provider=None, sort="score", limit=200,
             title="", company="", location="", salary_min=None, salary_max=None,
             salary_period="YEAR", salary_known_only=False, salary_unknown_allowed=None,
             min_match_score=None, experience_level=None, employment_type=None, skill_id=None,
             education_requirement=None, clearance_level=None, posted_after=None, posted_before=None,
             job_source_id=None,
             ats_provider=None, application_link_status=None, application_pipeline_status=None,
             application_capability=None, exclude_company_ids=None, job_ids=None, search_criteria=None,
             row_filter=None, exclude_closed=False, arrangement_basis="STORED", search_at=None,
             connection=None, offset=0, application_registry=None):
        """Query canonical jobs with bounded SQL/Python slicing and deduplicated current matches.

        Offset pagination is stateless across requests: concurrent job inserts,
        deletes, or score updates can shift rows across page boundaries (offset
        drift) until the caller refreshes from page 1.
        """
        if limit is None and job_ids is None:
            raise ValueError("Jobs query without a result limit requires explicit job IDs")
        if type(offset) is not int or offset < 0 or offset > 1_000_000:
            raise ValueError("Jobs query offset must be between 0 and 1000000")
        if limit is None and offset:
            raise ValueError("Jobs query offset requires a result limit")
        # The general Work location facet follows the arrangement displayed
        # in a saved search. Exact remote subtype filters still use source data.
        scoped_arrangement = (remote_type if arrangement_basis == "EVALUATED" and search_criteria is not None
                              and remote_type in {"REMOTE", "HYBRID", "ONSITE", "UNKNOWN"} else None)
        if salary_period not in {"HOUR", "YEAR"}:
            raise ValueError("Salary period must be HOUR or YEAR")
        if type(salary_known_only) is not bool or (salary_unknown_allowed is not None and type(salary_unknown_allowed) is not bool):
            raise ValueError("Salary availability policy must be boolean")
        if salary_known_only and salary_unknown_allowed:
            raise ValueError("Salary cannot require known pay and allow unknown pay simultaneously")
        if application_capability == "":
            application_capability = None
        if application_capability is not None:
            valid_capabilities = {"FIXTURE_ONLY", "UNSUPPORTED", "REVIEW_REQUIRED", "UNKNOWN"}
            if application_capability not in valid_capabilities:
                raise ValueError("application_capability must be a known application capability")
        postgres_newest = sort == "newest" and self.engine.dialect.name == "postgresql"
        connect = self.read_snapshot if postgres_newest else self.engine.connect
        owned_snapshot = connection is None
        with connect() if connection is None else nullcontext(connection) as connection:
            profile = self.profile(profile_id, connection=connection) if profile_id else None
            display_routes = select(m.routes.c.job_id, func.min(m.routes.c.id).label("route_id")).group_by(m.routes.c.job_id).subquery()
            # job_matches has no DB uniqueness constraint; pick one row per job for the active profile version.
            current_matches = (
                select(m.matches.c.job_id, func.max(m.matches.c.id).label("match_id"))
                .where(
                    m.matches.c.profile_id == profile_id,
                    m.matches.c.profile_version == (profile["version"] if profile else ""),
                )
                .group_by(m.matches.c.job_id)
                .subquery()
            )
            primary_application_id = (
                select(m.applications.c.id)
                .where(
                    m.applications.c.job_id == m.jobs.c.id,
                    m.applications.c.profile_id == profile_id,
                )
                .order_by(m.applications.c.created_at, m.applications.c.id)
                .limit(1)
                .correlate(m.jobs)
                .scalar_subquery()
            )
            selected_columns = [m.jobs, m.companies.c.name.label("company"), m.routes.c.provider,
                m.routes.c.url.label("application_url"),
                m.matches.c.score.label("match_score"), m.matches.c.components.label("match_components"), m.matches.c.missing,
                m.applications.c.state.label("application_state"), m.applications.c.id.label("application_id")]
            if application_capability is not None:
                # The displayed provider and URL come from this exact persisted
                # route. Carry its ID so capability uses the same identity instead
                # of inferring an adapter from a source/provider label.
                selected_columns.append(m.routes.c.id.label("application_route_id"))
            statement = select(*selected_columns).select_from(
                m.jobs.join(m.companies, m.jobs.c.company_id == m.companies.c.id)
                .join(display_routes, display_routes.c.job_id == m.jobs.c.id)
                .join(m.routes, m.routes.c.id == display_routes.c.route_id)
                .outerjoin(current_matches, current_matches.c.job_id == m.jobs.c.id)
                .outerjoin(m.matches, m.matches.c.id == current_matches.c.match_id)
                .outerjoin(m.applications, m.applications.c.id == primary_application_id))
            if job_ids is not None:
                statement = statement.where(m.jobs.c.id.in_(job_ids))
            if exclude_closed:
                from services.discovery.lifecycle import job_has_no_known_closure

                statement = statement.where(job_has_no_known_closure())
            excluded_companies = sorted({
                value for value in (exclude_company_ids or [])
                if isinstance(value, str) and value.strip()
            })
            if excluded_companies:
                encoded_company_ids = literal(json.dumps(excluded_companies))
                if self.engine.dialect.name == "postgresql":
                    company_id_values = func.jsonb_array_elements_text(
                        cast(encoded_company_ids, JSONB)).table_valued("value").alias()
                else:
                    company_id_values = func.json_each(encoded_company_ids).table_valued(
                        "key", "value").alias()
                statement = statement.where(m.jobs.c.company_id.not_in(
                    select(company_id_values.c.value)))
            if ats_provider:
                ats_identity = m.company_ats_tenants

                def has_nonempty_ats_evidence(tenant):
                    if self.engine.dialect.name == "sqlite":
                        is_array = func.json_type(tenant.c.evidence) == "array"
                        safe_evidence = case((is_array, tenant.c.evidence), else_=literal("[]"))
                        evidence_items = func.json_each(safe_evidence).table_valued(
                            "key", "value", "type").alias()
                        nonempty = select(literal(1)).select_from(evidence_items).where(
                            evidence_items.c.type == "text",
                            func.length(func.trim(evidence_items.c.value)) > 0,
                        ).correlate(tenant).exists()
                    else:
                        evidence_json = cast(tenant.c.evidence, JSONB)
                        is_array = func.jsonb_typeof(evidence_json) == "array"
                        safe_evidence = case(
                            (is_array, evidence_json), else_=cast(literal("[]"), JSONB))
                        evidence_items = func.jsonb_array_elements(safe_evidence).table_valued(
                            "value").alias()
                        evidence_text = evidence_items.c.value.op("#>>")(literal("{}"))
                        nonempty = select(literal(1)).select_from(evidence_items).where(
                            func.jsonb_typeof(evidence_items.c.value) == "string",
                            func.length(func.btrim(evidence_text)) > 0,
                        ).correlate(tenant).exists()
                    return and_(is_array, nonempty)

                other_identity = ats_identity.alias("matching_ats_identity")
                matching_identity_count = select(func.count(other_identity.c.id)).select_from(
                    other_identity
                ).where(
                    other_identity.c.company_id == m.routes.c.company_id,
                    other_identity.c.provider == m.routes.c.provider,
                    other_identity.c.tenant_identifier == m.routes.c.tenant,
                    has_nonempty_ats_evidence(other_identity),
                ).correlate(m.routes).scalar_subquery()
                exact_ats_route = select(literal(1)).select_from(
                    m.routes.join(ats_identity, and_(
                        ats_identity.c.company_id == m.routes.c.company_id,
                        ats_identity.c.provider == m.routes.c.provider,
                        ats_identity.c.tenant_identifier == m.routes.c.tenant,
                    ))
                ).where(
                    m.routes.c.job_id == m.jobs.c.id,
                    m.routes.c.provider == ats_provider,
                    ats_identity.c.confidence >= 0.75,
                    ats_identity.c.confidence <= 1.0,
                    has_nonempty_ats_evidence(ats_identity),
                    matching_identity_count == 1,
                ).correlate(m.jobs).exists()
                statement = statement.where(exact_ats_route)
            if application_link_status:
                link_status_values = {
                    "AVAILABLE": "PROVIDER_SUPPLIED",
                    "UNAVAILABLE": "UNAVAILABLE",
                }
                if application_link_status not in link_status_values:
                    raise ValueError("application_link_status must be AVAILABLE or UNAVAILABLE")
                # The search facet describes source-reported URL availability only.
                # It does not imply ATS support or that an application can be submitted.
                # as_string() compiles to JSON text extraction on both SQLite and
                # PostgreSQL; exact equality keeps absent, non-string, and unknown
                # metadata out of either selected result set before LIMIT.
                statement = statement.where(
                    m.jobs.c.attributes["application_url_status"].as_string()
                    == link_status_values[application_link_status]
                )
            if application_pipeline_status is not None:
                if not profile_id:
                    raise ValueError("application_pipeline_status requires a profile")
                from services.tracking.applications import PIPELINE_STATUSES

                if (not isinstance(application_pipeline_status, str)
                        or (application_pipeline_status != "NOT_TRACKED"
                            and application_pipeline_status not in PIPELINE_STATUSES)):
                    raise ValueError("application_pipeline_status must be a known pipeline status or NOT_TRACKED")

                # Tracking events use a profile/application hash as entity_id, so
                # resolve only this profile's applications before querying their
                # events. Both reads are keyset-batched and the latest event per
                # entity is ranked in SQL, so no single query materializes every
                # profile application or every historical status event. The
                # resulting job-id predicate remains in SQL and is applied
                # before LIMIT; application state and posting metadata do not
                # participate in this user-reported facet.
                batch_size = 500
                current_status_by_job = {}
                last_application_id = None
                while True:
                    applications_query = select(
                        m.applications.c.id, m.applications.c.job_id,
                    ).where(m.applications.c.profile_id == profile_id)
                    if last_application_id is not None:
                        applications_query = applications_query.where(
                            m.applications.c.id > last_application_id)
                    application_rows = connection.execute(
                        applications_query.order_by(m.applications.c.id)
                        .limit(batch_size)
                    ).mappings().all()
                    if not application_rows:
                        break
                    last_application_id = application_rows[-1]["id"]
                    application_by_entity = {
                        identity("application-tracking", profile_id, row["id"]): row["job_id"]
                        for row in application_rows
                    }
                    entity_ids = list(application_by_entity)
                    payload = m.audit.c.payload
                    if self.engine.dialect.name == "postgresql":
                        is_object = func.json_typeof(payload) == "object"
                        sequence_json = payload["sequence"]
                        sequence_value = case((
                            func.json_typeof(sequence_json) == "number",
                            cast(sequence_json.as_string(), Numeric),
                        ), else_=0)
                        sequence = case((is_object, sequence_value), else_=0)
                    else:
                        is_object = func.json_type(payload) == "object"
                        sequence_value = case((
                            func.json_type(payload, "$.sequence").in_(("integer", "real")),
                            func.json_extract(payload, "$.sequence"),
                        ), else_=0)
                        sequence = case((is_object, sequence_value), else_=0)
                    status = case((is_object, payload["status"].as_string()), else_=None)
                    timestamp = func.coalesce(m.audit.c.timestamp, "")
                    event_id = m.audit.c.id
                    if self.engine.dialect.name == "postgresql":
                        # Python string ordering is code-point order; avoid relying
                        # on a database locale for deterministic tie-breaking.
                        timestamp = timestamp.collate("C")
                        event_id = event_id.collate("C")
                    ranked_events = (
                        select(
                            m.audit.c.entity_id.label("entity_id"),
                            status.label("status"),
                            func.row_number().over(
                                partition_by=m.audit.c.entity_id,
                                order_by=(
                                    sequence.desc(),
                                    timestamp.desc(),
                                    event_id.desc(),
                                ),
                            ).label("position"),
                        )
                        .where(
                            m.audit.c.entity_id.in_(entity_ids),
                            m.audit.c.action == "APPLICATION_PIPELINE_STATUS",
                        )
                        .subquery()
                    )
                    for event_row in connection.execute(
                        select(ranked_events.c.entity_id, ranked_events.c.status)
                        .where(ranked_events.c.position == 1)
                    ).mappings():
                        latest_status = event_row["status"]
                        if latest_status in PIPELINE_STATUSES:
                            current_status_by_job[
                                application_by_entity[event_row["entity_id"]]
                            ] = latest_status
                    if len(application_rows) < batch_size:
                        break

                def job_ids_query(job_ids, alias_name):
                    encoded_ids = literal(json.dumps(sorted(job_ids)))
                    if self.engine.dialect.name == "postgresql":
                        values = func.jsonb_array_elements_text(
                            cast(encoded_ids, JSONB)).table_valued("value").alias(alias_name)
                    else:
                        values = func.json_each(encoded_ids).table_valued(
                            "key", "value").alias(alias_name)
                    return select(values.c.value)

                if application_pipeline_status == "NOT_TRACKED":
                    # Jobs without an application row also have no recognized
                    # user-reported status event for this profile.
                    tracked_job_ids = set(current_status_by_job)
                    if tracked_job_ids:
                        statement = statement.where(m.jobs.c.id.not_in(
                            job_ids_query(tracked_job_ids, "tracked_job_ids")))
                else:
                    matching_job_ids = {
                        job_id for job_id, status in current_status_by_job.items()
                        if status == application_pipeline_status
                    }
                    if not matching_job_ids:
                        statement = statement.where(literal(False))
                    else:
                        statement = statement.where(m.jobs.c.id.in_(
                            job_ids_query(matching_job_ids, "matching_job_ids")))
            if q:
                if self.engine.dialect.name == "postgresql":
                    search_config = literal_column("'simple'::regconfig")
                    job_search_text = (
                        func.coalesce(m.jobs.c.title, literal("")) + literal(" ") +
                        func.coalesce(m.jobs.c.description, literal("")) + literal(" ") +
                        func.coalesce(cast(m.jobs.c.skills, Text), literal("")) + literal(" ") +
                        func.coalesce(m.jobs.c.location, literal(""))
                    )
                    search_query = func.websearch_to_tsquery(search_config, q)
                    job_matches = func.to_tsvector(search_config, job_search_text).bool_op("@@")(search_query)
                    company_matches = func.to_tsvector(
                        search_config, func.coalesce(m.companies.c.name, literal(""))
                    ).bool_op("@@")(search_query)
                    statement = statement.where(or_(job_matches, company_matches))
                else:
                    statement = statement.where(
                        m.jobs.c.title.icontains(q, autoescape=True) |
                        m.companies.c.name.icontains(q, autoescape=True) |
                        m.jobs.c.description.icontains(q, autoescape=True) |
                        cast(m.jobs.c.skills, String).icontains(q, autoescape=True) |
                        m.jobs.c.location.icontains(q, autoescape=True)
                    )
            if title:
                statement = statement.where(m.jobs.c.title.icontains(title, autoescape=True))
            if company:
                statement = statement.where(m.companies.c.name.icontains(company, autoescape=True))
            if location:
                statement = statement.where(m.jobs.c.location.icontains(location, autoescape=True))
            salary_filter_active = (
                salary_min is not None or salary_max is not None
                or salary_known_only or salary_unknown_allowed is not None
            )
            if salary_filter_active:
                attributes = m.jobs.c.attributes
                currency = attributes["salary_currency"].as_string()
                period = attributes["salary_period"].as_string()
                source = attributes["salary_source"].as_string()
                if self.engine.dialect.name == "postgresql":
                    low_type = func.json_typeof(attributes["salary_min"])
                    high_type = func.json_typeof(attributes["salary_max"])
                    low_is_number = low_type == "number"
                    high_is_number = high_type == "number"
                else:
                    low_type = func.json_type(attributes, "$.salary_min")
                    high_type = func.json_type(attributes, "$.salary_max")
                    low_is_number = low_type.in_(("integer", "real"))
                    high_is_number = high_type.in_(("integer", "real"))
                # SQL may reorder boolean predicates. Guard the cast itself so
                # malformed JSON cannot raise before the type predicate is tested.
                low = _finite_salary_amount(attributes, "salary_min", low_is_number, self.engine.dialect.name)
                high = _finite_salary_amount(attributes, "salary_max", high_is_number, self.engine.dialect.name)
                low_present = low_type.is_not(None) & (low_type != "null")
                high_present = high_type.is_not(None) & (high_type != "null")
                low_valid = case((low_is_number & (low >= 0), True), else_=False)
                high_valid = case((high_is_number & (high >= 0), True), else_=False)
                endpoints_valid = ~(low_present & ~low_valid) & ~(high_present & ~high_valid)
                ordered_band = ~(low_valid & high_valid) | (low <= high)
                # An estimate, foreign currency, malformed amount or different
                # pay period cannot be treated as a disclosed USD offer.
                not_estimated = func.coalesce(source, "") != "ESTIMATED"
                comparable = (
                    (currency == "USD") & (period == salary_period) & not_estimated
                    & endpoints_valid & (low_valid | high_valid) & ordered_band
                )
                matches = comparable
                if salary_min is not None:
                    # An absent maximum cannot prove a requested minimum.
                    matches = matches & high_valid & (high >= salary_min)
                if salary_max is not None:
                    # An absent minimum cannot prove a requested maximum.
                    matches = matches & low_valid & (low <= salary_max)
                if salary_unknown_allowed and not salary_known_only:
                    # Include genuinely undisclosed compensation when opted in,
                    # never a known incompatible unit, currency or estimate.
                    unknown = (
                        ~low_present & ~high_present & not_estimated
                        & (currency.is_(None) | currency.in_(("", "USD", "UNKNOWN")))
                        & (period.is_(None) | period.in_(("", "UNKNOWN", salary_period)))
                    )
                    matches = or_(matches, unknown)
                statement = statement.where(matches)
            if min_match_score is not None:
                # The outer join is restricted to the active profile version above;
                # this predicate also fails closed for unscored jobs and runs before LIMIT.
                statement = statement.where(m.matches.c.score >= min_match_score)
            if experience_level:
                # Exact normalized-value matching excludes absent and unrecognized metadata before LIMIT.
                statement = statement.where(m.jobs.c.attributes["experience_level"].as_string() == experience_level)
            if employment_type:
                # Known choices match their normalized value exactly. UNKNOWN also
                # covers missing and unrecognized source metadata before LIMIT.
                reported_employment_type = m.jobs.c.attributes["employment_type"].as_string()
                if employment_type == "UNKNOWN":
                    known_types = EMPLOYMENT_TYPES - {"UNKNOWN"}
                    statement = statement.where(or_(
                        reported_employment_type.is_(None),
                        reported_employment_type.notin_(known_types),
                    ))
                else:
                    statement = statement.where(reported_employment_type == employment_type)
            if skill_id:
                label = skill_label(skill_id)

                def has_exact_skill(array_column, expected, json_path=None):
                    if self.engine.dialect.name == "postgresql":
                        array_value = array_column[json_path] if json_path else array_column
                        is_array = func.json_typeof(array_value) == "array"
                        safe_array = case((is_array, array_value), else_=cast(literal("[]"), JSON))
                        values = func.json_array_elements_text(safe_array).table_valued("value").alias()
                    else:
                        type_check = (func.json_type(array_column, json_path) if json_path
                                      else func.json_type(array_column))
                        array_value = (func.json_extract(array_column, json_path) if json_path
                                       else array_column)
                        safe_array = case((type_check == "array", array_value), else_=literal("[]"))
                        values = func.json_each(safe_array).table_valued("key", "value").alias()
                    return select(literal(1)).select_from(values).where(
                        values.c.value == expected).correlate(m.jobs).exists()

                statement = statement.where(or_(
                    has_exact_skill(m.jobs.c.attributes, skill_id, "$.skill_ids")
                    if self.engine.dialect.name == "sqlite" else has_exact_skill(m.jobs.c.attributes, skill_id, "skill_ids"),
                    has_exact_skill(m.jobs.c.skills, label),
                ))
            if education_requirement:
                # Parser classifications are matched exactly; missing, malformed, and future values fail closed.
                statement = statement.where(
                    m.jobs.c.attributes["education_requirement"].as_string() == education_requirement)
            if clearance_level:
                # Clearance facets describe only parser output on a job posting. Exact nested
                # JSON matching excludes missing, malformed, and unknown values before LIMIT.
                statement = statement.where(
                    m.jobs.c.attributes["clearance"]["level"].as_string() == clearance_level)
            if posted_after is not None:
                reported_at = m.jobs.c.attributes["reported_posted_at"].as_string()
                if self.engine.dialect.name == "postgresql":
                    # Third-party JSON is untrusted input. Accept only the normalized
                    # ISO timestamps produced by source adapters; PostgreSQL also
                    # considers relative strings such as "now" valid timestamps.
                    iso_timestamp = reported_at.op("~")(
                        r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?([Zz]|\+00:00)$")
                    valid_posted_at = and_(
                        iso_timestamp,
                        func.pg_input_is_valid(reported_at, "timestamp with time zone"),
                    )
                    parsed_posted_at = case(
                        (valid_posted_at, cast(reported_at, DateTime(timezone=True))), else_=None)
                    cutoff = posted_after
                    upper_bound = posted_before
                else:
                    # The modifier explicitly normalizes overflow dates on SQLite
                    # versions that otherwise preserve them (for example Feb 30).
                    parsed_posted_at = func.datetime(reported_at, "+0 days")
                    iso_timestamp = reported_at.op("GLOB")(
                        "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T"
                        "[0-9][0-9]:[0-9][0-9]:[0-9][0-9]*")
                    timezone_suffix = or_(
                        reported_at.op("GLOB")("*+00:00"),
                        reported_at.op("GLOB")("*Z"),
                        reported_at.op("GLOB")("*z"),
                    )
                    # Require the normalized whole-second value to round-trip to
                    # the original prefix, so impossible calendar dates are unknown.
                    round_trips = func.strftime("%Y-%m-%dT%H:%M:%S", parsed_posted_at) == func.substr(reported_at, 1, 19)
                    parsed_posted_at = case(
                        (and_(iso_timestamp, timezone_suffix, round_trips), parsed_posted_at), else_=None)
                    cutoff = posted_after.strftime("%Y-%m-%d %H:%M:%S")
                    upper_bound = posted_before.strftime("%Y-%m-%d %H:%M:%S") if posted_before else None
                # Posting time is source-reported. first_seen_at records collection
                # time and must never make an undated job appear newly posted.
                statement = statement.where(parsed_posted_at >= cutoff)
                if upper_bound is not None:
                    statement = statement.where(parsed_posted_at <= upper_bound)
            if remote_type and scoped_arrangement is None:
                if remote_type == "REMOTE":
                    statement = statement.where(m.jobs.c.remote_type.in_(("REMOTE", "REMOTE_WORLDWIDE", "REMOTE_US", "REMOTE_COUNTRY", "REMOTE_SPECIFIC_STATES")))
                else:
                    statement = statement.where(m.jobs.c.remote_type == remote_type)
            if provider:
                statement = statement.where(m.jobs.c.id.in_(select(m.routes.c.job_id).where(m.routes.c.provider == provider)))
            if job_source_id:
                # Canonical values can move to a verified first-party source.
                # Retain exact collector attribution through captured candidates
                # and their successful configured-source quality observations.
                # IN avoids duplicating jobs across repeated source captures.
                attributed_job = m.jobs.alias('source_attributed_job')
                captured_jobs = select(m.postings.c.job_id).select_from(
                    m.source_quality_observations.join(m.posting_value_candidates,
                        m.posting_value_candidates.c.quality_observation_id == m.source_quality_observations.c.id)
                    .join(m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id)
                    .join(m.posting_snapshots,
                        (m.posting_snapshots.c.id == m.posting_value_candidates.c.posting_snapshot_id)
                        & (m.posting_snapshots.c.posting_id == m.postings.c.id))
                    .join(m.company_sources, m.company_sources.c.id == m.posting_value_candidates.c.company_source_id)
                    .join(attributed_job, attributed_job.c.id == m.postings.c.job_id)
                ).where(m.source_quality_observations.c.configured_source_id == job_source_id,
                        m.company_sources.c.company_id == attributed_job.c.company_id,
                        m.source_quality_observations.c.source_endpoint == m.postings.c.source,
                        m.source_quality_observations.c.succeeded.is_(True),
                        m.source_quality_observations.c.available.is_(True))
                statement = statement.where(or_(
                    m.jobs.c.attributes["source_id"].as_string() == job_source_id,
                    m.jobs.c.id.in_(captured_jobs)))
            if sort == "score":
                statement = statement.order_by(m.matches.c.score.desc().nulls_last(), m.jobs.c.title, m.jobs.c.id)
            elif sort == "title":
                statement = statement.order_by(m.jobs.c.title, m.jobs.c.id)
            elif sort == "company":
                company_name = func.trim(func.coalesce(m.companies.c.name, literal("")))
                statement = statement.order_by(
                    case((company_name == "", 1), else_=0), func.lower(company_name), m.jobs.c.id
                )
            elif sort == "newest":
                if not postgres_newest:
                    effective_time = func.effective_job_microseconds(m.jobs.c.attributes)
                    statement = statement.order_by(effective_time.desc().nulls_last(), m.jobs.c.id)
            elif sort in {"salary_high", "salary_low"}:
                attributes = m.jobs.c.attributes
                currency_is_usd = attributes["salary_currency"].as_string() == "USD"
                period_is_year = attributes["salary_period"].as_string() == "YEAR"
                if self.engine.dialect.name == "postgresql":
                    low_type = func.json_typeof(attributes["salary_min"])
                    high_type = func.json_typeof(attributes["salary_max"])
                    low_is_number = func.json_typeof(attributes["salary_min"]) == "number"
                    high_is_number = func.json_typeof(attributes["salary_max"]) == "number"
                else:
                    low_type = func.json_type(attributes, "$.salary_min")
                    high_type = func.json_type(attributes, "$.salary_max")
                    low_is_number = low_type.in_(("integer", "real"))
                    high_is_number = high_type.in_(("integer", "real"))
                # Keep casts inside type-checked CASE arms here as in filtering;
                # boolean comparison order is not a safe JSON conversion guard.
                low_amount = _finite_salary_amount(attributes, "salary_min", low_is_number, self.engine.dialect.name)
                high_amount = _finite_salary_amount(attributes, "salary_max", high_is_number, self.engine.dialect.name)
                # Missing and explicit JSON null are valid one-sided endpoints.
                # Any supplied non-number or negative endpoint invalidates the
                # entire record, even if the opposite endpoint looks comparable.
                low_present = low_type.is_not(None) & (low_type != "null")
                high_present = high_type.is_not(None) & (high_type != "null")
                low_valid = case((low_is_number & (low_amount >= 0), True), else_=False)
                high_valid = case((high_is_number & (high_amount >= 0), True), else_=False)
                endpoints_valid = ~(low_present & ~low_valid) & ~(high_present & ~high_valid)
                # A malformed/inverted band is not a comparable salary. For a valid
                # band, use the highest disclosed endpoint; if max is absent, use min.
                valid_band = ~(low_valid & high_valid) | (low_amount <= high_amount)
                comparable = currency_is_usd & period_is_year & endpoints_valid & (low_valid | high_valid) & valid_band
                disclosed = case((high_valid, high_amount), (low_valid, low_amount), else_=None)
                sortable_salary = case((comparable, disclosed), else_=None)
                # Identifier ties must stay deterministic across database locales,
                # including the unknown-salary tail used by bounded queries.
                id_tie_breaker = m.jobs.c.id
                if self.engine.dialect.name == "postgresql":
                    id_tie_breaker = id_tie_breaker.collate("C")
                statement = statement.order_by(
                    case((comparable, 0), else_=1),
                    sortable_salary.desc().nulls_last() if sort == "salary_high" else sortable_salary.asc().nulls_last(),
                    id_tie_breaker,
                )
            if (postgres_newest or application_capability is not None
                    or search_criteria is not None or row_filter is not None):
                # The filter can stop before exhausting the SQL iterator. Close
                # its cursor deterministically rather than retaining a read
                # transaction/file handle until generator garbage collection.
                selected_limit = None if limit is None else offset + limit
                source = (_postgres_newest_source(connection, statement, owned_snapshot=owned_snapshot)
                          if postgres_newest else
                          closing(connection.execute(statement.execution_options(yield_per=100)).mappings()))
                with source as ordered_rows:
                    rows = (canonical_job_view(dict(row)) for row in ordered_rows)
                    selected = self._select_job_rows(
                        connection, rows, application_capability, selected_limit, search_criteria, row_filter,
                        scoped_arrangement=scoped_arrangement, arrangement_basis=arrangement_basis,
                        search_at=search_at, application_registry=application_registry,
                    )
                page = selected[offset:] if limit is None else selected[offset:offset + limit]
                self._attach_posting_counts(connection, page)
                return page
            bounded_statement = statement if limit is None else statement.limit(limit)
            if offset:
                bounded_statement = bounded_statement.offset(offset)
            page = [canonical_job_view(dict(row)) for row in connection.execute(bounded_statement).mappings()]
            self._attach_posting_counts(connection, page)
            return page

    @staticmethod
    def _attach_posting_counts(connection, rows):
        """Enrich only the selected job page with counts from historical postings."""
        job_ids = [row["id"] for row in rows]
        for row in rows:
            row["posting_count"] = 0
        # Keep explicit, unbounded job-ID lookups within SQLite's bind limit too.
        for start in range(0, len(job_ids), 900):
            batch = job_ids[start:start + 900]
            counts = connection.execute(
                select(m.postings.c.job_id, func.count().label("posting_count"))
                .where(m.postings.c.job_id.in_(batch))
                .group_by(m.postings.c.job_id)
            ).all()
            count_by_job = {job_id: count for job_id, count in counts}
            for row in rows[start:start + 900]:
                row["posting_count"] = count_by_job.get(row["id"], 0)

    @staticmethod
    def _select_job_rows(connection, rows, expected, limit, search_criteria=None, row_filter=None,
                         *, scoped_arrangement=None, arrangement_basis="STORED", search_at=None,
                         application_registry=None):
        """Apply semantic, capability and caller visibility filters before LIMIT."""
        if limit is not None and limit <= 0:
            return []
        from services.applications.capability_filter import effective_application_capability
        from services.discovery.search_semantics import evaluate_search

        def candidates():
            for row in rows:
                route_id = row.get("application_route_id")
                if expected is not None and route_id is None:
                    # Fail closed if the exact route identity is missing.
                    continue
                if expected is not None and effective_application_capability(
                        connection, route_id,
                        application_registry=application_registry) != expected:
                    continue
                result = dict(row)
                result.pop("application_route_id", None)
                if search_criteria is not None:
                    evidence = evaluate_search(search_criteria, result, at=search_at)
                    if not evidence["matched"] or (
                            scoped_arrangement is not None and evidence["work_arrangement"] != scoped_arrangement):
                        continue
                    if arrangement_basis == "STORED":
                        evidence.pop("work_arrangement", None)
                    result["search_evidence"] = evidence
                yield result

        eligible = row_filter(candidates()) if row_filter is not None else candidates()
        selected = []
        for result in eligible:
            selected.append(result)
            if limit is not None and len(selected) >= limit:
                break
        return selected

    def job_inventory_page(self, profile_id, *, limit=200, cursor=None, snapshot_sha256=None):
        from packages.persistence.job_inventory import inventory_page
        return inventory_page(self, profile_id, limit=limit, cursor=cursor, snapshot_sha256=snapshot_sha256)

    def job(self, job_id, profile_id=None):
        profile = self.profile(profile_id) if profile_id else None
        with self.engine.connect() as connection:
            data = canonical_job_view(dict(connection.execute(select(m.jobs, m.companies.c.name.label("company"))
                .join(m.companies, m.jobs.c.company_id == m.companies.c.id).where(m.jobs.c.id == job_id)).mappings().one()))
            routes = [dict(row) for row in connection.execute(select(m.routes).where(m.routes.c.job_id == job_id).order_by(m.routes.c.id)).mappings()]
            if not routes:
                raise ValueError("APPLICATION_ROUTE_UNAVAILABLE")
            data["routes"] = routes
            data["provider"] = routes[0]["provider"]
            data["application_url"] = routes[0]["url"]
            resolution = (data.get('attributes') or {}).get('source_resolution') or {}
            if 'selected_application_url' in resolution:
                data['application_url'] = resolution['selected_application_url']
                data['provider'] = data['attributes']['provider']
            match = connection.execute(select(m.matches).where(m.matches.c.job_id == job_id, m.matches.c.profile_id == profile_id,
                m.matches.c.profile_version == (profile["version"] if profile else ""))).mappings().one_or_none()
            data["match"] = dict(match) if match else None
            data["postings"] = []
            data['description_revisions'] = [dict(row) for row in connection.execute(
                select(m.job_description_revisions).where(m.job_description_revisions.c.job_id == job_id)
                .order_by(m.job_description_revisions.c.sequence)).mappings()]
            data['lifecycle_history'] = [dict(row) for row in connection.execute(
                select(m.job_lifecycle_observations).where(m.job_lifecycle_observations.c.job_id == job_id)
                .order_by(m.job_lifecycle_observations.c.observed_at, m.job_lifecycle_observations.c.id)).mappings()]
            for row in connection.execute(select(m.postings).where(m.postings.c.job_id == job_id)).mappings():
                posting = raw_posting_view(dict(row))
                posting["snapshots"] = [dict(snapshot) for snapshot in connection.execute(select(m.posting_snapshots.c.id, m.posting_snapshots.c.sha256,
                    m.posting_snapshots.c.retrieved_at).where(m.posting_snapshots.c.posting_id == row["id"])).mappings()]
                data["postings"].append(posting)
            return data

    def job_application_summary(self, profile_id, job_id):
        """Return only the selected profile's bounded application summary for a job."""
        summaries = self.job_application_summaries(profile_id, job_id)
        if not summaries:
            return None
        primary = summaries[0]
        return {
            key: primary[key] for key in (
                "id", "profile_id", "job_id", "title", "company",
                "state", "target", "document_version",
            )
        }

    def job_application_summaries(self, profile_id, job_id):
        """Return all separately tracked application channels for one job/profile."""
        self.profile(profile_id)
        with self.engine.connect() as connection:
            rows = connection.execute(select(
                m.applications.c.id,
                m.applications.c.profile_id,
                m.applications.c.job_id,
                m.jobs.c.title,
                m.companies.c.name.label("company"),
                m.applications.c.state,
                m.applications.c.target,
                m.applications.c.document_version,
                m.applications.c.route_id,
                m.routes.c.provider.label("route_provider"),
                m.routes.c.url.label("application_url"),
                m.applications.c.created_at,
                m.applications.c.submitted_at,
            ).join(m.jobs, m.jobs.c.id == m.applications.c.job_id)
             .join(m.companies, m.companies.c.id == m.jobs.c.company_id)
             .join(m.routes, m.routes.c.id == m.applications.c.route_id)
             .where(
                 m.applications.c.profile_id == profile_id,
                 m.applications.c.job_id == job_id,
             ).order_by(m.applications.c.created_at, m.applications.c.id)).mappings()
            return [dict(row) for row in rows]

    def applications(self, profile_id=None):
        with self.engine.connect() as connection:
            statement = select(m.applications, m.jobs.c.title, m.companies.c.name.label("company"),
                m.routes.c.url.label("application_url"),
                m.routes.c.provider.label("route_provider"),
                m.routes.c.tenant.label("route_tenant")).join(m.jobs,
                m.jobs.c.id == m.applications.c.job_id).join(m.companies, m.companies.c.id == m.jobs.c.company_id).join(m.routes, m.routes.c.id == m.applications.c.route_id)
            if profile_id:
                statement = statement.where(m.applications.c.profile_id == profile_id)
            return [dict(row) for row in connection.execute(statement.order_by(m.applications.c.created_at.desc()).limit(200)).mappings()]

    def application_history_page(self, profile_id, *, limit=40, after_created_at=None, after_id=None,
                                 application_id=None):
        """Read one bounded, profile-scoped page of application history.

        The legacy ``applications`` feed remains capped at 200 for its existing
        refresh consumers. This separate read supports the dedicated history UI.
        Page order is stable across timestamp ties, matching the profile history
        index: newest ``created_at`` first, then descending application ID.
        """
        if not isinstance(profile_id, str) or not profile_id.strip():
            raise ValueError("APPLICATION_HISTORY_PROFILE_REQUIRED")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("APPLICATION_HISTORY_LIMIT_INVALID")
        if (after_created_at is None) != (after_id is None):
            raise ValueError("APPLICATION_HISTORY_CURSOR_INVALID")
        if after_created_at is not None and (
                not isinstance(after_created_at, str) or not after_created_at
                or not isinstance(after_id, str) or not after_id):
            raise ValueError("APPLICATION_HISTORY_CURSOR_INVALID")
        if application_id is not None and (
                not isinstance(application_id, str) or not application_id.strip()):
            raise ValueError("APPLICATION_HISTORY_ID_INVALID")

        statement = select(
            m.applications, m.jobs.c.title, m.companies.c.name.label("company"),
            m.routes.c.url.label("application_url"),
        ).join(m.jobs, m.jobs.c.id == m.applications.c.job_id).join(
            m.companies, m.companies.c.id == m.jobs.c.company_id,
        ).join(m.routes, m.routes.c.id == m.applications.c.route_id).where(
            m.applications.c.profile_id == profile_id,
        )
        if application_id is not None:
            statement = statement.where(m.applications.c.id == application_id)

        summary_source = m.applications.join(m.jobs, m.jobs.c.id == m.applications.c.job_id).join(
            m.companies, m.companies.c.id == m.jobs.c.company_id,
        ).join(m.routes, m.routes.c.id == m.applications.c.route_id)
        total_statement = select(func.count()).select_from(summary_source).where(
            m.applications.c.profile_id == profile_id,
        )
        if application_id is not None:
            total_statement = total_statement.where(m.applications.c.id == application_id)

        with self.engine.connect() as connection:
            total_count = int(connection.execute(total_statement).scalar_one())
            if application_id is not None:
                rows = [dict(row) for row in connection.execute(
                    statement.order_by(m.applications.c.created_at.desc(), m.applications.c.id.desc())
                ).mappings()]
                return {"applications": rows[:1], "total_count": total_count, "has_more": False}
            if after_created_at is not None:
                statement = statement.where(or_(
                    m.applications.c.created_at < after_created_at,
                    and_(m.applications.c.created_at == after_created_at,
                         m.applications.c.id < after_id),
                ))
            rows = [dict(row) for row in connection.execute(
                statement.order_by(m.applications.c.created_at.desc(), m.applications.c.id.desc())
                .limit(limit + 1)
            ).mappings()]
        has_more = len(rows) > limit
        return {"applications": rows[:limit], "total_count": total_count, "has_more": has_more}

    def count(self, name):
        table = m.metadata.tables[name]
        with self.engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(table)).scalar_one()

    def application(self, application_id):
        with self.engine.connect() as connection:
            return dict(connection.execute(select(m.applications).where(m.applications.c.id == application_id)).mappings().one())

    def application_company_domains(self, profile_id, application_id):
        """Return only recorded domains for an application owned by this profile."""
        self.profile(profile_id)
        with self.engine.connect() as connection:
            company = connection.execute(select(
                m.applications.c.profile_id,
                m.companies.c.id.label("company_id"),
                m.companies.c.domain,
            ).join(m.jobs, m.jobs.c.id == m.applications.c.job_id)
             .join(m.companies, m.companies.c.id == m.jobs.c.company_id)
             .where(m.applications.c.id == application_id)).mappings().one_or_none()
            if company is None or company["profile_id"] != profile_id:
                raise NoResultFound()
            verified = connection.execute(select(m.company_domains.c.domain).where(
                m.company_domains.c.company_id == company["company_id"],
                m.company_domains.c.verified.is_(True),
            )).scalars().all()
        return [company["domain"], *verified]

    def transition(self, application_id, expected, state, step=None, confirmation=None):
        with self.engine.begin() as connection:
            row = connection.execute(select(m.applications).where(m.applications.c.id == application_id).with_for_update()).mappings().one()
            if row["state"] not in expected:
                raise ValueError(f"Unsafe application transition from {row['state']}")
            # Replaying the exact last state/step is idempotent only where the
            # explicit graph records that self-edge (or the documented
            # CONFIRMED retry); a new step within FILLING still extends the
            # durable trace.
            same_receipt = confirmation is None or confirmation == row["confirmation"]
            same_step = not step or bool(row["trace"] and row["trace"][-1] == step)
            exact_replay = row["state"] == state and same_receipt and same_step
            if row["state"] == "CONFIRMED":
                if exact_replay:
                    return
                raise ValueError("Unsafe application transition from CONFIRMED")
            if row["state"] == "READY_TO_SUBMIT" and state == "FILLING":
                raise ValueError("Unsafe application transition from READY_TO_SUBMIT")
            if row["state"] == "SUBMISSION_UNCONFIRMED" and state != "CONFIRMED":
                raise ValueError("Unsafe application transition from SUBMISSION_UNCONFIRMED; reconcile before retry")
            if state == "CONFIRMED":
                if row["state"] not in {"SUBMITTING", "SUBMISSION_UNCONFIRMED"}:
                    raise ValueError(f"Unsafe application transition from {row['state']}")
                if (not isinstance(confirmation, dict)
                        or not isinstance(confirmation.get("receipt"), str)
                        or not confirmation["receipt"].strip()):
                    raise ValueError(f"{row['state']} requires receipt-bearing confirmation")
            elif confirmation is not None:
                # MJ-REQ-137: a verified receipt may only promote a row that
                # already entered submission; never attach it to another edge.
                raise ValueError(
                    f"Unsafe application transition from {row['state']}: "
                    "confirmation is only valid for CONFIRMED")
            from services.applications.state_machine import assert_transition_allowed
            if exact_replay:
                assert_transition_allowed(row["state"], state)
                return
            # MJ-REQ-137: the guards above preserve long-standing precondition
            # messages; this explicit table closes every remaining illegal edge
            # (terminal reopen, phase skip, backward move) fail-closed. Import
            # lazily to keep persistence free of a module-level services edge,
            # matching the existing _audit/service import precedent.
            assert_transition_allowed(row["state"], state)
            trace = [*row["trace"], *([step] if step else [])]
            values = {"state": state, "trace": trace}
            if confirmation is not None:
                values["confirmation"] = confirmation
            changed = connection.execute(update(m.applications).where(m.applications.c.id == application_id, m.applications.c.state == row["state"]).values(**values))
            if changed.rowcount != 1:
                raise ValueError("Application state changed concurrently")
            self._audit(connection, application_id, state, {"step": step})

    def _audit(self, connection, entity, action, payload):
        from services.audit_history import snapshot_application_audit_payload
        payload = snapshot_application_audit_payload(connection, entity, action, payload)
        connection.execute(m.audit.insert().values(id=uuid4().hex, entity_id=entity, action=action, payload=payload, timestamp=now()))
