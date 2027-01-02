"""Review-first mock run requests, durable across lost replies and worker restarts.

This is database admission, not submission authorization for an external ATS.
One explicit caller intent owns one operation and one browser-attempt identity.
The existing audit/outbox schema is sufficient; no reservations are taken over.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit
from sqlalchemy import or_, select
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.orm.exc import NoResultFound

from packages.domain.operation_types import validate_operation_type
from packages.domain.profile import JobPreferences
from packages.persistence import models as m
from packages.persistence.store import identity, lock_profile_advisory, now
from services.answers.legal_question_patterns import LEGAL_QUESTION_CLASSES
from services.applications.automation_mode_gate import automation_mode_blocker
from services.applications.attempt_history import (
    AttemptConflict, attempt_id_for_request, input_snapshot, input_fingerprint,
)

_REQUEST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_ASHBY_NATIVE_PATH = re.compile(r"/ats/native/ashby/(?:A|B)\Z")
_EDITABLE = frozenset({"PREPARED", "DRY_RUN_COMPLETE", "REVIEW_REQUIRED", "AUTH_REQUIRED",
                       "USER_INTERVENTION_REQUIRED"})
_LEGAL_PREFERENCE_FIELDS = tuple(
    path.split(".", 1)[1] for path in sorted(LEGAL_QUESTION_CLASSES)
)
_LEGAL_PREFERENCE_DEFAULTS = JobPreferences().model_dump()


def _identifier(profile_id, application_id, request_id):
    if not isinstance(request_id, str) or not _REQUEST.fullmatch(request_id):
        raise AttemptConflict("APPLICATION_RUN_REQUEST_INVALID")
    return identity("application-run-request-v1", profile_id, application_id, request_id)


def _application(connection, profile_id, application_id, *, lock=False):
    query = select(m.applications).where(
        m.applications.c.id == application_id, m.applications.c.profile_id == profile_id)
    if lock:
        query = query.with_for_update()
    row = connection.execute(query).mappings().one_or_none()
    if row is None:
        raise NoResultFound("APPLICATION_NOT_FOUND")
    if row["target"] != "MOCK":
        raise AttemptConflict("APPLICATION_RUN_TARGET_UNSUPPORTED")
    return dict(row)


def _is_ashby_native_route(route):
    url = route.get("url")
    if (route.get("provider") != "mock-ats"
            or route.get("tenant") != "example"
            or not isinstance(url, str)):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return (parsed.scheme == "http"
            and not parsed.query
            and not parsed.fragment
            and _ASHBY_NATIVE_PATH.fullmatch(parsed.path) is not None
            and route.get("requisition") == parsed.path.rsplit("/", 1)[-1])


def _reject_ashby_submit(route, submit):
    if submit is True and _is_ashby_native_route(route):
        raise AttemptConflict("OWNED_ATS_ASHBY_SUBMISSION_UNSUPPORTED")


def reject_ashby_mock_submit(store, application, *, submit):
    """Refuse Ashby native mock submission before any queue or worker admission."""
    if submit is not True:
        return
    with store.engine.connect() as connection:
        route = connection.execute(select(m.routes).where(
            m.routes.c.id == application["route_id"])).mappings().one()
    _reject_ashby_submit(route, submit)


def current_input_snapshot(connection, application, *, submit):
    """Snapshot metadata in the caller's transaction; no file or network access."""
    from services.applications.supporting_documents import _selection_view, _selection_events, _latest
    route = connection.execute(select(m.routes).where(
        m.routes.c.id == application["route_id"])).mappings().one()
    if route["provider"] != "mock-ats":
        raise AttemptConflict("APPLICATION_RUN_TARGET_UNSUPPORTED")
    _reject_ashby_submit(route, submit)
    documents = list(connection.execute(select(m.documents).where(
        m.documents.c.application_id == application["id"],
        m.documents.c.version == application["document_version"])).mappings())
    selection = _selection_view(connection, application["profile_id"], application["id"])
    if selection["unavailable_revision_ids"]:
        raise AttemptConflict("APPLICATION_RUN_SUPPORTING_UNAVAILABLE")
    event = _latest(_selection_events(connection, application["id"]))
    payload = (event or {}).get("payload") or {}
    items = payload.get("items", [])
    if items and any(payload.get(key) != value for key, value in {
        "application_id": application["id"], "profile_id": application["profile_id"],
        "job_id": application["job_id"],
    }.items()):
        raise AttemptConflict("APPLICATION_RUN_SUPPORTING_SCOPE_MISMATCH")
    supporting = [{"revision_id": item["revision_id"], "sha256": item["sha256"],
                   "job_id": application["job_id"]} for item in items]
    return input_snapshot(application, route, documents, submit=submit, supporting_documents=supporting)


