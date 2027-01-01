"""Preview, generate and persist review-only Application Kits."""
from __future__ import annotations

import hashlib
import json
import re

from sqlalchemy import select

from apps.api.application_kit_manifest import build_application_kit_manifest
from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.company_discovery.company_context import approved_company_context_for_job
from services.documents.cover_letter_preview import cover_letter_preview_fingerprint
from services.tracking.follow_up_drafts import application_follow_up_draft

# documents.kind -> manifest artifact name
_DOCUMENT_KINDS = {"resume": "tailored_resume", "cover-letter": "cover_letter"}
_ANSWER_EXPORT_KIND = "application-answer-export"


class ApplicationKitNotFound(LookupError):
    pass


class ApplicationKitManifestNotFound(LookupError):
    pass


class ApplicationKitManifestMismatch(LookupError):
    pass


_IDENTITY_FIELDS = ("schema", "profile", "job", "artifacts", "context_states", "mode")
_DOCUMENT_SHA_FORMATS = frozenset(("docx", "pdf", "txt"))
_ANSWER_SHA_FORMATS = frozenset(("txt",))
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_DOCUMENT_ARCHIVE_ACTIONS = ("DOCUMENT_ARCHIVED", "DOCUMENT_ARCHIVE_RESTORED")
_DOCUMENT_ARCHIVED_ERROR = "DOCUMENT_ARCHIVED"


def _digest_map(value, allowed_formats):
    """Validate a raw digest map without dropping malformed or unsupported entries."""
    if not isinstance(value, dict):
        return None
    for fmt, digest in value.items():
        if (not isinstance(fmt, str) or fmt not in allowed_formats
                or not isinstance(digest, str)
                or not _SHA256_HEX.fullmatch(digest)):
            return None
    return dict(value)


def _failed_artifact_marker(artifact: dict) -> bool:
    """A failed artifact must stay unbound instead of exposing a prior export."""
    states = artifact.get("states")
    return ("generation_error" in artifact
            or (isinstance(states, list) and "generation_failed" in states))


_PERSISTED_DOCUMENT_ARTIFACTS = (
    ("tailored_resume", "resume", _DOCUMENT_SHA_FORMATS),
    ("cover_letter", "cover-letter", _DOCUMENT_SHA_FORMATS),
    ("draft_answers", _ANSWER_EXPORT_KIND, _ANSWER_SHA_FORMATS),
)


