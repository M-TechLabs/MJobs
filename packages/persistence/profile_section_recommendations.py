"""Durable, immutable profile-scoped recommendation revisions."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from uuid import uuid4

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, JSON, String, Table, UniqueConstraint, select
from sqlalchemy.exc import NoResultFound

from packages.persistence.models import metadata, profiles
from services.career_profile.section_recommendations import (
    SectionRecommendationError,
    build_recommendations,
    initial_decisions,
)


profile_section_recommendation_revisions = Table(
    "profile_section_recommendation_revisions",
    metadata,
    Column("id", String(128), primary_key=True),
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("version", Integer, nullable=False),
    Column("profile_version", String(64), nullable=False),
    Column("goal_snapshot", JSON, nullable=False),
    Column("recommendations", JSON, nullable=False),
    Column("decisions", JSON, nullable=False),
    Column("request_id", String(128), nullable=False),
    Column("payload_fingerprint", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("profile_id", "version", name="uq_profile_section_recommendation_version"),
    UniqueConstraint("profile_id", "request_id", name="uq_profile_section_recommendation_request"),
    CheckConstraint("version > 0", name="ck_profile_section_recommendation_version_positive"),
)
Index("ix_profile_section_recommendation_profile_created",
      profile_section_recommendation_revisions.c.profile_id,
      profile_section_recommendation_revisions.c.created_at)


class ProfileSectionRecommendationStoreError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _validate_identity(profile_id: str, expected_version: int, request_id: str) -> None:
    if (type(profile_id) is not str or not profile_id.strip() or len(profile_id) > 128
            or type(expected_version) is not int or expected_version < 0
            or type(request_id) is not str or not request_id.strip() or len(request_id) > 128):
        raise ProfileSectionRecommendationStoreError("INVALID_REQUEST")


def _row(value) -> dict:
    result = dict(value)
    for key in ("goal_snapshot", "recommendations", "decisions"):
        result[key] = deepcopy(result[key])
    created_at = result.get("created_at")
    if isinstance(created_at, datetime):
        result["created_at"] = created_at.isoformat()
    return result


def _fingerprint(*, profile_version, goals, recommendations, decisions) -> str:
    payload = {"profile_version": profile_version, "goals": goals,
               "recommendations": recommendations, "decisions": decisions}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _lock_profile(connection, profile_id: str) -> str:
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        query = select(profiles.c.version).where(profiles.c.id == profile_id)
    elif connection.dialect.name == "postgresql":
        query = select(profiles.c.version).where(profiles.c.id == profile_id).with_for_update()
    else:
        raise ProfileSectionRecommendationStoreError("PERSISTENCE_BACKEND_UNSUPPORTED")
    try:
        return connection.execute(query).scalar_one()
    except NoResultFound:
        raise ProfileSectionRecommendationStoreError("PROFILE_NOT_FOUND") from None


def list_profile_section_recommendations(store, profile_id: str) -> list[dict]:
    if type(profile_id) is not str or not profile_id.strip() or len(profile_id) > 128:
        raise ProfileSectionRecommendationStoreError("INVALID_REQUEST")
    try:
        with store.engine.connect() as connection:
            rows = connection.execute(
                select(profile_section_recommendation_revisions)
                .where(profile_section_recommendation_revisions.c.profile_id == profile_id)
                .order_by(profile_section_recommendation_revisions.c.version)
            ).mappings().all()
        return [_row(row) for row in rows]
    except ProfileSectionRecommendationStoreError:
        raise
    except Exception as error:
        raise ProfileSectionRecommendationStoreError("READ_FAILED") from error


def _append(store, *, profile_id: str, expected_version: int, profile_version: str,
            goals: list[str], recommendations: list[dict], decisions: dict,
            request_id: str) -> dict:
    _validate_identity(profile_id, expected_version, request_id)
    if type(profile_version) is not str or not profile_version:
        raise ProfileSectionRecommendationStoreError("INVALID_REQUEST")
    fingerprint = _fingerprint(profile_version=profile_version, goals=goals,
                               recommendations=recommendations, decisions=decisions)
    try:
        with store.engine.connect() as connection:
            with connection.begin():
                locked_profile_version = _lock_profile(connection, profile_id)
                current_profile = store.profile(profile_id, connection=connection)
                if (current_profile.get("version") != locked_profile_version
                        or current_profile.get("version") != profile_version):
                    raise ProfileSectionRecommendationStoreError("STALE_PROFILE")
                idem = connection.execute(
                    select(profile_section_recommendation_revisions).where(
                        profile_section_recommendation_revisions.c.profile_id == profile_id,
                        profile_section_recommendation_revisions.c.request_id == request_id)
                ).mappings().one_or_none()
                if idem is not None:
                    if idem["payload_fingerprint"] != fingerprint:
                        raise ProfileSectionRecommendationStoreError("REQUEST_CONFLICT")
                    return _row(idem)
                latest = connection.execute(
                    select(profile_section_recommendation_revisions)
                    .where(profile_section_recommendation_revisions.c.profile_id == profile_id)
                    .order_by(profile_section_recommendation_revisions.c.version.desc())
                    .limit(1)
                ).mappings().one_or_none()
                current_version = latest["version"] if latest else 0
                if current_version != expected_version:
                    raise ProfileSectionRecommendationStoreError("STALE_REVISION")
                values = {
                    "id": uuid4().hex,
                    "profile_id": profile_id,
                    "version": current_version + 1,
                    "profile_version": profile_version,
                    "goal_snapshot": deepcopy(goals),
                    "recommendations": deepcopy(recommendations),
                    "decisions": deepcopy(decisions),
                    "request_id": request_id,
                    "payload_fingerprint": fingerprint,
                    "created_at": datetime.now(timezone.utc),
                }
                connection.execute(profile_section_recommendation_revisions.insert().values(**values))
                saved = connection.execute(
                    select(profile_section_recommendation_revisions).where(
                        profile_section_recommendation_revisions.c.id == values["id"])
                ).mappings().one()
                result = _row(saved)
                if (result["version"] != expected_version + 1
                        or result["profile_version"] != profile_version
                        or result["payload_fingerprint"] != fingerprint):
                    raise ProfileSectionRecommendationStoreError("READBACK_INVALID")
                return result
    except ProfileSectionRecommendationStoreError:
        raise
    except Exception as error:
        raise ProfileSectionRecommendationStoreError("WRITE_FAILED") from error


def create_profile_section_recommendations(store, *, profile_id: str,
                                           expected_version: int,
                                           expected_profile_version: str,
                                           selected_goals: list[str],
                                           before: dict[str, str],
                                           request_id: str) -> dict:
    _validate_identity(profile_id, expected_version, request_id)
    try:
        profile = store.profile(profile_id)
    except (NoResultFound, KeyError, TypeError, ValueError):
        raise ProfileSectionRecommendationStoreError("PROFILE_NOT_FOUND") from None
    if profile.get("version") != expected_profile_version:
        raise ProfileSectionRecommendationStoreError("STALE_PROFILE")
    try:
        recommendations = build_recommendations(profile, selected_goals, before)
    except SectionRecommendationError as error:
        raise ProfileSectionRecommendationStoreError(error.code) from None
    decisions = initial_decisions(recommendations)
    return _append(store, profile_id=profile_id, expected_version=expected_version,
                   profile_version=expected_profile_version, goals=selected_goals,
                   recommendations=recommendations, decisions=decisions, request_id=request_id)


def record_profile_section_decisions(store, *, profile_id: str,
                                     expected_version: int,
                                     changes: list[dict], request_id: str) -> dict:
    _validate_identity(profile_id, expected_version, request_id)
    try:
        profile = store.profile(profile_id)
    except (NoResultFound, KeyError, TypeError, ValueError):
        raise ProfileSectionRecommendationStoreError("PROFILE_NOT_FOUND") from None
    rows = list_profile_section_recommendations(store, profile_id)
    latest = rows[-1] if rows else None
    if latest is None:
        raise ProfileSectionRecommendationStoreError("REVISION_NOT_FOUND")
    if latest["profile_version"] != profile.get("version"):
        raise ProfileSectionRecommendationStoreError("STALE_PROFILE")
    if latest["version"] != expected_version:
        raise ProfileSectionRecommendationStoreError("STALE_REVISION")
    if type(changes) is not list or not changes:
        raise ProfileSectionRecommendationStoreError("DECISIONS_INVALID")
    decisions = deepcopy(latest["decisions"])
    recommendations_by_id = {item.get("recommendation_id"): item
                              for item in latest["recommendations"] if type(item) is dict}
    seen = set()
    for change in changes:
        if type(change) is not dict or set(change) != {"recommendation_id", "decision", "edited_text"}:
            raise ProfileSectionRecommendationStoreError("DECISIONS_INVALID")
        recommendation_id, decision, edited_text = (
            change["recommendation_id"], change["decision"], change["edited_text"])
        if (type(recommendation_id) is not str or recommendation_id not in decisions
                or type(decision) is not str
                or recommendation_id in seen or decision not in {"ACCEPTED", "REJECTED", "EDITED"}
                or (decision == "EDITED" and (type(edited_text) is not str or not edited_text.strip()
                                               or len(edited_text) > 20_000))
                or (decision != "EDITED" and edited_text is not None)):
            raise ProfileSectionRecommendationStoreError("DECISIONS_INVALID")
        if decision == "ACCEPTED" and not recommendations_by_id[recommendation_id].get("fact_ids"):
            raise ProfileSectionRecommendationStoreError("DECISIONS_INVALID")
        seen.add(recommendation_id)
        decisions[recommendation_id] = {
            "decision": decision,
            "edited_text": edited_text.strip() if decision == "EDITED" else None,
            "edited_text_validation": "USER_AUTHORED_UNVALIDATED" if decision == "EDITED" else None,
        }
    return _append(store, profile_id=profile_id, expected_version=expected_version,
                   profile_version=latest["profile_version"], goals=latest["goal_snapshot"],
                   recommendations=latest["recommendations"], decisions=decisions,
                   request_id=request_id)