def current_supporting_eligibility(connection, application):
    """Check only current supporting-selection eligibility for legacy runs."""
    from services.applications.supporting_documents import (
        SupportingDocumentError, selection_snapshot,
    )
    try:
        selection, _items = selection_snapshot(
            connection, application["profile_id"], application["id"],
        )
    except SupportingDocumentError as error:
        if error.code == "SUPPORTING_DOCUMENT_SCOPE_MISMATCH":
            raise AttemptConflict("APPLICATION_RUN_SUPPORTING_SCOPE_MISMATCH") from None
        if error.code == "SUPPORTING_DOCUMENT_UNAVAILABLE":
            raise AttemptConflict("APPLICATION_RUN_SUPPORTING_UNAVAILABLE") from None
        raise AttemptConflict("APPLICATION_RUN_INPUT_CHANGED") from None
    if selection["unavailable_revision_ids"]:
        raise AttemptConflict("APPLICATION_RUN_SUPPORTING_UNAVAILABLE")


def intervention_run_blocker(application, params):
    """Keep challenge-state run intents fresh, dry-run-only, and non-legacy."""
    if application.get("state") != "USER_INTERVENTION_REQUIRED":
        return None
    if not isinstance(params, dict):
        return "APPLICATION_RUN_INPUT_CHANGED"
    if params.get("submit", False) is not False:
        return "APPLICATION_INTERVENTION_REQUIRES_DRY_RUN"
    version = params.get("run_contract_version")
    if type(version) is not int or version != 1:
        return "APPLICATION_INTERVENTION_FRESH_REQUEST_REQUIRED"
    return None


def _view(operation, *, replayed):
    return {"operation_id": operation["id"], "state": operation["state"],
            "error_code": operation.get("error"), "replayed": replayed,
            "input_fingerprint": operation["params"].get("input_fingerprint"),
            "external_submission_enabled": False}


def queue_mock_run(store, profile_id, application_id, *, submit=False, request_id,
                   resume_binding=None):
    """Admit a new reviewed intent, or return the same immutable durable request."""
    validate_operation_type("APPLY_MOCK")
    operation_id = _identifier(profile_id, application_id, request_id)
    if type(submit) is not bool:
        raise AttemptConflict("APPLICATION_RUN_MODE_INVALID")
    store.assert_workspace_mode("FIXTURE")
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        # Fence profile mutations first without taking a profile row lock.
        lock_profile_advisory(connection, profile_id)
        application = _application(connection, profile_id, application_id, lock=True)
        blocker = intervention_run_blocker(application, {
            "submit": submit, "run_contract_version": 1,
        })
        if blocker:
            raise AttemptConflict(blocker)
        snapshot = current_input_snapshot(connection, application, submit=submit)
        fingerprint = input_fingerprint(snapshot)
        previous = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one_or_none()
        if previous is not None:
            if (previous["kind"] != "APPLY_MOCK" or previous["entity_id"] != application_id
                    or previous["params"].get("input_fingerprint") != fingerprint
                    or previous["params"].get("input_snapshot") != snapshot
                    or previous["params"].get("resume_binding") != resume_binding):
                raise AttemptConflict("APPLICATION_RUN_REQUEST_REUSED")
            return _view(previous, replayed=True)
        # Fence the pause state in the same application-locked transaction as
        # the durable queue insert. The API admission check is intentionally
        # only an early refusal; this is the authoritative race barrier.
        from services.applications.rehearsal_store import require_application_unpaused
        require_application_unpaused(
            connection, profile_id, application_id, lock=True,
        )
        blocker = automation_mode_blocker(connection, application_id, submit=submit)
        if blocker:
            raise AttemptConflict(blocker)
        if application["state"] in {"SUBMITTING", "SUBMISSION_UNCONFIRMED"}:
            raise AttemptConflict("RECONCILIATION_REQUIRED")
        if application["state"] == "CONFIRMED":
            raise AttemptConflict("APPLICATION_ALREADY_CONFIRMED")
        active_attempt = connection.execute(select(m.attempts.c.id).where(
            m.attempts.c.application_id == application_id, m.attempts.c.state == "RUNNING").limit(1)).first()
        if active_attempt is not None:
            raise AttemptConflict("APPLICATION_ATTEMPT_IN_PROGRESS")
        if application["state"] not in _EDITABLE:
            raise AttemptConflict("APPLICATION_REVIEW_REQUIRED")
        active_operation = connection.execute(select(m.operations.c.id).where(
            m.operations.c.entity_id == application_id, m.operations.c.kind == "APPLY_MOCK",
            m.operations.c.state.in_(("QUEUED", "RUNNING"))).limit(1)).first()
        if active_operation is not None:
            raise AttemptConflict("APPLICATION_RUN_IN_PROGRESS")
        timestamp = now()
        row = {"id": operation_id, "kind": "APPLY_MOCK", "entity_id": application_id,
               "params": {"submit": submit, "run_contract_version": 1,
                          "input_fingerprint": fingerprint, "input_snapshot": snapshot,
                          **({"resume_binding": resume_binding, "request_id": request_id}
                             if resume_binding is not None else {})},
               "state": "QUEUED", "error": None, "updated_at": timestamp}
        connection.execute(m.operations.insert().values(**row))
        store._audit(connection, application_id, "APPLICATION_RUN_REQUESTED_V1", {
            "operation_id": operation_id, "input_fingerprint": fingerprint,
            "mode": snapshot["mode"],
        })
        return _view(row, replayed=False)