def _archived_document_ids(connection, profile_id: str, application_id: str,
                           document_ids) -> set[str]:
    wanted = {document_id for document_id in document_ids
              if isinstance(document_id, str) and document_id}
    if not wanted:
        return set()
    rows = connection.execute(select(
        m.audit.c.action, m.audit.c.payload, m.audit.c.timestamp, m.audit.c.id,
    ).where(
        m.audit.c.entity_id == application_id,
        m.audit.c.action.in_(_DOCUMENT_ARCHIVE_ACTIONS),
    ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings()
    state = {}
    for row in rows:
        payload = row["payload"]
        if not isinstance(payload, dict):
            continue
        document_id = payload.get("document_id")
        if (document_id not in wanted
                or payload.get("profile_id") != profile_id
                or payload.get("application_id") != application_id):
            continue
        state[document_id] = row["action"] == "DOCUMENT_ARCHIVED"
    return {document_id for document_id, archived in state.items() if archived}


def _validate_persisted_manifest_identity(connection, row) -> dict:
    """Verify the persisted version lineage independently of one bad artifact."""
    manifest = row["manifest"]
    if not isinstance(manifest, dict):
        raise ApplicationKitManifestMismatch(row["application_id"])
    try:
        canonical = json.dumps(
            {key: manifest.get(key) for key in _IDENTITY_FIELDS},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        raise ApplicationKitManifestMismatch(row["application_id"]) from None
    digest = hashlib.sha256(canonical).hexdigest()
    profile = manifest.get("profile") if isinstance(manifest.get("profile"), dict) else {}
    job = manifest.get("job") if isinstance(manifest.get("job"), dict) else {}
    artifacts = manifest.get("artifacts")
    if (manifest.get("manifest_id") != digest
            or manifest.get("identity_sha256") != digest
            or row["manifest_id"] != digest
            or manifest.get("mode") != "PREPARATION_ONLY"
            or manifest.get("submission_authorized") is not False
            or manifest.get("send_authorized") is not False
            or profile.get("id") != row["profile_id"]
            or profile.get("version") != row["profile_version"]
            or job.get("id") != row["job_id"]
            or job.get("fingerprint") != row["job_fingerprint"]
            or not isinstance(artifacts, dict)
            or any(name not in artifacts for name in (
                "tailored_resume", "cover_letter", "draft_answers", "follow_up"))):
        raise ApplicationKitManifestMismatch(row["application_id"])
    return manifest


def _persisted_document_artifact_invalid(connection, row, artifacts, name: str,
                                         kind: str, allowed_formats, *,
                                         archived_ids=frozenset()) -> bool:
    artifact = artifacts.get(name)
    if not isinstance(artifact, dict):
        return True
    artifact_id = artifact.get("artifact_id")
    if artifact.get("state") == "missing":
        return any(key in artifact for key in ("artifact_id", "version", "sha256"))
    if _failed_artifact_marker(artifact):
        return True
    if not isinstance(artifact_id, str) or not artifact_id:
        return True
    document = connection.execute(select(m.documents).where(
        m.documents.c.id == artifact_id)).mappings().one_or_none()
    if (document is None
            or document["application_id"] != row["application_id"]
            or document["kind"] != kind):
        return True
    if document["id"] in archived_ids:
        return True
    context = document["generation_context"]
    recorded = context.get("job_fingerprint") if isinstance(context, dict) else None
    document_sha = _digest_map(document["sha256"], allowed_formats)
    if document_sha is None:
        return True
    if kind == _ANSWER_EXPORT_KIND and set(document_sha) != {"txt"}:
        return True
    artifact_has_sha = "sha256" in artifact
    artifact_sha = _digest_map(artifact.get("sha256"), allowed_formats)
    if artifact_has_sha:
        if artifact_sha is None or artifact_sha != document_sha or not document_sha:
            return True
    elif document_sha != {}:
        return True
    recorded_fingerprint = recorded if isinstance(recorded, str) else ""
    artifact_fingerprint = artifact.get("job_fingerprint")
    fingerprint_matches = (
        artifact_fingerprint == recorded_fingerprint
        or (artifact_fingerprint is None and recorded_fingerprint == "")
    )
    return bool(
        document["version"] != artifact.get("version")
        or document["profile_version"] != artifact.get("profile_version")
        or artifact.get("profile_id") != row["profile_id"]
        or artifact.get("job_id") != row["job_id"]
        or not fingerprint_matches)


def _persisted_follow_up_invalid(row, follow_up) -> bool:
    if not isinstance(follow_up, dict):
        return True
    if follow_up.get("state") == "missing":
        if any(key in follow_up for key in ("artifact_id", "version", "sha256")):
            return True
    else:
        if _failed_artifact_marker(follow_up):
            return True
        follow_sha = _digest_map(follow_up.get("sha256"), _ANSWER_SHA_FORMATS)
        if (isinstance(follow_up.get("version"), bool)
                or not isinstance(follow_up.get("version"), int)
                or follow_up["version"] < 1
                or follow_up.get("profile_id") != row["profile_id"]
                or follow_up.get("profile_version") != row["profile_version"]
                or follow_up.get("job_id") != row["job_id"]
                or follow_up.get("job_fingerprint") != row["job_fingerprint"]
                or follow_sha is None or set(follow_sha) != {"txt"}):
            return True
    return False


def _persisted_manifest_state(connection, row):
    """Keep valid lineage and report only artifact names that fail verification."""
    manifest = _validate_persisted_manifest_identity(connection, row)
    artifacts = manifest["artifacts"]
    archived_ids = _archived_document_ids(
        connection, row["profile_id"], row["application_id"],
        [artifacts.get(name, {}).get("artifact_id")
         for name, _kind, _formats in _PERSISTED_DOCUMENT_ARTIFACTS
         if isinstance(artifacts.get(name), dict)],
    )
    invalid = []
    for name, kind, allowed_formats in _PERSISTED_DOCUMENT_ARTIFACTS:
        if _persisted_document_artifact_invalid(
                connection, row, artifacts, name, kind, allowed_formats,
                archived_ids=archived_ids):
            invalid.append(name)
    if _persisted_follow_up_invalid(row, artifacts.get("follow_up")):
        invalid.append("follow_up")
    return manifest, invalid


def _validate_persisted_manifest(connection, row) -> dict:
    """Verify the persisted identity and every artifact for strict write paths."""
    manifest, invalid = _persisted_manifest_state(connection, row)
    if invalid:
        raise ApplicationKitManifestMismatch(row["application_id"])
    return manifest


def _validate_regenerated_manifest(connection, row, latest_invalid) -> dict:
    """Allow a repaired version when strict-valid and at least one invalid artifact resolves.

    Reopened kits may have several artifacts that were formerly selected and
    later failed verification. A reviewed-answer or generation repair may
    resolve only some of them. Regeneration may append a repaired immutable
    version only when the candidate manifest is itself strict-valid and binds
    at least one formerly invalid artifact as a real non-missing artifact; any
    other formerly invalid artifacts remain explicit missing entries in the
    new version for review instead of retaining stale invalid bindings.
    Historical invalid versions stay immutable.
    """
    manifest, candidate_invalid = _persisted_manifest_state(connection, row)
    if candidate_invalid:
        raise ApplicationKitManifestMismatch(row["application_id"])
    resolved = []
    withdrawn = []
    for name in latest_invalid:
        artifact = manifest["artifacts"].get(name)
        if not isinstance(artifact, dict):
            continue
        if artifact.get("state") != "missing":
            resolved.append(name)
        elif artifact.get("generation_error") == _DOCUMENT_ARCHIVED_ERROR:
            withdrawn.append(name)
    if latest_invalid and not resolved and len(withdrawn) != len(latest_invalid):
        raise ApplicationKitManifestMismatch(row["application_id"])
    return manifest


def _latest_manifest_row(connection, profile_id: str, application_id: str):
    return connection.execute(select(m.application_kit_manifests).where(
        m.application_kit_manifests.c.application_id == application_id,
        m.application_kit_manifests.c.profile_id == profile_id,
    ).order_by(
        m.application_kit_manifests.c.manifest_version.desc(),
    ).limit(1)).mappings().one_or_none()


def _answer_field(item, name):
    if isinstance(item, dict):
        return item.get(name)
    return getattr(item, name, None)


def _idempotent_answers_bound(connection, store, profile_id: str,
                              application_id: str, answers, latest_manifest: dict,
                              *, profile_version: str) -> bool:
    """A stale reviewed-answer retry is idempotent only if it reproduces the winner.

    The latest manifest may already carry stale job/profile artifact states from
    a later unrelated valid preparation; the retry only needs to reproduce the
    bound answer export content/provenance so the immutable latest version can
    be presented for review without creating a new export or manifest.
    """
    items = list(answers or [])
    if not items:
        return True
    artifact = latest_manifest["artifacts"].get("draft_answers")
    if not isinstance(artifact, dict) or artifact.get("state") == "missing":
        return False
    if (artifact.get("profile_id") != profile_id
            or artifact.get("profile_version") != profile_version):
        return False
    document = connection.execute(select(m.documents).where(
        m.documents.c.id == artifact.get("artifact_id"),
    )).mappings().one_or_none()
    if (document is None
            or document["application_id"] != application_id
            or document["kind"] != _ANSWER_EXPORT_KIND
            or document["profile_version"] != profile_version
            or document["version"] != artifact.get("version")):
        return False
    document_sha = _digest_map(document["sha256"], _ANSWER_SHA_FORMATS)
    artifact_sha = _digest_map(artifact.get("sha256"), _ANSWER_SHA_FORMATS)
    if (document_sha is None or artifact_sha is None
            or set(document_sha) != {"txt"}
            or document_sha != artifact_sha):
        return False
    context = document["generation_context"]
    if not isinstance(context, dict):
        return False
    context_items = context.get("items")
    if (not isinstance(context_items, list)
            or len(context_items) != len(items)):
        return False
    from services.documents.answers import get_answer_confidence_policy
    policy = get_answer_confidence_policy(
        store, profile_id, connection=connection)
    exported = []
    for item, recorded in zip(items, context_items):
        question = _answer_field(item, "question")
        text = _answer_field(item, "text")
        answer_id = _answer_field(item, "answer_id")
        if (not isinstance(question, str) or not isinstance(text, str)
                or not isinstance(recorded, dict) or answer_id):
            return False
        question = question.strip()
        text = text.strip()
        expected_recorded = {
            "question": question,
            "answer_id": None,
            "source": "Entered and reviewed for this application",
            "confidence": None,
            "minimum_saved_answer_confidence": policy[
                "minimum_saved_answer_confidence"],
            "minimum_question_match_confidence": policy[
                "minimum_question_match_confidence"],
            "answer_mode": "USER_ENTERED",
            "saved_question": None,
            "match_method": None,
            "match_score": None,
        }
        if recorded != expected_recorded:
            return False
        exported.extend((f"Question: {question}", f"Answer: {text}", ""))
    content = ("\n".join(exported).rstrip() + "\n").encode("utf-8")
    return hashlib.sha256(content).hexdigest() == document_sha["txt"]


def _fact_fingerprint(row: dict) -> str:
    payload = json.dumps(
        [row.get("kind"), row.get("text"), row.get("source"),
         bool(row.get("verified")), bool(row.get("user_approved"))],
        ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _source_catalog(profile: dict) -> dict:
    catalog = {}
    for row in profile.get("facts") or []:
        if not isinstance(row, dict):
            continue
        fact_id = row.get("fact_id") or row.get("id")
        if not isinstance(fact_id, str) or not fact_id:
            continue
        approved = row.get("verified") is True and row.get("user_approved") is True
        catalog[fact_id] = {
            "profile_id": profile["id"],
            "fingerprint": _fact_fingerprint(row),
            "status": "VERIFIED" if approved else "PENDING",
        }
    return catalog


def _load_application(connection, profile_id: str, application_id: str, *, lock: bool = False):
    query = select(m.applications).where(
        m.applications.c.id == application_id,
        m.applications.c.profile_id == profile_id,
    )
    if lock and connection.dialect.name == "postgresql":
        query = query.with_for_update()
    application = connection.execute(query).mappings().one_or_none()
    if application is None:
        raise ApplicationKitNotFound(application_id)
    return application


def _load_job(connection, application_id: str, job_id: str):
    job = connection.execute(
        select(m.jobs, m.companies.c.name.label("company")).select_from(
            m.jobs.join(m.companies, m.jobs.c.company_id == m.companies.c.id)
        ).where(m.jobs.c.id == job_id),
    ).mappings().one_or_none()
    if job is None:
        raise ApplicationKitNotFound(application_id)
    return job


def _job_fingerprint(store, connection, job: dict, profile_id: str) -> str:
    # Resolve reviewed company context through the same transaction and store so
    # the persisted job fingerprint matches the existing preview authority.
    context = approved_company_context_for_job(
        connection, job.get("id"), job.get("company_id"), profile_id, store=store,
    )
    return cover_letter_preview_fingerprint(
        dict(job), approved_company_context=context,
    )


def _build_manifest_on_connection(store, connection, profile_id: str,
                                  application_id: str, application=None,
                                  generation_failures=None) -> dict:
    if application is None:
        application = _load_application(connection, profile_id, application_id)
    job = _load_job(connection, application_id, application["job_id"])
    documents = list(connection.execute(select(m.documents).where(
        m.documents.c.application_id == application_id,
        m.documents.c.version == application["document_version"],
        m.documents.c.kind.in_(tuple(_DOCUMENT_KINDS)),
    ).order_by(m.documents.c.id)).mappings())
    answer_exports = list(connection.execute(select(m.documents).where(
        m.documents.c.application_id == application_id,
        m.documents.c.kind == _ANSWER_EXPORT_KIND,
    ).order_by(
        m.documents.c.version.desc(),
        m.documents.c.id.desc(),
    )).mappings())
    archived_ids = _archived_document_ids(
        connection, profile_id, application_id,
        [document["id"] for document in documents]
        + [document["id"] for document in answer_exports],
    )
    active_documents = [
        document for document in documents if document["id"] not in archived_ids
    ]
    archived_document_names = {
        _DOCUMENT_KINDS[document["kind"]]
        for document in documents if document["id"] in archived_ids
    }
    answer_export = next(
        (document for document in answer_exports
         if document["id"] not in archived_ids),
        None,
    )
    archived_answer_export = answer_export is None and bool(answer_exports)
    profile = store.profile(profile_id, connection=connection)
    catalog = _source_catalog(profile)
    job_fingerprint = _job_fingerprint(store, connection, dict(job), profile_id)

    artifacts = {}
    # Documents bind facts from their own immutable profile snapshot, not the
    # current profile. Missing historical snapshots must fail closed.
    document_catalogs = {profile["version"]: catalog}
    generation_failures = dict(generation_failures or {})
    # Archived artifact names only become clean missing entries when no active
    # binding or recorded failure already explains that artifact name.
    for name in sorted(archived_document_names):
        if name not in generation_failures:
            generation_failures[name] = _DOCUMENT_ARCHIVED_ERROR
    # The latest saved TXT belongs to an earlier attempt if this attempt's
    # answer export failed. Its own persisted manifest and document remain
    # available in history without being bound into the new manifest.
    if answer_export is not None:
        if "draft_answers" in generation_failures:
            answer_export = None
        else:
            export_sha = _digest_map(answer_export["sha256"], _ANSWER_SHA_FORMATS)
            if export_sha is None or set(export_sha) != {"txt"}:
                generation_failures["draft_answers"] = "ANSWER_EXPORT_DIGEST_INVALID"
                answer_export = None
    elif archived_answer_export and "draft_answers" not in generation_failures:
        generation_failures["draft_answers"] = _DOCUMENT_ARCHIVED_ERROR
    for document in active_documents:
        name = _DOCUMENT_KINDS[document["kind"]]
        context = document["generation_context"]
        recorded = context.get("job_fingerprint") if isinstance(context, dict) else None
        digest_map = _digest_map(document["sha256"], _DOCUMENT_SHA_FORMATS)
        if digest_map is None:
            generation_failures[name] = "DOCUMENT_DIGEST_INVALID"
            continue
        version = document["profile_version"]
        if version not in document_catalogs:
            snapshot_exists = connection.execute(select(m.profile_versions.c.id).where(
                m.profile_versions.c.profile_id == profile_id,
                m.profile_versions.c.version == version,
            )).scalar_one_or_none()
            document_catalogs[version] = _source_catalog(
                store.profile(profile_id, version=version, connection=connection)
            ) if snapshot_exists else {}
        source_catalog = document_catalogs[version]
        # Another request may have completed a missing document while this
        # request's preparation was rejected as stale.
        generation_failures.pop(name, None)
        artifacts[name] = {
            "artifact_id": document["id"],
            "version": document["version"],
            "profile_id": profile_id,
            "profile_version": document["profile_version"],
            "job_id": application["job_id"],
            "job_fingerprint": recorded if isinstance(recorded, str) else "",
            "sha256": digest_map,
            "source_facts": [
                {"fact_id": fact_id,
                 "fingerprint": source_catalog.get(fact_id, {}).get(
                     "fingerprint", "" if fact_id in catalog else "absent")}
                 for fact_id in (document["fact_ids"] or []) if isinstance(fact_id, str)
             ],
         }
    if answer_export is not None:
        artifacts["draft_answers"] = _draft_answers_artifact(
            answer_export, profile_id=profile_id, job_id=application["job_id"])
    follow_up = _follow_up_artifact(
        store, profile_id, application, job, profile_version=profile["version"],
        job_fingerprint=job_fingerprint, catalog=catalog)
    if follow_up is not None:
        artifacts["follow_up"] = follow_up
    return build_application_kit_manifest(
        profile={"id": profile_id, "version": profile["version"]},
        job={"id": application["job_id"], "fingerprint": job_fingerprint},
        artifacts=artifacts, source_facts=catalog, generation_failures=generation_failures,
    )


def build_application_kit_manifest_for_application(store, profile_id: str, application_id: str) -> dict:
    """Read-only preview of the current application kit inputs."""
    with store.engine.connect() as connection:
        return _build_manifest_on_connection(
            store, connection, profile_id, application_id)


def _present_persisted(row, invalid_artifacts=None) -> dict:
    manifest = dict(row["manifest"])
    presented = {
        **manifest,
        "application_id": row["application_id"],
        "manifest_version": row["manifest_version"],
        "created_at": row["created_at"],
    }
    if invalid_artifacts:
        presented["invalid_artifacts"] = list(invalid_artifacts)
    return presented


def _expected_manifest_version_mismatch(connection, profile_id: str, application_id: str,
                                        expected_manifest_version,
                                        latest=None) -> bool:
    """A reviewed-answer edit must name the manifest version it was based on."""
    if expected_manifest_version is None:
        return False
    if (isinstance(expected_manifest_version, bool)
            or not isinstance(expected_manifest_version, int)
            or expected_manifest_version < 1):
        return True
    if latest is None:
        latest_version = connection.execute(select(
            m.application_kit_manifests.c.manifest_version,
        ).where(
            m.application_kit_manifests.c.application_id == application_id,
            m.application_kit_manifests.c.profile_id == profile_id,
        ).order_by(
            m.application_kit_manifests.c.manifest_version.desc(),
        ).limit(1)).scalar_one_or_none()
    else:
        latest_version = latest["manifest_version"]
    return latest_version != expected_manifest_version


def prepare_application_kit_manifest_for_application(store, profile_id: str, application_id: str,
                                                    *, generation_failures=None,
                                                    validate_generation=None,
                                                    expected_manifest_version=None) -> dict:
    """Persist an immutable manifest version, reusing an identical latest version.

    SQLite uses an immediate write transaction and PostgreSQL locks the profile
    and application rows, so concurrent identical preparations serialize and
    return one version. Any build or insert failure rolls back completely; a
    retry starts from clean state. Preparation never changes application state
    or authorizes submission or sending.
    """
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            profile_exists = connection.execute(select(m.profiles.c.id).where(
                m.profiles.c.id == profile_id)).scalar_one_or_none()
        elif connection.dialect.name == "postgresql":
            profile_exists = connection.execute(select(m.profiles.c.id).where(
                m.profiles.c.id == profile_id).with_for_update()).scalar_one_or_none()
        else:
            raise ValueError("Unsupported persistence backend")
        if profile_exists is None:
            raise ApplicationKitNotFound(profile_id)
        application = _load_application(
            connection, profile_id, application_id, lock=True)
        manifest = _build_manifest_on_connection(
            store, connection, profile_id, application_id, application=application,
            generation_failures=generation_failures)
        if validate_generation is not None:
            validate_generation(application, manifest)
        if (manifest.get("mode") != "PREPARATION_ONLY"
                or manifest.get("submission_authorized") is not False
                or manifest.get("send_authorized") is not False):
            raise ValueError("Application kit manifest authorization invariant failed")
        latest = connection.execute(select(m.application_kit_manifests).where(
            m.application_kit_manifests.c.application_id == application_id,
            m.application_kit_manifests.c.profile_id == profile_id,
        ).order_by(m.application_kit_manifests.c.manifest_version.desc()).limit(1)).mappings().one_or_none()
        latest_invalid = []
        if latest is not None:
            _latest_manifest, latest_invalid = _persisted_manifest_state(
                connection, latest)
        if expected_manifest_version is not None and (
                isinstance(expected_manifest_version, bool)
                or not isinstance(expected_manifest_version, int)
                or expected_manifest_version < 1):
            raise ApplicationKitManifestMismatch(application_id)
        if (latest is not None
                and not latest_invalid
                and latest["manifest_id"] == manifest["manifest_id"]
                and latest["manifest"] == manifest):
            return _present_persisted(latest)
        if _expected_manifest_version_mismatch(
                connection, profile_id, application_id,
                expected_manifest_version, latest):
            raise ApplicationKitManifestMismatch(application_id)
        manifest_version = 1 if latest is None else latest["manifest_version"] + 1
        created_at = now()
        row = {
            "id": identity("application-kit-manifest", application_id, manifest_version),
            "application_id": application_id,
            "profile_id": profile_id,
            "manifest_version": manifest_version,
            "manifest_id": manifest["manifest_id"],
            "profile_version": manifest["profile"]["version"],
            "job_id": manifest["job"]["id"],
            "job_fingerprint": manifest["job"]["fingerprint"],
            "manifest": manifest,
            "created_at": created_at,
        }
        if latest_invalid:
            _validate_regenerated_manifest(connection, row, latest_invalid)
        connection.execute(m.application_kit_manifests.insert().values(**row))
        _validate_persisted_manifest(connection, row)
        store._audit(connection, application_id, "APPLICATION_KIT_PREPARED", {
            "manifest_id": manifest["manifest_id"],
            "manifest_version": manifest_version,
            "profile_version": row["profile_version"],
            "job_fingerprint": row["job_fingerprint"],
            "review_required": bool(manifest.get("review_required")),
            "artifact_states": {
                name: artifact.get("state")
                for name, artifact in manifest["artifacts"].items()
            },
            "mode": manifest["mode"],
            "submission_authorized": False,
            "send_authorized": False,
        })
        return _present_persisted(row)


def _persisted_query_row(connection, profile_id: str, application_id: str,
                         manifest_version: int | None = None):
    _load_application(connection, profile_id, application_id)
    query = select(m.application_kit_manifests).where(
        m.application_kit_manifests.c.application_id == application_id,
        m.application_kit_manifests.c.profile_id == profile_id,
    )
    if manifest_version is None:
        query = query.order_by(m.application_kit_manifests.c.manifest_version.desc()).limit(1)
    else:
        query = query.where(m.application_kit_manifests.c.manifest_version == manifest_version)
    row = connection.execute(query).mappings().one_or_none()
    if row is None:
        raise ApplicationKitManifestNotFound(application_id)
    return row


def _persisted_row(connection, profile_id: str, application_id: str,
                   manifest_version: int | None = None):
    row = _persisted_query_row(
        connection, profile_id, application_id, manifest_version)
    _validate_persisted_manifest(connection, row)
    return row


def _persisted_readback(connection, profile_id: str, application_id: str,
                        manifest_version: int | None = None):
    row = _persisted_query_row(
        connection, profile_id, application_id, manifest_version)
    _manifest, invalid = _persisted_manifest_state(connection, row)
    return row, invalid


def get_latest_application_kit_manifest(store, profile_id: str, application_id: str) -> dict:
    with store.engine.connect() as connection:
        row, invalid = _persisted_readback(
            connection, profile_id, application_id)
        return _present_persisted(row, invalid)


def get_application_kit_manifest_version(store, profile_id: str, application_id: str,
                                         manifest_version: int) -> dict:
    if (isinstance(manifest_version, bool)
            or not isinstance(manifest_version, int) or manifest_version < 1):
        raise ApplicationKitManifestNotFound(application_id)
    with store.engine.connect() as connection:
        row, invalid = _persisted_readback(
            connection, profile_id, application_id, manifest_version)
        return _present_persisted(row, invalid)


def _draft_answers_artifact(document, *, profile_id: str, job_id: str) -> dict:
    """Describe the latest reviewed answer export without copying its answer text.

    The export records each question's reuse provenance in ``generation_context``;
    answer bodies live only in the private file and are never read here. Items
    entered for this application have no saved answer ID, so the binding uses
    the export's own document ID and item position. The export does not record
    the job snapshot or fact fingerprints, so those stay unsupported.
    """
    from services.documents.answers import _requires_individual_answer_review

    context = document["generation_context"]
    items = context.get("items") if isinstance(context, dict) else None
    if not isinstance(items, list):
        items = []
    answers = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        answer_id = item.get("answer_id")
        if not isinstance(answer_id, str) or not answer_id:
            answer_id = f"{document['id']}#{index + 1}"
        question = item.get("question")
        sensitive = isinstance(question, str) and _requires_individual_answer_review(question)
        answers.append({"answer_id": answer_id, "version": document["version"],
                        "sensitive": sensitive})
    recorded_job = context.get("job_fingerprint") if isinstance(context, dict) else None
    return {
        "artifact_id": document["id"],
        "version": document["version"],
        "profile_id": profile_id,
        "profile_version": document["profile_version"],
        "job_id": job_id,
        "job_fingerprint": recorded_job if isinstance(recorded_job, str) else "",
        "sha256": document["sha256"],
        "source_facts": [],
        "answers": answers,
    }


def _follow_up_draft(store, profile_id, application, job):
    return application_follow_up_draft(store, profile_id, {
        "id": application["id"], "job_id": application["job_id"],
        "title": job["title"], "company": job["company"],
    })


def _follow_up_bytes(candidate):
    return (f"{candidate['email_subject']}\n\n{candidate['email_body']}\n\n"
            f"{candidate['dm_body']}\n").encode("utf-8")


def _follow_up_artifact(store, profile_id, application, job, *, profile_version,
                        job_fingerprint, catalog):
    """Bind the content-addressed follow-up draft for a user-reported applied status.

    The artifact ID is the draft's content hash, bound to the status event
    sequence, so it does not change as quiet-days elapse. The reported status
    is the only source fact. It is user-reported and unverified, so the
    artifact is always review_required. Absent when no draft is eligible.
    """
    draft = _follow_up_draft(store, profile_id, application, job)
    if draft is None:
        return None
    candidate, status_sequence, draft_id, _reported_at = draft
    fact_id = f"status-event:{status_sequence}"
    fingerprint = hashlib.sha256(_canonical_json([
        fact_id, candidate["attribution"], candidate["reported_at"], draft_id,
    ]).encode("utf-8")).hexdigest()
    catalog[fact_id] = {"profile_id": profile_id, "fingerprint": fingerprint,
                        "status": "PENDING"}
    return {
        "artifact_id": draft_id,
        "version": status_sequence,
        "profile_id": profile_id,
        "profile_version": profile_version,
        "job_id": application["job_id"],
        "job_fingerprint": job_fingerprint,
        "sha256": {"txt": hashlib.sha256(_follow_up_bytes(candidate)).hexdigest()},
        "source_facts": [{"fact_id": fact_id, "fingerprint": fingerprint}],
    }


def _canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def read_kit_follow_up(store, profile_id, application_id, manifest_version):
    """Serve only the exact draft identified by the selected manifest."""
    with store.engine.connect() as connection:
        row, invalid = _persisted_readback(
            connection, profile_id, application_id, manifest_version)
        if "follow_up" in invalid:
            raise ApplicationKitManifestMismatch(application_id)
        artifact = row["manifest"]["artifacts"]["follow_up"]
        expected = artifact.get("sha256", {}).get("txt")
        if expected is None:
            raise ApplicationKitManifestNotFound(application_id)
        application = _load_application(connection, profile_id, application_id)
        job = _load_job(connection, application_id, application["job_id"])
        draft = _follow_up_draft(store, profile_id, application, job)
        if (draft is None or draft[1] != artifact.get("version")
                or draft[2] != artifact["artifact_id"]
                or _job_fingerprint(store, connection, job, profile_id) != artifact["job_fingerprint"]):
            raise ValueError("APPLICATION_KIT_FOLLOW_UP_CHANGED")
        content = _follow_up_bytes(draft[0])
        if hashlib.sha256(content).hexdigest() != expected:
            raise ValueError("APPLICATION_KIT_FOLLOW_UP_CHANGED")
        return content


def generate_application_kit(store, profile_id, application_id, output_dir, *,
                             answers, expected_profile_version=None,
                             expected_manifest_version=None, application_registry=None):
    """Generate missing material through the existing local preparation services."""
    from services.automation.global_switches import require_global_switch
    from services.documents.answers import export_answers
    from services.documents.errors import PreparationError
    from services.documents.generate import application_preparation_config, prepare

    with store.engine.connect() as connection:
        application = dict(_load_application(connection, profile_id, application_id))
        profile = store.profile(profile_id, connection=connection)
        if answers or expected_profile_version is not None:
            if expected_profile_version is None:
                expected_profile_version = profile["version"]
            if (expected_profile_version != profile["version"]
                    or expected_profile_version != application["profile_version"]):
                raise PreparationError("APPLICATION_KIT_INPUTS_CHANGED", "Reload the application kit")
        job = _load_job(connection, application_id, application["job_id"])
        fingerprint = _job_fingerprint(store, connection, job, profile_id)
        existing = set(connection.execute(select(m.documents.c.kind).where(
            m.documents.c.application_id == application_id,
            m.documents.c.version == application["document_version"],
            m.documents.c.kind.in_(tuple(_DOCUMENT_KINDS)),
        )).scalars())
        idempotent_latest = None
        if _expected_manifest_version_mismatch(
                connection, profile_id, application_id, expected_manifest_version):
            expected_value_valid = (
                not isinstance(expected_manifest_version, bool)
                and isinstance(expected_manifest_version, int)
                and expected_manifest_version >= 1)
            latest = (_latest_manifest_row(
                connection, profile_id, application_id)
                if expected_value_valid else None)
            idempotent = False
            if latest is not None:
                latest_manifest, latest_invalid = _persisted_manifest_state(
                    connection, latest)
                if not latest_invalid:
                    preview = _build_manifest_on_connection(
                        store, connection, profile_id, application_id,
                        application=application)
                    if (preview["manifest_id"] == latest["manifest_id"]
                            and preview == latest["manifest"]):
                        missing_documents = _DOCUMENT_KINDS.keys() - existing
                        if (not missing_documents
                                and _idempotent_answers_bound(
                                    connection, store, profile_id, application_id,
                                    answers, latest_manifest,
                                    profile_version=profile["version"])):
                            idempotent = True
                            idempotent_latest = _present_persisted(latest)
            if not idempotent:
                raise ApplicationKitManifestMismatch(application_id)
    require_global_switch(profile, "application_prep_enabled")
    require_global_switch(profile, "document_generation_enabled")
    if not re.fullmatch(r"[0-9a-f]{64}", application_id):
        raise PreparationError("APPLICATION_KIT_INVALID_ID", "Invalid application identifier")
    if idempotent_latest is not None:
        return idempotent_latest

    def validate_inputs(connection, current_profile, current_application):
        current_job = _load_job(connection, application_id, current_application["job_id"])
        require_global_switch(current_profile, "application_prep_enabled")
        require_global_switch(current_profile, "document_generation_enabled")
        if (profile["version"] != current_profile["version"]
                or current_application["profile_id"] != profile_id
                or current_application["profile_version"] != expected_profile_version
                or current_application["job_id"] != application["job_id"]
                or current_application["route_id"] != application["route_id"]
                or _job_fingerprint(store, connection, current_job, profile_id) != fingerprint):
            raise PreparationError("APPLICATION_KIT_INPUTS_CHANGED", "Reload the application kit")
        return fingerprint

    failures = {}
    missing = _DOCUMENT_KINDS.keys() - existing
    if missing:
        try:
            if application["state"] != "PREPARED":
                raise PreparationError("APPLICATION_KIT_STATE_BLOCKED",
                                       "The application cannot be changed by kit generation")
            if not existing and not application["fact_ids"] and application["document_version"] == 1:
                config = {"route_mode": "THIS_ROUTE", "route_id": application["route_id"],
                          "tailor_resume": True}
            else:
                config = application_preparation_config(store, application)
            prepare(
                store, application["job_id"], profile_id, output_dir, **config,
                profile_version=profile["version"], application_registry=application_registry,
                kit_job_fingerprint=fingerprint,
                reprepare_expected={
                    "application_id": application_id,
                    "document_version": application["document_version"],
                    "application_profile_version": application["profile_version"],
                    "profile_version": profile["version"],
                    "state": application["state"],
                },
            )
        except (PreparationError, OSError) as error:
            code = error.code if isinstance(error, PreparationError) else "DOCUMENT_GENERATION_FAILED"
            failures.update({_DOCUMENT_KINDS[kind]: code for kind in missing})
    exported_id = None
    if answers:
        try:
            exported = export_answers(store, application_id, output_dir, answers,
                                      kit_input_snapshot=validate_inputs)
            exported_id = exported["id"]
        except PreparationError:
            raise
        except (ValueError, OSError):
            failures["draft_answers"] = "ANSWER_EXPORT_FAILED"

    def validate_generation(current_application, manifest):
        # Export and manifest persistence use separate transactions. Check the
        # locked readback before reusing or inserting a version, including retries.
        if (manifest["profile"]["version"] != expected_profile_version
                or current_application["profile_version"] != expected_profile_version
                or current_application["route_id"] != application["route_id"]
                or manifest["job"]["id"] != application["job_id"]
                or manifest["job"]["fingerprint"] != fingerprint
                or manifest["artifacts"]["draft_answers"].get("artifact_id") != exported_id):
            raise PreparationError("APPLICATION_KIT_INPUTS_CHANGED", "Reload the application kit")

    return prepare_application_kit_manifest_for_application(
        store, profile_id, application_id, generation_failures=failures,
        expected_manifest_version=expected_manifest_version,
        validate_generation=validate_generation if answers else None)
