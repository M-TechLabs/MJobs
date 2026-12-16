"""Durable MJobs journal around the Orca-owned task and dispatch lifecycle.

Orca remains authoritative for task/run identity, allocation, workers and dispatch.
This module stores immutable admission scope, attempts, dispatch IDs, proof references,
results, deduplicated remediation intents and an attempt-scoped event journal. It never
starts/reconciles Orca work itself. The coordinator supplies authenticated readback
proof references; this store binds and consumes those references but does not attest
that an observation was authentic or authoritative. Callers must authenticate worker
results and coordinator readbacks before passing them into this local persistence API.

Approved remediation task registration is a separate durable action journal keyed by
approved plan, exact run/project/campaign, and canonical prerequisite contract. Its
marker is deterministic, but its task_id stays empty until a caller-authenticated
Orca create receipt or positive exact-marker readback is atomically bound. A claimed
or ambiguous create remains held across restarts; only conclusive no-effect evidence
can consume the bounded retry budget. The caller authenticates approvals, create
receipts, positive readbacks and no-effect evidence; the store binds their bounded
references but does not establish that they are trusted. Consumer attribution is
stored separately. Only the fresh PENDING-to-CREATING CAS returns create authority;
replaying that claim never does. A plan conflict holds the registration in
INTERVENTION, but the exact original claimant may still bind an authenticated real
effect for audit while the hold remains in force.

Mutations use SQLite BEGIN IMMEDIATE and uniqueness constraints. CLAIMED means a
start may have happened; UNKNOWN means its effect is ambiguous. Neither lease expiry,
restart, nor task-list absence can make either state claimable. Only a consumed-once
proof bound to the exact intent/action/attempt/dispatch can resolve an ambiguous
attempt as ACTIVE, SUCCEEDED, or proven NO_EFFECT. State is file-backed outside Git;
in-memory SQLite is explicitly rejected because it cannot meet restart durability.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable

SCHEMA_VERSION = 6
STORE_SCOPE = "mjobs.dependency-admission.v1"
MAX_REMEDIATIONS_PER_CAMPAIGN = 100
MAX_BACKOFF_SECONDS = 24 * 60 * 60
REGISTRATION_RETRY_LIMIT = 2
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_FINGERPRINT = re.compile(r"^[a-f0-9]{64}$")
_RECONCILIATION = {
    "ACTIVE": "POSITIVE_READBACK",
    "SUCCEEDED": "POSITIVE_READBACK",
    "NO_EFFECT": "NO_EFFECT_READBACK",
    "UNKNOWN": "AMBIGUOUS_READBACK",
    "TASK_ABSENT": "TASK_LIST_ABSENCE",
}


class StoreError(RuntimeError):
    """Base store contract error."""


class Conflict(StoreError):
    """CAS, identity, proof reuse or idempotency conflict; no partial write."""


class InvalidProof(StoreError):
    """Proof is absent or not bound to this exact intent/action/attempt/dispatch."""


class NotFound(StoreError):
    """The requested durable intent does not exist."""


class StoreUnavailable(StoreError):
    """A read-only ledger is absent, incompatible, or cannot be read safely."""


class StoreReadOnlyError(StoreError):
    """A write or side-effect authorization was attempted through a reader."""


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_fingerprint(value: Any) -> str:
    raw = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def default_database_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_STATE_HOME")
    return (
        Path(base) / "MJobs" / "dependency-admission.sqlite3"
        if base
        else Path.home() / ".local" / "state" / "mjobs" / "dependency-admission.sqlite3"
    )


@dataclass(frozen=True)
class Intent:
    intent_id: str
    task_id: str
    run_id: str
    campaign_id: str
    contract_fingerprint: str
    campaign_fingerprint: str
    version: int
    state: str
    attempt_id: str | None
    dispatch_id: str | None
    retry_of_dispatch_id: str | None
    proof_ref: str | None
    outcome: str | None
    intervention: str | None
    retry_limit: int
    retry_count: int
    next_attempt_at: float | None


@dataclass(frozen=True)
class RemediationRegistration:
    """Durable approved registration state; task_id exists only after Orca proof."""

    registration_id: str
    approved_plan_id: str
    run_id: str
    project_id: str
    campaign_id: str
    prerequisite_contract_fingerprint: str
    plan_spec_fingerprint: str
    marker: str
    state: str
    version: int
    current_claim_id: str | None
    task_id: str | None
    retry_limit: int
    retry_count: int
    next_attempt_at: float | None
    approval_ref: str
    intervention: str | None


class DependencyAdmissionStore:
    """File-backed SQLite primitives; inject ``clock`` for deterministic local tests."""

    def __init__(
        self,
        database: str | Path | None = None,
        *,
        timeout: float = 10.0,
        clock: Callable[[], float] = time.time,
        read_only: bool = False,
    ):
        raw_path = (
            str(database) if database is not None else str(default_database_path())
        )
        if raw_path == ":memory:":
            raise ValueError(
                "file-backed database required for durable restart semantics"
            )
        self.path = Path(raw_path)
        self.timeout = timeout
        self.clock = clock
        self.read_only = read_only
        if read_only:
            if not self.path.is_file():
                raise StoreUnavailable("dependency admission ledger does not exist")
            self._validate_readonly_schema()
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._initialize()

    @classmethod
    def open_read_only(
        cls,
        database: str | Path,
        *,
        timeout: float = 10.0,
        clock: Callable[[], float] = time.time,
    ) -> "DependencyAdmissionStore":
        """Open an existing compatible ledger without initialization or migration.

        ``StoreUnavailable`` is the explicit status-facing failure for missing,
        unreadable, or incompatible ledgers. This deliberately uses SQLite mode=ro,
        not immutable=1, so committed WAL state remains visible beside live writers.
        """
        try:
            return cls(database, timeout=timeout, clock=clock, read_only=True)
        except StoreUnavailable:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise StoreUnavailable(
                "dependency admission ledger is not readable"
            ) from exc

    def _validate_readonly_schema(self) -> None:
        try:
            with self._connect() as con:
                metadata = dict(con.execute("SELECT key,value FROM metadata"))
                if metadata.get("schema_version") != str(SCHEMA_VERSION):
                    raise StoreUnavailable("unsupported dependency admission schema")
                if metadata.get("store_scope") != STORE_SCOPE:
                    raise StoreUnavailable(
                        "incompatible dependency admission ledger scope"
                    )
                expected = {
                    "intent_id",
                    "task_id",
                    "run_id",
                    "campaign_id",
                    "contract_fp",
                    "campaign_fp",
                    "version",
                    "state",
                    "attempt_id",
                    "dispatch_id",
                    "retry_of_dispatch_id",
                    "proof_ref",
                    "outcome",
                    "intervention",
                    "retry_limit",
                    "retry_count",
                    "next_attempt_at",
                }
                columns = {
                    row["name"] for row in con.execute("PRAGMA table_info(intents)")
                }
                if not expected.issubset(columns):
                    raise StoreUnavailable(
                        "incompatible dependency admission intent ledger"
                    )
                event_columns = {
                    row["name"] for row in con.execute("PRAGMA table_info(events)")
                }
                if not {
                    "intent_id",
                    "attempt_id",
                    "event_id",
                    "event_type",
                    "payload_json",
                    "created_at",
                }.issubset(event_columns):
                    raise StoreUnavailable(
                        "incompatible dependency admission event ledger"
                    )
                retry_columns = {
                    row["name"]
                    for row in con.execute(
                        "PRAGMA table_info(failed_retry_authorizations)"
                    )
                }
                if not {
                    "intent_id",
                    "failed_attempt_id",
                    "failed_dispatch_id",
                    "settled_failure_ref",
                    "verified_prerequisite_ref",
                    "task_id",
                    "run_id",
                    "campaign_id",
                    "contract_fp",
                    "campaign_fp",
                    "result_version",
                }.issubset(retry_columns):
                    raise StoreUnavailable(
                        "incompatible dependency admission retry ledger"
                    )
                registration_columns = {
                    row["name"]
                    for row in con.execute(
                        "PRAGMA table_info(remediation_registrations)"
                    )
                }
                if not {
                    "registration_id",
                    "approved_plan_id",
                    "run_id",
                    "project_id",
                    "campaign_id",
                    "contract_fp",
                    "plan_spec_fp",
                    "marker",
                    "state",
                    "version",
                    "current_claim_id",
                    "task_id",
                    "retry_limit",
                    "retry_count",
                    "next_attempt_at",
                }.issubset(registration_columns):
                    raise StoreUnavailable(
                        "incompatible approved remediation registration ledger"
                    )
                for table, required in {
                    "remediation_registration_consumers": {
                        "registration_id",
                        "source_consumer_id",
                    },
                    "remediation_registration_attempts": {
                        "registration_id",
                        "attempt_number",
                        "claim_id",
                        "action",
                        "state",
                        "marker",
                    },
                    "remediation_registration_evidence": {
                        "evidence_ref",
                        "registration_id",
                        "claim_id",
                        "kind",
                        "marker",
                        "result_version",
                    },
                    "remediation_registration_events": {
                        "registration_id",
                        "event_id",
                        "event_type",
                    },
                }.items():
                    actual = {
                        row["name"]
                        for row in con.execute(f"PRAGMA table_info({table})")
                    }
                    if not required.issubset(actual):
                        raise StoreUnavailable(
                            "incompatible approved remediation registration history"
                        )
        except StoreUnavailable:
            raise
        except (OSError, sqlite3.Error, KeyError, TypeError) as exc:
            raise StoreUnavailable(
                "dependency admission ledger schema is unreadable"
            ) from exc

    def _require_writable(self) -> None:
        if self.read_only:
            raise StoreReadOnlyError(
                "read-only dependency admission store cannot authorize or mutate work"
            )

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            uri = self.path.resolve().as_uri() + "?mode=ro"
            con = sqlite3.connect(
                uri, timeout=self.timeout, isolation_level=None, uri=True
            )
        else:
            con = sqlite3.connect(
                str(self.path), timeout=self.timeout, isolation_level=None
            )
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA busy_timeout=%d" % int(self.timeout * 1000))
        if self.read_only:
            con.execute("PRAGMA query_only=ON")
        return con

    def _initialize(self) -> None:
        with self._connect() as con:
            # Refuse before touching tables when a legacy schema needs an explicit
            # backup/migration; CREATE INDEX against an old shape would fail midway.
            has_metadata = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'"
            ).fetchone()
            if has_metadata:
                old = con.execute(
                    "SELECT value FROM metadata WHERE key='schema_version'"
                ).fetchone()
                if old and int(old[0]) not in (5, SCHEMA_VERSION):
                    raise StoreError(
                        "unsupported dependency admission schema version; migrate or preserve old store before use"
                    )
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=FULL")
            con.executescript("""
                CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS intents(
                    intent_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, run_id TEXT NOT NULL,
                    campaign_id TEXT NOT NULL, contract_fp TEXT NOT NULL, campaign_fp TEXT NOT NULL,
                    version INTEGER NOT NULL, state TEXT NOT NULL, attempt_id TEXT, dispatch_id TEXT,
                    retry_of_dispatch_id TEXT,
                    proof_ref TEXT, outcome TEXT, intervention TEXT,
                    retry_limit INTEGER NOT NULL, retry_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS remediation_keys(
                    campaign_id TEXT NOT NULL, prerequisite_key TEXT NOT NULL,
                    contract_fp TEXT NOT NULL, intent_id TEXT NOT NULL UNIQUE REFERENCES intents(intent_id),
                    PRIMARY KEY(campaign_id, prerequisite_key, contract_fp)
                );
                CREATE TABLE IF NOT EXISTS events(
                    intent_id TEXT NOT NULL REFERENCES intents(intent_id), attempt_id TEXT NOT NULL,
                    event_id TEXT NOT NULL, event_type TEXT NOT NULL, payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL, PRIMARY KEY(intent_id, attempt_id, event_id)
                );
                CREATE TABLE IF NOT EXISTS proofs(
                    proof_ref TEXT PRIMARY KEY, intent_id TEXT NOT NULL REFERENCES intents(intent_id),
                    action TEXT NOT NULL, attempt_id TEXT NOT NULL, dispatch_id TEXT,
                    proof_type TEXT NOT NULL, observation TEXT NOT NULL, evidence_ref TEXT NOT NULL,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL, consumed_at REAL, result_version INTEGER, result_state TEXT
                );
                CREATE TABLE IF NOT EXISTS dispatches(
                    dispatch_id TEXT PRIMARY KEY, intent_id TEXT NOT NULL REFERENCES intents(intent_id),
                    attempt_id TEXT NOT NULL, action TEXT NOT NULL,
                    authenticated_receipt_ref TEXT NOT NULL UNIQUE, created_at REAL NOT NULL,
                    UNIQUE(intent_id, attempt_id, action)
                );
                CREATE TABLE IF NOT EXISTS failed_retry_authorizations(
                    intent_id TEXT NOT NULL REFERENCES intents(intent_id),
                    failed_attempt_id TEXT NOT NULL, failed_dispatch_id TEXT NOT NULL,
                    settled_failure_ref TEXT NOT NULL UNIQUE,
                    verified_prerequisite_ref TEXT NOT NULL UNIQUE,
                    task_id TEXT NOT NULL, run_id TEXT NOT NULL, campaign_id TEXT NOT NULL,
                    contract_fp TEXT NOT NULL, campaign_fp TEXT NOT NULL,
                    result_version INTEGER NOT NULL, created_at REAL NOT NULL,
                    PRIMARY KEY(intent_id, failed_attempt_id, failed_dispatch_id)
                );
                CREATE TABLE IF NOT EXISTS remediation_registrations(
                    registration_id TEXT PRIMARY KEY,
                    approved_plan_id TEXT NOT NULL, run_id TEXT NOT NULL,
                    project_id TEXT NOT NULL, campaign_id TEXT NOT NULL,
                    contract_fp TEXT NOT NULL, plan_spec_fp TEXT NOT NULL,
                    marker TEXT NOT NULL UNIQUE, approval_ref TEXT NOT NULL,
                    state TEXT NOT NULL, version INTEGER NOT NULL,
                    current_claim_id TEXT, task_id TEXT UNIQUE,
                    bound_ref TEXT, retry_limit INTEGER NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at REAL, intervention TEXT,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    UNIQUE(approved_plan_id,run_id,project_id,campaign_id,contract_fp)
                );
                CREATE TABLE IF NOT EXISTS remediation_registration_consumers(
                    registration_id TEXT NOT NULL REFERENCES remediation_registrations(registration_id),
                    source_consumer_id TEXT NOT NULL, first_seen_at REAL NOT NULL,
                    PRIMARY KEY(registration_id,source_consumer_id)
                );
                CREATE TABLE IF NOT EXISTS remediation_registration_attempts(
                    registration_id TEXT NOT NULL REFERENCES remediation_registrations(registration_id),
                    attempt_number INTEGER NOT NULL, claim_id TEXT NOT NULL UNIQUE,
                    action TEXT NOT NULL, state TEXT NOT NULL, task_id TEXT, marker TEXT NOT NULL,
                    evidence_ref TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    PRIMARY KEY(registration_id,attempt_number)
                );
                CREATE TABLE IF NOT EXISTS remediation_registration_evidence(
                    evidence_ref TEXT PRIMARY KEY,
                    registration_id TEXT NOT NULL REFERENCES remediation_registrations(registration_id),
                    claim_id TEXT NOT NULL, kind TEXT NOT NULL, task_id TEXT,
                    marker TEXT NOT NULL, result_version INTEGER NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS remediation_registration_events(
                    registration_id TEXT NOT NULL REFERENCES remediation_registrations(registration_id),
                    event_id TEXT NOT NULL, event_type TEXT NOT NULL,
                    claim_id TEXT, task_id TEXT, evidence_ref TEXT,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(registration_id,event_id)
                );
                CREATE INDEX IF NOT EXISTS events_by_attempt ON events(intent_id, attempt_id, created_at);
                CREATE UNIQUE INDEX IF NOT EXISTS one_intent_per_dispatch ON intents(dispatch_id) WHERE dispatch_id IS NOT NULL;
            """)
            row = con.execute(
                "SELECT value FROM metadata WHERE key='schema_version'"
            ).fetchone()
            if row and int(row[0]) not in (5, SCHEMA_VERSION):
                raise StoreError(
                    "unsupported dependency admission schema version; migrate or preserve old store before use"
                )
            if row and int(row[0]) == 5:
                con.execute(
                    "UPDATE metadata SET value=? WHERE key='schema_version'",
                    (str(SCHEMA_VERSION),),
                )
            else:
                con.execute(
                    "INSERT OR IGNORE INTO metadata VALUES('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            scope = con.execute(
                "SELECT value FROM metadata WHERE key='store_scope'"
            ).fetchone()
            if scope and scope[0] != STORE_SCOPE:
                raise StoreError("incompatible dependency admission ledger scope")
            con.execute(
                "INSERT OR IGNORE INTO metadata VALUES('store_scope', ?)",
                (STORE_SCOPE,),
            )

    @staticmethod
    def _id(value: str, name: str) -> str:
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise ValueError(f"{name} must be a stable non-empty identifier")
        return value

    @staticmethod
    def _fp(value: str, name: str) -> str:
        if not isinstance(value, str) or not _FINGERPRINT.fullmatch(value):
            raise ValueError(f"{name} must be a lowercase SHA-256 fingerprint")
        return value

    @staticmethod
    def _reference(value: str, name: str) -> str:
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 500
            or any(ord(char) < 32 for char in value)
        ):
            raise ValueError(f"{name} must be a non-empty opaque reference")
        return value

    @staticmethod
    def _intent(row: sqlite3.Row | None) -> Intent:
        if row is None:
            raise NotFound("dependency admission intent not found")
        return Intent(
            row["intent_id"],
            row["task_id"],
            row["run_id"],
            row["campaign_id"],
            row["contract_fp"],
            row["campaign_fp"],
            row["version"],
            row["state"],
            row["attempt_id"],
            row["dispatch_id"],
            row["retry_of_dispatch_id"],
            row["proof_ref"],
            row["outcome"],
            row["intervention"],
            row["retry_limit"],
            row["retry_count"],
            row["next_attempt_at"],
        )

    def _insert_intent(
        self,
        con: sqlite3.Connection,
        *,
        intent_id: str,
        task_id: str,
        run_id: str,
        campaign_id: str,
        cfp: str,
        pfp: str,
        retry_limit: int,
    ) -> Intent:
        now = self.clock()
        try:
            con.execute(
                "INSERT INTO intents(intent_id,task_id,run_id,campaign_id,contract_fp,campaign_fp,version,state,retry_limit,created_at,updated_at) VALUES(?,?,?,?,?,?,1,'PENDING',?,?,?)",
                (
                    intent_id,
                    task_id,
                    run_id,
                    campaign_id,
                    cfp,
                    pfp,
                    retry_limit,
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise Conflict(
                "intent identifier collision in task, remediation, or other uniqueness namespace"
            ) from exc
        return self._intent(
            con.execute(
                "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
            ).fetchone()
        )

    def admit_intent(
        self,
        *,
        intent_id: str,
        task_id: str,
        run_id: str,
        campaign_id: str,
        contract_fingerprint: str,
        campaign_fingerprint: str,
        retry_limit: int = 5,
        expected_version: int | None = None,
    ) -> Intent:
        """Admit a new prerequisite intent; multiple intents may share task/run scope."""
        self._require_writable()
        intent_id, task_id, run_id, campaign_id = (
            self._id(v, n)
            for v, n in (
                (intent_id, "intent_id"),
                (task_id, "task_id"),
                (run_id, "run_id"),
                (campaign_id, "campaign_id"),
            )
        )
        cfp = self._fp(contract_fingerprint, "contract_fingerprint")
        pfp = self._fp(campaign_fingerprint, "campaign_fingerprint")
        if not 0 <= retry_limit <= 20:
            raise ValueError("retry_limit must be in [0,20]")
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
            ).fetchone()
            if row:
                current = self._intent(row)
                if (
                    current.task_id,
                    current.run_id,
                    current.campaign_id,
                    current.contract_fingerprint,
                    current.campaign_fingerprint,
                    current.retry_limit,
                ) != (task_id, run_id, campaign_id, cfp, pfp, retry_limit):
                    raise Conflict(
                        "intent id is already bound to different immutable scope"
                    )
                if expected_version is not None and current.version != expected_version:
                    raise Conflict("intent version compare-and-swap failed")
                return current
            if expected_version not in (None, 0):
                raise Conflict("new intent requires expected_version=0")
            return self._insert_intent(
                con,
                intent_id=intent_id,
                task_id=task_id,
                run_id=run_id,
                campaign_id=campaign_id,
                cfp=cfp,
                pfp=pfp,
                retry_limit=retry_limit,
            )

    def create_remediation(
        self,
        *,
        intent_id: str,
        task_id: str,
        run_id: str,
        campaign_id: str,
        prerequisite_key: str,
        contract_fingerprint: str,
        campaign_fingerprint: str,
        retry_limit: int = 5,
    ) -> tuple[Intent, bool]:
        """Dedupe by campaign + exact contract + prerequisite, across all tasks."""
        self._require_writable()
        campaign_id = self._id(campaign_id, "campaign_id")
        prerequisite_key = self._id(prerequisite_key, "prerequisite_key")
        intent_id = self._id(intent_id, "intent_id")
        task_id = self._id(task_id, "task_id")
        run_id = self._id(run_id, "run_id")
        cfp = self._fp(contract_fingerprint, "contract_fingerprint")
        pfp = self._fp(campaign_fingerprint, "campaign_fingerprint")
        if not 0 <= retry_limit <= 20:
            raise ValueError("retry_limit must be in [0,20]")
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT i.* FROM remediation_keys k JOIN intents i USING(intent_id) WHERE k.campaign_id=? AND k.prerequisite_key=? AND k.contract_fp=?",
                (campaign_id, prerequisite_key, cfp),
            ).fetchone()
            if row:
                existing = self._intent(row)
                if (
                    existing.campaign_fingerprint != pfp
                    or existing.retry_limit != retry_limit
                ):
                    raise Conflict("remediation immutable scope or retry bound changed")
                return existing, False
            count = con.execute(
                "SELECT count(*) FROM remediation_keys WHERE campaign_id=?",
                (campaign_id,),
            ).fetchone()[0]
            if count >= MAX_REMEDIATIONS_PER_CAMPAIGN:
                raise Conflict(
                    "campaign remediation bound reached; intervention required"
                )
            intent = self._insert_intent(
                con,
                intent_id=intent_id,
                task_id=task_id,
                run_id=run_id,
                campaign_id=campaign_id,
                cfp=cfp,
                pfp=pfp,
                retry_limit=retry_limit,
            )
            try:
                con.execute(
                    "INSERT INTO remediation_keys VALUES(?,?,?,?)",
                    (campaign_id, prerequisite_key, cfp, intent_id),
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict("remediation uniqueness collision") from exc
            return intent, True

    def get_intent(self, intent_id: str) -> Intent:
        with self._connect() as con:
            return self._intent(
                con.execute(
                    "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
                ).fetchone()
            )

    @staticmethod
    def _registration_key(
        approved_plan_id: str,
        run_id: str,
        project_id: str,
        campaign_id: str,
        contract_fp: str,
    ) -> tuple[str, str]:
        key = {
            "approved_plan_id": approved_plan_id,
            "run_id": run_id,
            "project_id": project_id,
            "campaign_id": campaign_id,
            "prerequisite_contract_fingerprint": contract_fp,
        }
        registration_id = "reg-" + canonical_fingerprint(key)
        return registration_id, canonical_fingerprint(key)

    @staticmethod
    def _registration(row: sqlite3.Row | None) -> RemediationRegistration:
        if row is None:
            raise NotFound("approved remediation registration not found")
        return RemediationRegistration(
            registration_id=row["registration_id"],
            approved_plan_id=row["approved_plan_id"],
            run_id=row["run_id"],
            project_id=row["project_id"],
            campaign_id=row["campaign_id"],
            prerequisite_contract_fingerprint=row["contract_fp"],
            plan_spec_fingerprint=row["plan_spec_fp"],
            marker=row["marker"],
            state=row["state"],
            version=row["version"],
            current_claim_id=row["current_claim_id"],
            task_id=row["task_id"],
            retry_limit=row["retry_limit"],
            retry_count=row["retry_count"],
            next_attempt_at=row["next_attempt_at"],
            approval_ref=row["approval_ref"],
            intervention=row["intervention"],
        )

    def _registration_event(
        self,
        con: sqlite3.Connection,
        registration_id: str,
        event_id: str,
        event_type: str,
        *,
        claim_id: str | None = None,
        task_id: str | None = None,
        evidence_ref: str | None = None,
    ) -> None:
        con.execute(
            "INSERT INTO remediation_registration_events(registration_id,event_id,event_type,claim_id,task_id,evidence_ref,created_at) VALUES(?,?,?,?,?,?,?)",
            (
                registration_id,
                event_id,
                event_type,
                claim_id,
                task_id,
                evidence_ref,
                self.clock(),
            ),
        )

    def get_or_reserve_registration(
        self,
        *,
        approved_plan_id: str,
        run_id: str,
        project_id: str,
        campaign_id: str,
        prerequisite_contract_fingerprint: str,
        plan_spec_fingerprint: str,
        source_consumer_id: str,
        authenticated_approval_ref: str,
    ) -> RemediationRegistration:
        """Durably reserve one approved create by exact plan/run/project/campaign/pin.

        ``source_consumer_id`` is an attribution row, not part of the uniqueness
        key. Different plan/spec or approval bytes on the same key hold the
        original record for intervention instead of creating a second Orca task.
        The generated marker is stable and is not a fabricated Task ID.
        """
        self._require_writable()
        approved_plan_id, run_id, project_id, campaign_id, source_consumer_id = (
            self._id(value, name)
            for value, name in (
                (approved_plan_id, "approved_plan_id"),
                (run_id, "run_id"),
                (project_id, "project_id"),
                (campaign_id, "campaign_id"),
                (source_consumer_id, "source_consumer_id"),
            )
        )
        contract_fp = self._fp(
            prerequisite_contract_fingerprint,
            "prerequisite_contract_fingerprint",
        )
        plan_fp = self._fp(plan_spec_fingerprint, "plan_spec_fingerprint")
        approval_ref = self._reference(
            authenticated_approval_ref, "authenticated_approval_ref"
        )
        registration_id, key_fp = self._registration_key(
            approved_plan_id, run_id, project_id, campaign_id, contract_fp
        )
        marker = "mjobs-remediation-" + canonical_fingerprint(
            {"registration_key": key_fp, "plan_spec_fingerprint": plan_fp}
        )
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT * FROM remediation_registrations WHERE registration_id=?",
                (registration_id,),
            ).fetchone()
            if row:
                current = self._registration(row)
                if (
                    current.plan_spec_fingerprint != plan_fp
                    or current.approval_ref != approval_ref
                    or current.marker != marker
                ):
                    if current.state != "INTERVENTION":
                        con.execute(
                            "UPDATE remediation_registrations SET state='INTERVENTION',version=version+1,intervention='Conflicting immutable approved plan or approval reference; coordinator intervention required.',updated_at=? WHERE registration_id=? AND version=?",
                            (self.clock(), registration_id, current.version),
                        )
                        self._registration_event(
                            con,
                            registration_id,
                            f"plan-conflict:{canonical_fingerprint({'plan': plan_fp, 'approval': approval_ref})}",
                            "PLAN_CONFLICT",
                        )
                        row = con.execute(
                            "SELECT * FROM remediation_registrations WHERE registration_id=?",
                            (registration_id,),
                        ).fetchone()
                        current = self._registration(row)
                    return current
                con.execute(
                    "INSERT OR IGNORE INTO remediation_registration_consumers VALUES(?,?,?)",
                    (registration_id, source_consumer_id, self.clock()),
                )
                return current

            now = self.clock()
            try:
                con.execute(
                    "INSERT INTO remediation_registrations(registration_id,approved_plan_id,run_id,project_id,campaign_id,contract_fp,plan_spec_fp,marker,approval_ref,state,version,current_claim_id,task_id,bound_ref,retry_limit,retry_count,next_attempt_at,intervention,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,'PENDING',0,NULL,NULL,NULL,?,0,NULL,NULL,?,?)",
                    (
                        registration_id,
                        approved_plan_id,
                        run_id,
                        project_id,
                        campaign_id,
                        contract_fp,
                        plan_fp,
                        marker,
                        approval_ref,
                        REGISTRATION_RETRY_LIMIT,
                        now,
                        now,
                    ),
                )
                con.execute(
                    "INSERT INTO remediation_registration_consumers VALUES(?,?,?)",
                    (registration_id, source_consumer_id, now),
                )
                self._registration_event(
                    con, registration_id, "reserved", "REGISTRATION_RESERVED"
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict(
                    "registration marker or scope uniqueness collision"
                ) from exc
            return self._registration(
                con.execute(
                    "SELECT * FROM remediation_registrations WHERE registration_id=?",
                    (registration_id,),
                ).fetchone()
            )

    def get_registration(
        self,
        registration_id: str | None = None,
        *,
        approved_plan_id: str | None = None,
        run_id: str | None = None,
        project_id: str | None = None,
        campaign_id: str | None = None,
        prerequisite_contract_fingerprint: str | None = None,
        plan_spec_fingerprint: str | None = None,
    ) -> RemediationRegistration:
        """Read current registration by deterministic ID or its exact immutable key."""
        if registration_id is not None:
            registration_id = self._id(registration_id, "registration_id")
            query = "SELECT * FROM remediation_registrations WHERE registration_id=?"
            parameters = (registration_id,)
        else:
            values = (approved_plan_id, run_id, project_id, campaign_id)
            if (
                any(value is None for value in values)
                or prerequisite_contract_fingerprint is None
                or plan_spec_fingerprint is None
            ):
                raise ValueError(
                    "registration_id or the complete exact registration key is required"
                )
            approved_plan_id, run_id, project_id, campaign_id = (
                self._id(value, name)
                for value, name in zip(
                    values,
                    ("approved_plan_id", "run_id", "project_id", "campaign_id"),
                )
            )
            contract_fp = self._fp(
                prerequisite_contract_fingerprint,
                "prerequisite_contract_fingerprint",
            )
            expected_plan_fp = self._fp(plan_spec_fingerprint, "plan_spec_fingerprint")
            key, _ = self._registration_key(
                approved_plan_id, run_id, project_id, campaign_id, contract_fp
            )
            query = "SELECT * FROM remediation_registrations WHERE registration_id=?"
            parameters = (key,)
        with self._connect() as con:
            current = self._registration(con.execute(query, parameters).fetchone())
            if (
                registration_id is None
                and current.plan_spec_fingerprint != expected_plan_fp
            ):
                raise Conflict(
                    "registration plan/spec fingerprint differs from exact lookup"
                )
            return current

    def claim_create(
        self, registration_id: str, *, expected_version: int, claim_id: str
    ) -> RemediationRegistration:
        """CAS the sole durable create action before any Orca side effect.

        Only the fresh pending-to-creating transition returns create authority.
        Replaying a claim after restart or while it is unresolved is a conflict;
        callers must read status or reconcile the effect, never repeat the create.
        """
        self._require_writable()
        registration_id = self._id(registration_id, "registration_id")
        claim_id = self._id(claim_id, "claim_id")
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT * FROM remediation_registrations WHERE registration_id=?",
                (registration_id,),
            ).fetchone()
            cur = self._registration(row)
            if cur.version != expected_version:
                raise Conflict("registration version compare-and-swap failed")
            if cur.state != "PENDING":
                raise Conflict(f"registration is not claimable from {cur.state}")
            if cur.next_attempt_at is not None and cur.next_attempt_at > self.clock():
                raise Conflict("registration retry backoff has not elapsed")
            attempt_number = cur.retry_count + 1
            now = self.clock()
            try:
                con.execute(
                    "INSERT INTO remediation_registration_attempts(registration_id,attempt_number,claim_id,action,state,task_id,marker,evidence_ref,created_at,updated_at) VALUES(?,?,?,'CREATE_ORCA_REMEDIATION_TASK','CLAIMED',NULL,?,NULL,?,?)",
                    (registration_id, attempt_number, claim_id, cur.marker, now, now),
                )
                con.execute(
                    "UPDATE remediation_registrations SET state='CREATING',version=version+1,current_claim_id=?,next_attempt_at=NULL,intervention=NULL,updated_at=? WHERE registration_id=? AND version=? AND state='PENDING'",
                    (claim_id, now, registration_id, expected_version),
                )
                self._registration_event(
                    con,
                    registration_id,
                    f"claim:{claim_id}",
                    "CREATE_CLAIMED",
                    claim_id=claim_id,
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict(
                    "registration claim or attempt identity collision"
                ) from exc
            return self._registration(
                con.execute(
                    "SELECT * FROM remediation_registrations WHERE registration_id=?",
                    (registration_id,),
                ).fetchone()
            )

    def _bind_created_task(
        self,
        registration_id: str,
        *,
        expected_version: int,
        claim_id: str,
        actual_task_id: str,
        marker: str,
        authenticated_ref: str,
        evidence_kind: str,
    ) -> RemediationRegistration:
        self._require_writable()
        registration_id = self._id(registration_id, "registration_id")
        claim_id = self._id(claim_id, "claim_id")
        actual_task_id = self._id(actual_task_id, "actual_task_id")
        marker = self._id(marker, "marker")
        authenticated_ref = self._reference(authenticated_ref, "authenticated_ref")
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            cur = self._registration(
                con.execute(
                    "SELECT * FROM remediation_registrations WHERE registration_id=?",
                    (registration_id,),
                ).fetchone()
            )
            if cur.state in ("CREATED", "INTERVENTION") and cur.task_id is not None:
                binding = con.execute(
                    "SELECT bound_ref FROM remediation_registrations WHERE registration_id=?",
                    (registration_id,),
                ).fetchone()
                evidence = con.execute(
                    "SELECT * FROM remediation_registration_evidence WHERE evidence_ref=?",
                    (authenticated_ref,),
                ).fetchone()
                if (
                    cur.current_claim_id == claim_id
                    and cur.task_id == actual_task_id
                    and cur.marker == marker
                    and binding is not None
                    and binding["bound_ref"] == authenticated_ref
                    and cur.registration_id == registration_id
                    and cur.state in ("CREATED", "INTERVENTION")
                    and evidence is not None
                    and evidence["registration_id"] == registration_id
                    and evidence["claim_id"] == claim_id
                    and evidence["kind"] == evidence_kind
                    and evidence["task_id"] == actual_task_id
                    and evidence["marker"] == marker
                ):
                    return cur
                raise Conflict(
                    "registration is already bound to a different task receipt"
                )
            if cur.version != expected_version:
                raise Conflict("registration version compare-and-swap failed")
            if (
                cur.state not in ("CREATING", "UNKNOWN", "INTERVENTION")
                or cur.current_claim_id != claim_id
                or cur.task_id is not None
            ):
                raise Conflict(
                    "task receipt is stale or registration is not awaiting a bind"
                )
            if marker != cur.marker:
                raise InvalidProof(
                    "returned Orca task marker differs from reserved marker"
                )
            attempt = con.execute(
                "SELECT * FROM remediation_registration_attempts WHERE registration_id=? AND claim_id=?",
                (registration_id, claim_id),
            ).fetchone()
            if attempt is None or attempt["marker"] != marker:
                raise InvalidProof("task receipt has no matching durable create claim")
            if attempt["state"] not in ("CLAIMED", "UNKNOWN"):
                raise Conflict("create claim is already settled")
            try:
                con.execute(
                    "INSERT INTO remediation_registration_evidence VALUES(?,?,?,?,?,?,?,?)",
                    (
                        authenticated_ref,
                        registration_id,
                        claim_id,
                        evidence_kind,
                        actual_task_id,
                        marker,
                        cur.version + 1,
                        self.clock(),
                    ),
                )
                if cur.state == "INTERVENTION":
                    con.execute(
                        "UPDATE remediation_registration_attempts SET state='EFFECT_RECORDED_INTERVENTION',task_id=?,evidence_ref=?,updated_at=? WHERE registration_id=? AND claim_id=? AND state IN ('CLAIMED','UNKNOWN')",
                        (
                            actual_task_id,
                            authenticated_ref,
                            self.clock(),
                            registration_id,
                            claim_id,
                        ),
                    )
                    con.execute(
                        "UPDATE remediation_registrations SET version=version+1,task_id=?,bound_ref=?,updated_at=? WHERE registration_id=? AND version=? AND state='INTERVENTION' AND current_claim_id=? AND task_id IS NULL",
                        (
                            actual_task_id,
                            authenticated_ref,
                            self.clock(),
                            registration_id,
                            expected_version,
                            claim_id,
                        ),
                    )
                    event_type = "INTERVENTION_EFFECT_RECORDED"
                else:
                    con.execute(
                        "UPDATE remediation_registration_attempts SET state='CREATED',task_id=?,evidence_ref=?,updated_at=? WHERE registration_id=? AND claim_id=? AND state IN ('CLAIMED','UNKNOWN')",
                        (
                            actual_task_id,
                            authenticated_ref,
                            self.clock(),
                            registration_id,
                            claim_id,
                        ),
                    )
                    con.execute(
                        "UPDATE remediation_registrations SET state='CREATED',version=version+1,task_id=?,bound_ref=?,intervention=NULL,updated_at=? WHERE registration_id=? AND version=? AND current_claim_id=? AND task_id IS NULL",
                        (
                            actual_task_id,
                            authenticated_ref,
                            self.clock(),
                            registration_id,
                            expected_version,
                            claim_id,
                        ),
                    )
                    event_type = evidence_kind
                self._registration_event(
                    con,
                    registration_id,
                    f"created:{claim_id}",
                    event_type,
                    claim_id=claim_id,
                    task_id=actual_task_id,
                    evidence_ref=authenticated_ref,
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict(
                    "task ID or authenticated registration evidence is already bound"
                ) from exc
            return self._registration(
                con.execute(
                    "SELECT * FROM remediation_registrations WHERE registration_id=?",
                    (registration_id,),
                ).fetchone()
            )

    def bind_created_task(
        self,
        registration_id: str,
        *,
        expected_version: int,
        claim_id: str,
        actual_task_id: str,
        marker: str,
        authenticated_receipt_ref: str,
    ) -> RemediationRegistration:
        """Bind only the actual Task ID and marker from an authenticated create receipt."""
        return self._bind_created_task(
            registration_id,
            expected_version=expected_version,
            claim_id=claim_id,
            actual_task_id=actual_task_id,
            marker=marker,
            authenticated_ref=authenticated_receipt_ref,
            evidence_kind="CREATE_RECEIPT",
        )

    def reconcile_created_task(
        self,
        registration_id: str,
        *,
        expected_version: int,
        claim_id: str,
        actual_task_id: str,
        marker: str,
        authenticated_readback_ref: str,
    ) -> RemediationRegistration:
        """Bind positive trusted existing-marker readback after a lost response."""
        return self._bind_created_task(
            registration_id,
            expected_version=expected_version,
            claim_id=claim_id,
            actual_task_id=actual_task_id,
            marker=marker,
            authenticated_ref=authenticated_readback_ref,
            evidence_kind="POSITIVE_MARKER_READBACK",
        )

    def mark_create_uncertain(
        self,
        registration_id: str,
        *,
        expected_version: int,
        claim_id: str,
        authenticated_uncertainty_ref: str,
    ) -> RemediationRegistration:
        """Persist ambiguity without allowing lease/restart-based reissue."""
        self._require_writable()
        registration_id = self._id(registration_id, "registration_id")
        claim_id = self._id(claim_id, "claim_id")
        uncertainty_ref = self._reference(
            authenticated_uncertainty_ref, "authenticated_uncertainty_ref"
        )
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            cur = self._registration(
                con.execute(
                    "SELECT * FROM remediation_registrations WHERE registration_id=?",
                    (registration_id,),
                ).fetchone()
            )
            if cur.state == "UNKNOWN" and cur.current_claim_id == claim_id:
                prior = con.execute(
                    "SELECT * FROM remediation_registration_evidence WHERE evidence_ref=?",
                    (uncertainty_ref,),
                ).fetchone()
                if (
                    prior is not None
                    and prior["registration_id"] == registration_id
                    and prior["claim_id"] == claim_id
                    and prior["kind"] == "UNCERTAIN"
                    and prior["result_version"] == cur.version
                ):
                    return cur
                raise Conflict(
                    "uncertainty replay differs or no longer describes current state"
                )
            if cur.version != expected_version:
                raise Conflict("registration version compare-and-swap failed")
            if cur.state != "CREATING" or cur.current_claim_id != claim_id:
                raise Conflict(
                    "uncertainty report targets stale or inactive create claim"
                )
            attempt = con.execute(
                "SELECT 1 FROM remediation_registration_attempts WHERE registration_id=? AND claim_id=? AND state='CLAIMED'",
                (registration_id, claim_id),
            ).fetchone()
            if attempt is None:
                raise Conflict("create claim is not active")
            now = self.clock()
            try:
                con.execute(
                    "INSERT INTO remediation_registration_evidence VALUES(?,?,?,?,?,?,?,?)",
                    (
                        uncertainty_ref,
                        registration_id,
                        claim_id,
                        "UNCERTAIN",
                        None,
                        cur.marker,
                        cur.version + 1,
                        now,
                    ),
                )
                con.execute(
                    "UPDATE remediation_registration_attempts SET state='UNKNOWN',evidence_ref=?,updated_at=? WHERE registration_id=? AND claim_id=? AND state='CLAIMED'",
                    (uncertainty_ref, now, registration_id, claim_id),
                )
                con.execute(
                    "UPDATE remediation_registrations SET state='UNKNOWN',version=version+1,updated_at=? WHERE registration_id=? AND version=? AND current_claim_id=?",
                    (now, registration_id, expected_version, claim_id),
                )
                self._registration_event(
                    con,
                    registration_id,
                    f"uncertain:{claim_id}",
                    "CREATE_UNCERTAIN",
                    claim_id=claim_id,
                    evidence_ref=uncertainty_ref,
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict("uncertainty evidence reference collision") from exc
            return self._registration(
                con.execute(
                    "SELECT * FROM remediation_registrations WHERE registration_id=?",
                    (registration_id,),
                ).fetchone()
            )

    def authorize_no_effect_retry(
        self,
        registration_id: str,
        *,
        expected_version: int,
        claim_id: str,
        authenticated_no_effect_ref: str,
    ) -> RemediationRegistration:
        """Retry a create only on caller-authenticated conclusive exact no-effect proof."""
        self._require_writable()
        registration_id = self._id(registration_id, "registration_id")
        claim_id = self._id(claim_id, "claim_id")
        no_effect_ref = self._reference(
            authenticated_no_effect_ref, "authenticated_no_effect_ref"
        )
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            cur = self._registration(
                con.execute(
                    "SELECT * FROM remediation_registrations WHERE registration_id=?",
                    (registration_id,),
                ).fetchone()
            )
            prior = con.execute(
                "SELECT * FROM remediation_registration_evidence WHERE evidence_ref=?",
                (no_effect_ref,),
            ).fetchone()
            if prior:
                if (
                    prior["registration_id"] != registration_id
                    or prior["claim_id"] != claim_id
                    or prior["kind"] != "NO_EFFECT"
                    or prior["marker"] != cur.marker
                ):
                    raise Conflict("no-effect evidence is already bound elsewhere")
                if prior["result_version"] == cur.version:
                    return cur
                raise Conflict("no-effect retry authorization was already consumed")
            if cur.version != expected_version:
                raise Conflict("registration version compare-and-swap failed")
            if (
                cur.state not in ("CREATING", "UNKNOWN")
                or cur.current_claim_id != claim_id
                or cur.task_id is not None
            ):
                raise Conflict(
                    "no-effect proof does not bind the current unresolved claim"
                )
            attempt = con.execute(
                "SELECT * FROM remediation_registration_attempts WHERE registration_id=? AND claim_id=?",
                (registration_id, claim_id),
            ).fetchone()
            if attempt is None or attempt["state"] not in ("CLAIMED", "UNKNOWN"):
                raise Conflict(
                    "no-effect proof does not target an unresolved create attempt"
                )
            now = self.clock()
            result_version = cur.version + 1
            try:
                con.execute(
                    "INSERT INTO remediation_registration_evidence VALUES(?,?,?,?,?,?,?,?)",
                    (
                        no_effect_ref,
                        registration_id,
                        claim_id,
                        "NO_EFFECT",
                        None,
                        cur.marker,
                        result_version,
                        now,
                    ),
                )
                con.execute(
                    "UPDATE remediation_registration_attempts SET state='NO_EFFECT',evidence_ref=?,updated_at=? WHERE registration_id=? AND claim_id=? AND state IN ('CLAIMED','UNKNOWN')",
                    (no_effect_ref, now, registration_id, claim_id),
                )
                if cur.retry_count >= cur.retry_limit:
                    con.execute(
                        "UPDATE remediation_registrations SET state='INTERVENTION',version=version+1,intervention='Immutable create retry bound reached; coordinator intervention required.',updated_at=? WHERE registration_id=? AND version=? AND current_claim_id=? AND task_id IS NULL",
                        (now, registration_id, expected_version, claim_id),
                    )
                    event_type = "NO_EFFECT_RETRY_LIMIT_REACHED"
                else:
                    next_retry_at = now + min(MAX_BACKOFF_SECONDS, 2**cur.retry_count)
                    con.execute(
                        "UPDATE remediation_registrations SET state='PENDING',version=version+1,current_claim_id=NULL,retry_count=retry_count+1,next_attempt_at=?,intervention=NULL,updated_at=? WHERE registration_id=? AND version=? AND current_claim_id=? AND task_id IS NULL",
                        (
                            next_retry_at,
                            now,
                            registration_id,
                            expected_version,
                            claim_id,
                        ),
                    )
                    event_type = "NO_EFFECT_RETRY_AUTHORIZED"
                self._registration_event(
                    con,
                    registration_id,
                    f"no-effect:{claim_id}",
                    event_type,
                    claim_id=claim_id,
                    evidence_ref=no_effect_ref,
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict("no-effect evidence reference collision") from exc
            return self._registration(
                con.execute(
                    "SELECT * FROM remediation_registrations WHERE registration_id=?",
                    (registration_id,),
                ).fetchone()
            )

    def registration_history(
        self, registration_id: str
    ) -> dict[str, list[dict[str, Any]]]:
        """Read bounded create-attempt metadata and event lineage without worker data."""
        registration_id = self._id(registration_id, "registration_id")
        with self._connect() as con:
            self._registration(
                con.execute(
                    "SELECT * FROM remediation_registrations WHERE registration_id=?",
                    (registration_id,),
                ).fetchone()
            )
            attempts = con.execute(
                "SELECT attempt_number,claim_id,action,state,task_id,marker,evidence_ref,created_at,updated_at FROM remediation_registration_attempts WHERE registration_id=? ORDER BY attempt_number",
                (registration_id,),
            ).fetchall()
            events = con.execute(
                "SELECT event_id,event_type,claim_id,task_id,evidence_ref,created_at FROM remediation_registration_events WHERE registration_id=? ORDER BY created_at,event_id",
                (registration_id,),
            ).fetchall()
            return {
                "attempts": [dict(row) for row in attempts],
                "events": [dict(row) for row in events],
            }

    def registration_consumers(self, registration_id: str) -> list[dict[str, Any]]:
        """Read consumer attribution separately from registration identity."""
        registration_id = self._id(registration_id, "registration_id")
        with self._connect() as con:
            self._registration(
                con.execute(
                    "SELECT * FROM remediation_registrations WHERE registration_id=?",
                    (registration_id,),
                ).fetchone()
            )
            rows = con.execute(
                "SELECT source_consumer_id,first_seen_at FROM remediation_registration_consumers WHERE registration_id=? ORDER BY source_consumer_id",
                (registration_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def claim_delivery(
        self,
        intent_id: str,
        *,
        expected_version: int,
        attempt_id: str,
    ) -> Intent:
        """Persist attempt before Orca's side effect; dispatch ID is bound afterward."""
        self._require_writable()
        attempt_id = self._id(attempt_id, "attempt_id")
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
            ).fetchone()
            cur = self._intent(row)
            if cur.version != expected_version:
                raise Conflict("intent version compare-and-swap failed")
            if cur.state != "PENDING":
                raise Conflict(f"intent is not claimable from {cur.state}")
            if (
                row["next_attempt_at"] is not None
                and row["next_attempt_at"] > self.clock()
            ):
                raise Conflict("backoff window has not elapsed")
            con.execute(
                "UPDATE intents SET version=version+1,state='CLAIMED',attempt_id=?,dispatch_id=NULL,updated_at=? WHERE intent_id=? AND version=? AND state='PENDING'",
                (attempt_id, self.clock(), intent_id, expected_version),
            )
            try:
                self._event_insert(
                    con,
                    intent_id,
                    attempt_id,
                    f"claim:{attempt_id}",
                    "CLAIMED",
                    {"attempt_id": attempt_id},
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict("attempt or claim event identity collision") from exc
            return self._intent(
                con.execute(
                    "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
                ).fetchone()
            )

    def bind_dispatch(
        self,
        intent_id: str,
        *,
        expected_version: int,
        attempt_id: str,
        actual_dispatch_id: str,
        authenticated_receipt_ref: str,
    ) -> Intent:
        """Bind Orca's post-side-effect ID to its exact attempt and receipt.

        The caller authenticates the receipt at the Orca boundary. Replaying the
        exact binding is idempotent while it still names the current attempt,
        including after result recording. A historical binding from a superseded
        attempt is never returned as confirmation of the current intent.
        Conflicting IDs or receipt references fail closed.
        """
        self._require_writable()
        attempt_id = self._id(attempt_id, "attempt_id")
        actual_dispatch_id = self._id(actual_dispatch_id, "actual_dispatch_id")
        authenticated_receipt_ref = self._id(
            authenticated_receipt_ref, "authenticated_receipt_ref"
        )
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            cur = self._intent(
                con.execute(
                    "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
                ).fetchone()
            )
            bound = con.execute(
                "SELECT * FROM dispatches WHERE intent_id=? AND attempt_id=? AND action='START'",
                (intent_id, attempt_id),
            ).fetchone()
            if bound:
                if (
                    bound["dispatch_id"] != actual_dispatch_id
                    or bound["authenticated_receipt_ref"] != authenticated_receipt_ref
                ):
                    raise Conflict(
                        "attempt is already bound to a different dispatch receipt"
                    )
                if (
                    cur.attempt_id != attempt_id
                    or cur.dispatch_id != actual_dispatch_id
                ):
                    raise Conflict(
                        "dispatch receipt replay targets a superseded attempt"
                    )
                return cur
            if cur.version != expected_version:
                raise Conflict("intent version compare-and-swap failed")
            if cur.attempt_id != attempt_id or cur.state not in ("CLAIMED", "UNKNOWN"):
                raise Conflict(
                    "dispatch receipt is stale or intent is not awaiting a bind"
                )
            if cur.dispatch_id is not None:
                raise Conflict("intent already has a different accepted dispatch")
            try:
                con.execute(
                    "INSERT INTO dispatches(dispatch_id,intent_id,attempt_id,action,authenticated_receipt_ref,created_at) VALUES(?,?,?,'START',?,?)",
                    (
                        actual_dispatch_id,
                        intent_id,
                        attempt_id,
                        authenticated_receipt_ref,
                        self.clock(),
                    ),
                )
                con.execute(
                    "UPDATE intents SET version=version+1,dispatch_id=?,updated_at=? WHERE intent_id=? AND version=? AND attempt_id=?",
                    (
                        actual_dispatch_id,
                        self.clock(),
                        intent_id,
                        expected_version,
                        attempt_id,
                    ),
                )
                self._event_insert(
                    con,
                    intent_id,
                    attempt_id,
                    f"bind:{actual_dispatch_id}",
                    "DISPATCH_BOUND",
                    {
                        "dispatch_id": actual_dispatch_id,
                        "receipt_ref": authenticated_receipt_ref,
                    },
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict("dispatch or receipt uniqueness collision") from exc
            return self._intent(
                con.execute(
                    "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
                ).fetchone()
            )

    def _event_insert(self, con, intent_id, attempt_id, event_id, event_type, payload):
        encoded = _canonical_json(payload)
        if len(encoded.encode("utf-8")) > 65536:
            raise ValueError("event payload exceeds 64 KiB")
        con.execute(
            "INSERT INTO events VALUES(?,?,?,?,?,?)",
            (intent_id, attempt_id, event_id, event_type, encoded, self.clock()),
        )

    def record_event(
        self,
        intent_id: str,
        *,
        attempt_id: str,
        event_id: str,
        event_type: str,
        payload: Any,
    ) -> bool:
        """Append an attempt event idempotently without changing intent state.

        ``ORCA_BLOCKER_REPORT`` is the sole event permitted after a terminal
        worker result: its payload must bind the stored intent scope and exact
        dispatch, and the same attempt must already have a bound ``FAILED``
        result. This append grants no claim, retry, or proof authority.
        """
        self._require_writable()
        attempt_id = self._id(attempt_id, "attempt_id")
        event_id = self._id(event_id, "event_id")
        if not event_type or len(event_type) > 80:
            raise ValueError("event_type must be 1-80 characters")
        encoded = _canonical_json(payload)
        if len(encoded.encode("utf-8")) > 65536:
            raise ValueError("event payload exceeds 64 KiB")
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            cur = self._intent(
                con.execute(
                    "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
                ).fetchone()
            )
            if event_type == "ORCA_BLOCKER_REPORT":
                # A retained report may arrive after the worker's authoritative
                # FAILED result. It is append-only evidence: validate its exact
                # current binding and stored failure lineage, without changing
                # eligibility, proof, retry, or dispatch state.
                if not isinstance(payload, dict):
                    raise InvalidProof("blocker report payload must be an object")
                report_dispatch = self._id(
                    payload.get("dispatch_id"), "payload.dispatch_id"
                )
                expected_scope = {
                    "task_id": cur.task_id,
                    "run_id": cur.run_id,
                    "campaign_id": cur.campaign_id,
                    "contract_fingerprint": cur.contract_fingerprint,
                    "campaign_fingerprint": cur.campaign_fingerprint,
                }
                if any(
                    payload.get(key) != value for key, value in expected_scope.items()
                ):
                    raise InvalidProof(
                        "blocker report scope differs from admitted intent"
                    )
                if (
                    cur.state != "FAILED"
                    or cur.attempt_id != attempt_id
                    or cur.dispatch_id != report_dispatch
                ):
                    raise Conflict(
                        "blocker report belongs to a stale or non-failed attempt"
                    )
                dispatch = con.execute(
                    "SELECT 1 FROM dispatches WHERE dispatch_id=? AND intent_id=? AND attempt_id=? AND action='START'",
                    (report_dispatch, intent_id, attempt_id),
                ).fetchone()
                result = con.execute(
                    "SELECT event_type,payload_json FROM events WHERE intent_id=? AND attempt_id=? AND event_id=?",
                    (intent_id, attempt_id, f"result:{attempt_id}:{report_dispatch}"),
                ).fetchone()
                if (
                    not dispatch
                    or not result
                    or result["event_type"] != "WORKER_RESULT"
                ):
                    raise InvalidProof("blocker report lacks exact bound worker result")
                try:
                    result_payload = json.loads(result["payload_json"])
                except (TypeError, json.JSONDecodeError) as exc:
                    raise InvalidProof("bound worker result is unreadable") from exc
                if (
                    result_payload.get("result") != "FAILED"
                    or result_payload.get("dispatch_id") != report_dispatch
                ):
                    raise InvalidProof(
                        "blocker report requires the exact settled FAILED result"
                    )
            elif cur.attempt_id != attempt_id or cur.state not in (
                "CLAIMED",
                "UNKNOWN",
                "DISPATCHED",
            ):
                raise Conflict("event belongs to stale or inactive attempt")
            old = con.execute(
                "SELECT event_type,payload_json FROM events WHERE intent_id=? AND attempt_id=? AND event_id=?",
                (intent_id, attempt_id, event_id),
            ).fetchone()
            if old:
                if old["event_type"] != event_type or old["payload_json"] != encoded:
                    raise Conflict("duplicate event id has different payload")
                return False
            try:
                con.execute(
                    "INSERT INTO events VALUES(?,?,?,?,?,?)",
                    (
                        intent_id,
                        attempt_id,
                        event_id,
                        event_type,
                        encoded,
                        self.clock(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict("event identity collision") from exc
            return True

    def record_worker_result(
        self,
        intent_id: str,
        *,
        attempt_id: str,
        dispatch_id: str,
        result: str,
        outcome: str,
    ) -> Intent:
        """Apply authenticated, attempt- and dispatch-bound worker result idempotently."""
        self._require_writable()
        attempt_id = self._id(attempt_id, "attempt_id")
        dispatch_id = self._id(dispatch_id, "dispatch_id")
        if result not in ("SUCCEEDED", "FAILED", "UNKNOWN", "BLOCKED"):
            raise ValueError("unsupported worker result")
        if not outcome or len(outcome) > 2000:
            raise ValueError("outcome must be 1-2000 characters")
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
            ).fetchone()
            cur = self._intent(row)
            event_id = f"result:{attempt_id}:{dispatch_id}"
            payload = {"dispatch_id": dispatch_id, "result": result, "outcome": outcome}
            prior = con.execute(
                "SELECT event_type,payload_json FROM events WHERE intent_id=? AND attempt_id=? AND event_id=?",
                (intent_id, attempt_id, event_id),
            ).fetchone()
            encoded = _canonical_json(payload)
            if prior:
                if (
                    prior["event_type"] != "WORKER_RESULT"
                    or prior["payload_json"] != encoded
                ):
                    raise Conflict("result replay payload differs")
                if cur.attempt_id != attempt_id or cur.dispatch_id != dispatch_id:
                    raise Conflict("result replay targets stale attempt")
                return cur
            if (
                cur.attempt_id != attempt_id
                or cur.dispatch_id != dispatch_id
                or cur.state not in ("CLAIMED", "DISPATCHED")
            ):
                raise Conflict("result is stale or dispatch ID differs")
            if result == "SUCCEEDED":
                state, retry_at, intervention = "SUCCEEDED", None, None
            elif result == "UNKNOWN":
                state, retry_at, intervention = (
                    "UNKNOWN",
                    None,
                    "External effect uncertain; authenticated reconciliation required.",
                )
            elif result == "BLOCKED":
                state, retry_at, intervention = (
                    "INTERVENTION",
                    None,
                    "Blocked result needs coordinator review.",
                )
            else:
                state, retry_at, intervention = (
                    "FAILED",
                    None,
                    (
                        "Worker reported a settled failure; independent current prerequisite verification is required before retry."
                    ),
                )
            con.execute(
                "UPDATE intents SET version=version+1,state=?,outcome=?,retry_count=retry_count+?,next_attempt_at=?,intervention=?,updated_at=? WHERE intent_id=? AND version=? AND attempt_id=? AND dispatch_id=?",
                (
                    state,
                    outcome,
                    0,
                    retry_at,
                    intervention,
                    self.clock(),
                    intent_id,
                    cur.version,
                    attempt_id,
                    dispatch_id,
                ),
            )
            self._event_insert(
                con, intent_id, attempt_id, event_id, "WORKER_RESULT", payload
            )
            return self._intent(
                con.execute(
                    "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
                ).fetchone()
            )

    def authorize_failed_retry(
        self,
        intent_id: str,
        *,
        expected_version: int,
        attempt_id: str,
        failed_dispatch_id: str,
        authenticated_settled_failure_ref: str,
        verified_prerequisite_ref: str,
    ) -> Intent:
        """Schedule one bounded retry after a known bound failure has settled.

        The caller must authenticate both evidence references and establish that
        the prerequisite proof is current and independent. This method binds each
        opaque reference to the stored task/run/campaign/contract scope, exact
        failed attempt and dispatch; it does not itself establish their authority.
        This transition is distinct from NO_EFFECT: a real dispatch remains in
        immutable dispatch history and is exposed as ``retry_of_dispatch_id`` on
        the original intent while the next attempt is unbound.
        """
        self._require_writable()
        intent_id = self._id(intent_id, "intent_id")
        attempt_id = self._id(attempt_id, "attempt_id")
        failed_dispatch_id = self._id(failed_dispatch_id, "failed_dispatch_id")
        failure_ref = self._reference(
            authenticated_settled_failure_ref, "authenticated_settled_failure_ref"
        )
        prerequisite_ref = self._reference(
            verified_prerequisite_ref, "verified_prerequisite_ref"
        )
        if failure_ref == prerequisite_ref:
            raise InvalidProof("failure and prerequisite evidence must be independent")

        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            cur = self._intent(
                con.execute(
                    "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
                ).fetchone()
            )
            prior = con.execute(
                "SELECT * FROM failed_retry_authorizations WHERE intent_id=? AND failed_attempt_id=? AND failed_dispatch_id=?",
                (intent_id, attempt_id, failed_dispatch_id),
            ).fetchone()
            if prior:
                exact_scope = (
                    prior["task_id"],
                    prior["run_id"],
                    prior["campaign_id"],
                    prior["contract_fp"],
                    prior["campaign_fp"],
                ) == (
                    cur.task_id,
                    cur.run_id,
                    cur.campaign_id,
                    cur.contract_fingerprint,
                    cur.campaign_fingerprint,
                )
                if (
                    prior["settled_failure_ref"] != failure_ref
                    or prior["verified_prerequisite_ref"] != prerequisite_ref
                    or not exact_scope
                ):
                    raise Conflict(
                        "failed retry authorization evidence or scope differs"
                    )
                if cur.version == prior["result_version"]:
                    return cur
                raise Conflict("failed retry authorization was already consumed")

            if cur.version != expected_version:
                raise Conflict("intent version compare-and-swap failed")
            if (
                cur.state != "FAILED"
                or cur.attempt_id != attempt_id
                or cur.dispatch_id != failed_dispatch_id
            ):
                raise Conflict("retry requires the exact current bound settled failure")
            dispatch = con.execute(
                "SELECT 1 FROM dispatches WHERE dispatch_id=? AND intent_id=? AND attempt_id=? AND action='START'",
                (failed_dispatch_id, intent_id, attempt_id),
            ).fetchone()
            result_event = con.execute(
                "SELECT payload_json FROM events WHERE intent_id=? AND attempt_id=? AND event_id=? AND event_type='WORKER_RESULT'",
                (intent_id, attempt_id, f"result:{attempt_id}:{failed_dispatch_id}"),
            ).fetchone()
            if not dispatch or not result_event:
                raise InvalidProof(
                    "settled failure is not backed by its bound dispatch result"
                )
            try:
                result_payload = json.loads(result_event["payload_json"])
            except (TypeError, json.JSONDecodeError) as exc:
                raise InvalidProof("settled worker result is unreadable") from exc
            if (
                result_payload.get("result") != "FAILED"
                or result_payload.get("dispatch_id") != failed_dispatch_id
            ):
                raise InvalidProof("exact worker result does not prove settled failure")
            if cur.retry_count >= cur.retry_limit:
                raise Conflict(
                    "immutable retry limit reached; coordinator intervention required"
                )

            prior_refs = con.execute(
                "SELECT 1 FROM failed_retry_authorizations WHERE settled_failure_ref IN (?,?) OR verified_prerequisite_ref IN (?,?)",
                (failure_ref, prerequisite_ref, failure_ref, prerequisite_ref),
            ).fetchone()
            prior_readback = con.execute(
                "SELECT 1 FROM proofs WHERE proof_ref IN (?,?) UNION ALL SELECT 1 FROM dispatches WHERE authenticated_receipt_ref IN (?,?) LIMIT 1",
                (failure_ref, prerequisite_ref, failure_ref, prerequisite_ref),
            ).fetchone()
            if prior_refs or prior_readback:
                raise Conflict(
                    "retry evidence reference was already consumed in another scope"
                )

            next_retry_count = cur.retry_count + 1
            next_attempt_at = self.clock() + min(
                MAX_BACKOFF_SECONDS, 2 ** min(cur.retry_count, 16)
            )
            result_version = cur.version + 1
            try:
                con.execute(
                    "INSERT INTO failed_retry_authorizations(intent_id,failed_attempt_id,failed_dispatch_id,settled_failure_ref,verified_prerequisite_ref,task_id,run_id,campaign_id,contract_fp,campaign_fp,result_version,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        intent_id,
                        attempt_id,
                        failed_dispatch_id,
                        failure_ref,
                        prerequisite_ref,
                        cur.task_id,
                        cur.run_id,
                        cur.campaign_id,
                        cur.contract_fingerprint,
                        cur.campaign_fingerprint,
                        result_version,
                        self.clock(),
                    ),
                )
                con.execute(
                    "UPDATE intents SET version=version+1,state='PENDING',attempt_id=NULL,dispatch_id=NULL,retry_of_dispatch_id=?,retry_count=?,next_attempt_at=?,outcome='SETTLED_FAILURE_RETRY_AUTHORIZED',intervention=NULL,updated_at=? WHERE intent_id=? AND version=? AND state='FAILED' AND attempt_id=? AND dispatch_id=?",
                    (
                        failed_dispatch_id,
                        next_retry_count,
                        next_attempt_at,
                        self.clock(),
                        intent_id,
                        expected_version,
                        attempt_id,
                        failed_dispatch_id,
                    ),
                )
                self._event_insert(
                    con,
                    intent_id,
                    attempt_id,
                    f"failed-retry:{attempt_id}:{failed_dispatch_id}",
                    "SETTLED_FAILURE_RETRY_AUTHORIZED",
                    {
                        "failed_dispatch_id": failed_dispatch_id,
                        "authenticated_settled_failure_ref": failure_ref,
                        "verified_prerequisite_ref": prerequisite_ref,
                        "task_id": cur.task_id,
                        "run_id": cur.run_id,
                        "campaign_id": cur.campaign_id,
                        "contract_fingerprint": cur.contract_fingerprint,
                        "campaign_fingerprint": cur.campaign_fingerprint,
                        "next_attempt_at": next_attempt_at,
                    },
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict(
                    "failed retry authorization uniqueness collision"
                ) from exc
            return self._intent(
                con.execute(
                    "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
                ).fetchone()
            )

    def mark_unknown(
        self,
        intent_id: str,
        *,
        attempt_id: str,
        reason: str,
        dispatch_id: str | None = None,
    ) -> Intent:
        self._require_writable()
        attempt_id = self._id(attempt_id, "attempt_id")
        if dispatch_id is not None:
            dispatch_id = self._id(dispatch_id, "dispatch_id")
        if len(reason) > 1800:
            reason = reason[:1800]
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            cur = self._intent(
                con.execute(
                    "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
                ).fetchone()
            )
            if (
                cur.attempt_id != attempt_id
                or (dispatch_id is not None and cur.dispatch_id != dispatch_id)
                or cur.state not in ("CLAIMED", "DISPATCHED")
            ):
                raise Conflict("unknown effect does not match current attempt/dispatch")
            intervention = (
                "External effect uncertain; authenticated reconciliation required: "
                + reason
            )
            con.execute(
                "UPDATE intents SET version=version+1,state='UNKNOWN',outcome='UNKNOWN',intervention=?,updated_at=? WHERE intent_id=? AND version=?",
                (intervention, self.clock(), intent_id, cur.version),
            )
            self._event_insert(
                con,
                intent_id,
                attempt_id,
                f"unknown:{dispatch_id}",
                "UNKNOWN_EXTERNAL_EFFECT",
                {"dispatch_id": dispatch_id, "reason": reason},
            )
            return self._intent(
                con.execute(
                    "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
                ).fetchone()
            )

    def reconcile(
        self,
        intent_id: str,
        *,
        expected_version: int,
        proof_ref: str,
        attempt_id: str,
        dispatch_id: str | None,
        attempted_action: str,
        proof_type: str,
        observation: str,
        evidence_ref: str,
    ) -> Intent:
        """Consume one trusted-coordinator proof; proof authenticity is an input boundary.

        ``TASK_ABSENT`` is recorded for audit but intentionally leaves CLAIMED/UNKNOWN
        unchanged. ``ACTIVE`` retains the external attempt as DISPATCHED. ``SUCCEEDED``
        resolves it. ``NO_EFFECT`` authorizes bounded backoff/retry because the caller
        asserts this was a successful authenticated effect check, not task-list absence.
        A positive readback may bind a dispatch ID when the start response was lost.
        """
        self._require_writable()
        proof_ref = self._id(proof_ref, "proof_ref")
        attempt_id = self._id(attempt_id, "attempt_id")
        if dispatch_id is not None:
            dispatch_id = self._id(dispatch_id, "dispatch_id")
        evidence_ref = self._id(evidence_ref, "evidence_ref")
        if attempted_action != "START":
            raise InvalidProof("only exact START action proof is accepted")
        expected_proof_type = _RECONCILIATION.get(observation)
        if expected_proof_type is None:
            raise InvalidProof("unsupported reconciliation observation")
        if proof_type != expected_proof_type:
            raise InvalidProof(
                "proof type does not authorize the requested observation"
            )
        if observation in ("ACTIVE", "SUCCEEDED") and dispatch_id is None:
            raise InvalidProof(
                "positive dispatch readback requires its exact dispatch ID"
            )
        if observation == "NO_EFFECT" and dispatch_id is not None:
            raise InvalidProof("no-effect proof cannot name an accepted dispatch")
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
            ).fetchone()
            cur = self._intent(row)
            if cur.version != expected_version:
                raise Conflict("intent version compare-and-swap failed")
            if (
                observation in ("NO_EFFECT", "UNKNOWN", "TASK_ABSENT")
                and cur.dispatch_id != dispatch_id
            ):
                raise InvalidProof(
                    "proof does not identify the exact currently accepted dispatch"
                )
            prior = con.execute(
                "SELECT * FROM proofs WHERE proof_ref=?", (proof_ref,)
            ).fetchone()
            proof = (
                intent_id,
                attempted_action,
                attempt_id,
                dispatch_id,
                proof_type,
                observation,
                evidence_ref,
            )
            if prior:
                if (
                    tuple(
                        prior[k]
                        for k in (
                            "intent_id",
                            "action",
                            "attempt_id",
                            "dispatch_id",
                            "proof_type",
                            "observation",
                            "evidence_ref",
                        )
                    )
                    != proof
                ):
                    raise Conflict(
                        "proof reference collision with different bound content"
                    )
                if prior["consumed"]:
                    if cur.version == prior["result_version"]:
                        return cur
                    raise Conflict(
                        "proof was already consumed by an earlier state transition"
                    )
            else:
                if (
                    cur.state
                    not in ("CLAIMED", "UNKNOWN", "DISPATCHED", "INTERVENTION")
                    or cur.attempt_id != attempt_id
                    or (cur.dispatch_id is not None and cur.dispatch_id != dispatch_id)
                ):
                    raise InvalidProof(
                        "proof does not bind current intent, active attempt and dispatch"
                    )
                try:
                    con.execute(
                        "INSERT INTO proofs(proof_ref,intent_id,action,attempt_id,dispatch_id,proof_type,observation,evidence_ref,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (proof_ref, *proof[0:1], *proof[1:], self.clock()),
                    )
                except sqlite3.IntegrityError as exc:
                    raise Conflict(
                        "proof reference is already bound in another namespace"
                    ) from exc
            if observation == "TASK_ABSENT":
                state, retry_at, intervention = (
                    "UNKNOWN",
                    None,
                    "Task-list absence is not proof of no external effect; reconcile the exact dispatch.",
                )
            elif observation == "UNKNOWN":
                state, retry_at, intervention = (
                    "UNKNOWN",
                    None,
                    "Coordinator readback remains ambiguous; manual reconciliation required.",
                )
            elif observation == "ACTIVE":
                state, retry_at, intervention = "DISPATCHED", None, None
            elif observation == "SUCCEEDED":
                state, retry_at, intervention = "SUCCEEDED", None, None
            else:
                if cur.dispatch_id is not None:
                    raise InvalidProof(
                        "NO_EFFECT contradicts an already accepted dispatch"
                    )
                if cur.retry_count >= cur.retry_limit:
                    state, retry_at, intervention = (
                        "INTERVENTION",
                        None,
                        "Immutable retry bound reached after proven no-effect.",
                    )
                else:
                    state, retry_at, intervention = (
                        "PENDING",
                        self.clock()
                        + min(MAX_BACKOFF_SECONDS, 2 ** min(cur.retry_count, 16)),
                        None,
                    )
                    con.execute(
                        "UPDATE intents SET retry_count=retry_count+1 WHERE intent_id=?",
                        (intent_id,),
                    )
            if observation in ("ACTIVE", "SUCCEEDED") and cur.dispatch_id is None:
                try:
                    con.execute(
                        "INSERT INTO dispatches(dispatch_id,intent_id,attempt_id,action,authenticated_receipt_ref,created_at) VALUES(?,?,?,'START',?,?)",
                        (dispatch_id, intent_id, attempt_id, proof_ref, self.clock()),
                    )
                except sqlite3.IntegrityError as exc:
                    raise Conflict(
                        "positive readback dispatch identity collision"
                    ) from exc
            con.execute(
                "UPDATE proofs SET consumed=1,consumed_at=?,result_version=?,result_state=? WHERE proof_ref=? AND consumed=0",
                (self.clock(), cur.version + 1, state, proof_ref),
            )
            if con.execute("SELECT changes()").fetchone()[0] != 1:
                raise Conflict("proof was concurrently consumed")
            con.execute(
                "UPDATE intents SET version=version+1,state=?,proof_ref=?,outcome=?,intervention=?,next_attempt_at=?,attempt_id=CASE WHEN ?='PENDING' THEN NULL ELSE attempt_id END,dispatch_id=CASE WHEN ?='PENDING' THEN NULL WHEN ? IN ('ACTIVE','SUCCEEDED') THEN ? ELSE dispatch_id END,updated_at=? WHERE intent_id=? AND version=?",
                (
                    state,
                    proof_ref,
                    observation,
                    intervention,
                    retry_at,
                    state,
                    state,
                    observation,
                    dispatch_id,
                    self.clock(),
                    intent_id,
                    cur.version,
                ),
            )
            self._event_insert(
                con,
                intent_id,
                attempt_id,
                f"reconcile:{proof_ref}",
                "AUTHENTICATED_RECONCILIATION_CONSUMED",
                {
                    "dispatch_id": dispatch_id,
                    "attempted_action": attempted_action,
                    "observation": observation,
                    "evidence_ref": evidence_ref,
                },
            )
            return self._intent(
                con.execute(
                    "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
                ).fetchone()
            )

    def record_proof(
        self,
        intent_id: str,
        *,
        proof_ref: str,
        attempt_id: str,
        dispatch_id: str | None,
        attempted_action: str,
        proof_type: str,
        observation: str,
        evidence_ref: str,
        expected_version: int,
    ) -> Intent:
        """Compatibility name for the atomic proof consume-and-resolve operation."""
        return self.reconcile(
            intent_id,
            expected_version=expected_version,
            proof_ref=proof_ref,
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            attempted_action=attempted_action,
            proof_type=proof_type,
            observation=observation,
            evidence_ref=evidence_ref,
        )

    def authorize_after_proof(self, intent_id: str, *, expected_version: int) -> Intent:
        """No separate authorization toggle: only consumed NO_EFFECT proof creates PENDING."""
        self._require_writable()
        with self._connect() as con:
            row = con.execute(
                "SELECT * FROM intents WHERE intent_id=?", (intent_id,)
            ).fetchone()
            cur = self._intent(row)
            if cur.version != expected_version:
                raise Conflict("intent version compare-and-swap failed")
            if cur.state != "PENDING" or cur.proof_ref is None:
                raise InvalidProof("a consumed proof of exact no effect is required")
            return cur

    def events(
        self, intent_id: str, *, attempt_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._connect() as con:
            rows = con.execute(
                "SELECT * FROM events WHERE intent_id=?"
                + (" AND attempt_id=?" if attempt_id else "")
                + " ORDER BY created_at,event_id",
                (intent_id, attempt_id) if attempt_id else (intent_id,),
            ).fetchall()
            return [
                {
                    "event_id": r["event_id"],
                    "attempt_id": r["attempt_id"],
                    "event_type": r["event_type"],
                    "payload": json.loads(r["payload_json"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