def read_mock_run(store, profile_id, application_id, request_id):
    """Recover a lost acknowledgement by scoped request ID, without queueing."""
    operation_id = _identifier(profile_id, application_id, request_id)
    store.assert_workspace_mode("FIXTURE")
    with store.engine.connect() as connection:
        _application(connection, profile_id, application_id)
        row = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id, m.operations.c.entity_id == application_id,
            m.operations.c.kind == "APPLY_MOCK")).mappings().one_or_none()
        if row is None:
            raise NoResultFound("APPLICATION_RUN_NOT_FOUND")
        return _view(row, replayed=True)


_UNSET = object()
_PROFILE_READ_ATTEMPTS = 4


def _current_profile_version(connection, profile_id):
    return connection.execute(select(m.profiles.c.version).where(
        m.profiles.c.id == profile_id,
    )).scalar_one_or_none()


def _profile_version_row(connection, profile_id, version):
    if not isinstance(version, str) or not version:
        return None, "invalid"
    canonical_id = identity(profile_id, version)
    try:
        row = connection.execute(select(
            m.profile_versions.c.id, m.profile_versions.c.contact,
            m.profile_versions.c.profile_id, m.profile_versions.c.version,
        ).where(or_(
            m.profile_versions.c.id == canonical_id,
            (m.profile_versions.c.profile_id == profile_id)
            & (m.profile_versions.c.version == version),
        ))).mappings().one_or_none()
        if row is None:
            return None, "ok"
        if (row["id"] != canonical_id or row["profile_id"] != profile_id
                or row["version"] != version or row["contact"] is None):
            return None, "invalid"
        return row["contact"], "ok"
    except MultipleResultsFound:
        return None, "ambiguous"


def _legal_profile_changed(connection, application, *, allow_missing_pinned=False,
                           current_version=_UNSET):
    """Fail closed when a queued operation pins withdrawn legal input."""
    profile_id = application["profile_id"]
    pinned_version = application["profile_version"]
    if current_version is _UNSET:
        current_version = _current_profile_version(connection, profile_id)
    def version_row(version):
        # Ambiguous or noncanonical snapshots block, even when values agree.
        return _profile_version_row(connection, profile_id, version)

    pinned, pinned_state = version_row(pinned_version)
    if pinned_state in {"ambiguous", "invalid"}:
        return True
    if pinned is None:
        # Legacy outbox requests may predate stored profile-version snapshots.
        return not allow_missing_pinned
    def legal_preferences(contact):
        if not isinstance(contact, dict):
            return None
        preferences = contact.get("preferences", _LEGAL_PREFERENCE_DEFAULTS)
        if not isinstance(preferences, dict):
            return None
        values = tuple(
            preferences.get(field, _LEGAL_PREFERENCE_DEFAULTS[field])
            for field in _LEGAL_PREFERENCE_FIELDS
        )
        if any(not isinstance(value, str) for value in values):
            return None
        sponsorship = preferences.get("sponsorship_needs", _LEGAL_PREFERENCE_DEFAULTS["sponsorship_needs"])
        if sponsorship not in {"NOT_SPECIFIED", "REQUIRED", "NOT_REQUIRED"}:
            return None
        return values

    pinned_legal = legal_preferences(pinned)
    if pinned_legal is None:
        return True
    if current_version == pinned_version:
        return False
    current, _ = version_row(current_version)
    if current is None:
        return True
    current_legal = legal_preferences(current)
    return current_legal is None or pinned_legal != current_legal


def _profile_fact_rows(connection, profile_id, version):
    if not isinstance(version, str) or not version:
        return None
    if not connection.dialect.has_table(connection, m.facts.name):
        return []
    return list(connection.execute(select(
        m.facts.c.id, m.facts.c.fact_id, m.facts.c.version, m.facts.c.kind,
        m.facts.c.text, m.facts.c.source, m.facts.c.verified,
        m.facts.c.user_approved, m.facts.c.confidence,
    ).where(
        m.facts.c.profile_id == profile_id,
        m.facts.c.version == version,
    )).mappings())


def _profile_fact_identity_rows(connection, profile_id):
    if not connection.dialect.has_table(connection, m.facts.name):
        return []
    return list(connection.execute(select(
        m.facts.c.id, m.facts.c.fact_id, m.facts.c.version, m.facts.c.kind,
        m.facts.c.text, m.facts.c.source, m.facts.c.verified,
        m.facts.c.user_approved, m.facts.c.confidence,
    ).where(
        m.facts.c.profile_id == profile_id,
    )).mappings())


def _linked_fact_rows(rows, pinned_row):
    """Resolve pinned fact identity through legacy restore and reidentification."""
    by_row_id = {row["id"]: row for row in rows}
    by_row_id.setdefault(pinned_row["id"], {
        "id": pinned_row["id"],
        "fact_id": pinned_row["fact_id"],
        "version": pinned_row.get("version"),
    })
    by_fact_id = {}
    for row in by_row_id.values():
        by_fact_id.setdefault(row["fact_id"], []).append(row)
    visited = {pinned_row["id"]}
    pending = [pinned_row["id"]]
    while pending:
        row = by_row_id.get(pending.pop())
        if row is None:
            continue
        linked = [
            *by_fact_id.get(row["fact_id"], ()),
            *by_fact_id.get(row["id"], ()),
        ]
        prior = by_row_id.get(row["fact_id"])
        if prior is not None:
            linked.append(prior)
        for other in linked:
            if other["id"] not in visited:
                visited.add(other["id"])
                pending.append(other["id"])
    return [row for row_id, row in by_row_id.items() if row_id in visited]


def _fact_ancestry(rows, pinned_row):
    """Resolve the original logical fact_id and its legacy row-id ancestry."""
    by_row_id = {row["id"]: row for row in rows}
    row = by_row_id.get(pinned_row["id"], pinned_row)
    visited = {row["id"]}
    while True:
        parent = by_row_id.get(row["fact_id"])
        if parent is None or parent["id"] in visited:
            return row["fact_id"], visited
        visited.add(parent["id"])
        row = parent


def _superseded_profile_versions(connection, profile_id, pinned_version):
    """Find versions whose durable save receipts precede the first pinned save."""
    saved = {}
    unreadable = set()
    positions = set()
    for payload, in connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == profile_id, m.audit.c.action == "PROFILE_SAVED",
    )):
        if not isinstance(payload, dict):
            return set()
        version = payload.get("version")
        if not isinstance(version, str) or not version:
            return set()
        sequence = payload.get("save_sequence")
        if type(sequence) is not int or sequence < 1:
            unreadable.add(version)
            continue
        if sequence in positions:
            return set()
        positions.add(sequence)
        saved.setdefault(version, []).append(sequence)
    if pinned_version in unreadable or pinned_version not in saved:
        return set()
    pinned_at = min(saved[pinned_version])
    return {version for version, sequences in saved.items()
            if version not in unreadable and max(sequences) < pinned_at}


def _approved_facts_revoked(connection, application, *, current_version=_UNSET):
    fact_ids = application.get("fact_ids")
    if not isinstance(fact_ids, list):
        return False
    wanted = sorted({
        fact_id for fact_id in fact_ids
        if isinstance(fact_id, str) and fact_id
    })
    if not wanted:
        return False
    profile_id = application["profile_id"]
    pinned_version = application["profile_version"]
    if current_version is _UNSET:
        current_version = _current_profile_version(connection, profile_id)
    pinned = _profile_fact_rows(connection, profile_id, pinned_version)
    if pinned is None:
        return False
    current = _profile_fact_rows(connection, profile_id, current_version)
    if current is None:
        return True

    def approved(row):
        from services.documents.fact_eligibility import approved_fact_row
        if approved_fact_row(row) is None:
            return None
        # Approval receipt metadata (source, confidence, verification flags)
        # may change while the explicit value remains approved. Only the
        # approved value itself must still be present.
        return row["kind"], row["text"]

    pinned_matches = [
        row for row in pinned
        if (row["fact_id"] in wanted or row["id"] in wanted)
    ]
    resolved = {
        requested
        for row in pinned_matches
        for requested in (row["fact_id"], row["id"])
        if requested in wanted
    }
    if resolved != set(wanted):
        return True
    if not pinned_matches:
        return False
    if any(approved(row) is None for row in pinned_matches):
        return True
    identity_rows = _profile_fact_identity_rows(connection, profile_id)
    superseded = None
    for pinned_row in pinned_matches:
        pinned_value = pinned_row["kind"], pinned_row["text"]
        linked = _linked_fact_rows(identity_rows, pinned_row)
        if any(row["version"] == pinned_version and approved(row) != pinned_value
               for row in linked):
            return True
        linked_ids = {row["id"] for row in linked}
        candidates = [
            row for row in current if row["id"] in linked_ids
        ]
        if not candidates:
            return True
        authoritative_fact_id, ancestors = _fact_ancestry(
            identity_rows, pinned_row,
        )
        direct = [
            row for row in candidates
            if row["fact_id"] == authoritative_fact_id
        ]
        if direct:
            if len(direct) != 1:
                return True
            if approved(direct[0]) != pinned_value:
                return True
            candidate_fact_ids = [row["fact_id"] for row in candidates]
            if len(set(candidate_fact_ids)) != len(candidate_fact_ids):
                return True
            if any(
                row["id"] != direct[0]["id"]
                and approved(row) is not None
                and approved(row) != pinned_value
                for row in candidates
            ):
                return True
            # Explicit current logical approval remains authoritative over
            # withdrawn or retired aliases while rejecting conflicting
            # approved forks and duplicate identifiers.
            continue
        if len(candidates) != 1:
            return True
        if approved(candidates[0]) != pinned_value:
            return True
        for row in linked:
            value = approved(row)
            if (row["id"] in ancestors or value == pinned_value
                    or (value is None and row["fact_id"] != authoritative_fact_id)):
                continue
            # An older branch can be superseded by the pinned approval even
            # when no alias directly references its physical row ID.
            if superseded is None:
                superseded = _superseded_profile_versions(connection, profile_id, pinned_version)
            if row["version"] not in superseded:
                return True
    return False


def _profile_inputs_changed(connection, application, *, allow_missing_pinned=False):
    """Re-evaluate until one stable profile version, then fail closed."""
    profile_id = application["profile_id"]
    pinned_version = application["profile_version"]

    def legacy_unbound():
        if not allow_missing_pinned or not isinstance(pinned_version, str) or not pinned_version:
            return False
        snapshot, state = _profile_version_row(connection, profile_id, pinned_version)
        return snapshot is None and state == "ok"

    for _ in range(_PROFILE_READ_ATTEMPTS):
        version = _current_profile_version(connection, profile_id)
        if legacy_unbound():
            return False
        changed = (
            _legal_profile_changed(
                connection, application,
                allow_missing_pinned=allow_missing_pinned,
                current_version=version,
            )
            or _approved_facts_revoked(
                connection, application, current_version=version,
            )
        )
        if _current_profile_version(connection, profile_id) == version:
            return changed
    return True


def _validate_inputs(connection, operation, application):
    params = operation["params"]
    blocker = intervention_run_blocker(application, params) or automation_mode_blocker(
        connection, application["id"], submit=params.get("submit", False))
    if blocker:
        raise AttemptConflict(blocker)
    if _profile_inputs_changed(
            connection, application,
            allow_missing_pinned="run_contract_version" not in params):
        raise AttemptConflict("APPLICATION_RUN_INPUT_CHANGED")
    route = connection.execute(select(m.routes).where(
        m.routes.c.id == application["route_id"])).mappings().one()
    _reject_ashby_submit(route, params.get("submit", False))
    if "run_contract_version" not in params:
        # A legacy operation in an ambiguous submission state can only use the
        # adapter's receipt lookup path; it cannot start a new upload. Keep the
        # current-selection gate for every other legacy execution.
        if application["state"] in {"CONFIRMED", "SUBMITTING", "SUBMISSION_UNCONFIRMED"}:
            return
        current_supporting_eligibility(connection, application)
        return
    if type(params["run_contract_version"]) is not int or params["run_contract_version"] != 1:
        raise AttemptConflict("APPLICATION_RUN_CONTRACT_UNSUPPORTED")
    if (type(params.get("submit")) is not bool
            or not isinstance(params.get("input_snapshot"), dict)
            or input_fingerprint(params["input_snapshot"]) != params.get("input_fingerprint")):
        raise AttemptConflict("APPLICATION_RUN_INPUT_CHANGED")
    if current_input_snapshot(connection, application, submit=params["submit"]) != params["input_snapshot"]:
        raise AttemptConflict("APPLICATION_RUN_INPUT_CHANGED")


def validate_run_operation(store, operation):
    """Fail before provider access if the queued reviewed inputs changed."""
    with store.engine.connect() as connection:
        application = connection.execute(select(m.applications).where(
            m.applications.c.id == operation["entity_id"])).mappings().one()
        _validate_inputs(connection, operation, application)


def _authoritative_operation(connection, operation):
    """Read persisted params when a caller passes a safe public projection."""
    try:
        operation_id = operation["id"]
    except (KeyError, TypeError):
        operation_id = None
    if isinstance(operation_id, str) and operation_id:
        row = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id,
        )).mappings().one_or_none()
        if row is not None:
            return dict(row)
    return operation


def application_retry_blocker(connection, operation, *, lock=True):
    """Shared manual-retry/recovery/read-model policy; never close a live attempt."""
    operation = _authoritative_operation(connection, operation)
    query = select(m.applications).where(m.applications.c.id == operation["entity_id"])
    application = connection.execute(query.with_for_update() if lock else query).mappings().one_or_none()
    if application is None:
        return "APPLICATION_NOT_FOUND"
    if application["state"] in {"SUBMITTING", "SUBMISSION_UNCONFIRMED"}:
        return "RECONCILIATION_REQUIRED"
    if application["state"] == "CONFIRMED":
        return "APPLICATION_ALREADY_CONFIRMED"
    if connection.execute(select(m.attempts.c.id).where(
            m.attempts.c.application_id == application["id"],
            m.attempts.c.state == "RUNNING").limit(1)).first() is not None:
        return "APPLICATION_ATTEMPT_IN_PROGRESS"
    if application["state"] not in {"PREPARED", "DRY_RUN_COMPLETE",
                                    "USER_INTERVENTION_REQUIRED"}:
        return "APPLICATION_REVIEW_REQUIRED"
    if connection.execute(select(m.operations.c.id).where(
            m.operations.c.entity_id == application["id"],
            m.operations.c.kind == "APPLY_MOCK", m.operations.c.id != operation["id"],
            m.operations.c.state.in_(("QUEUED", "RUNNING"))).limit(1)).first() is not None:
        return "APPLICATION_RUN_IN_PROGRESS"
    previous = connection.execute(select(m.attempts.c.state).where(
        m.attempts.c.id == attempt_id_for_request(application["id"], operation["id"]))).scalar_one_or_none()
    if previous is not None and previous not in {"DRY_RUN_COMPLETE", "CONFIRMED"}:
        return "APPLICATION_ATTEMPT_REVIEW_REQUIRED"
    try:
        _validate_inputs(connection, operation, application)
    except AttemptConflict as error:
        return error.code
    return None
