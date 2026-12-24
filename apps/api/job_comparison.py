"""Read-only comparison of explicitly selected, currently scored jobs."""

from collections.abc import Mapping, Sequence
from importlib import import_module
from math import isfinite
from typing import Any, Protocol

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from services.discovery.jobs_query_policy import (
    JobsMembershipContext, JobsMembershipQuery, resolve_jobs_membership, without_jobs_posting_window,
)
from services.discovery.skill_taxonomy import canonical_skill_id, skill_label
from services.discovery.matching import SCORING_METHOD_VERSION


class ComparisonService(Protocol):
    def __call__(
        self,
        *,
        profile_id: str,
        search_profile_id: str,
        job_ids: Sequence[str],
        snapshots: Sequence[Mapping[str, Any]],
    ) -> Mapping[str, Any]: ...


def _error(status_code: int, code: str) -> None:
    raise HTTPException(status_code=status_code, detail={"code": code})


class JobComparisonRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    job_ids: list[str] = Field(min_length=2, max_length=10)
    include_dismissed: bool | None = None
    include_blacklisted: bool | None = None
    membership_context: JobsMembershipContext | None = None

    @field_validator("job_ids")
    @classmethod
    def validate_ids(cls, values: list[str]) -> list[str]:
        if any(not value.strip() or value != value.strip() or len(value) > 128 for value in values):
            raise ValueError("job_ids must contain bounded, nonblank, trimmed identifiers")
        if len(set(values)) != len(values):
            raise ValueError("job_ids must be unique")
        return values


def _comparison_service():
    """Load Kanan's pure comparison contract at request time for integration-safe mounting."""
    try:
        return import_module("services.matching.job_comparison").compare_scored_jobs
    except (ImportError, AttributeError) as exc:
        raise HTTPException(status_code=503, detail={"code": "JOB_COMPARISON_SERVICE_UNAVAILABLE"}) from exc


def _scoring_snapshot(search_criteria: Any, match: Mapping[str, Any], *,
                      job: Mapping[str, Any] | None = None,
                      profile: Mapping[str, Any] | None = None,
                      feedback_preferences=None) -> list[dict]:
    """Project and validate immutable contribution provenance for a saved match."""
    from apps.api.matching_explanations import (
        _breakdown_contributions,
        _current_resolution,
        _number,
        _scoring_method_receipt,
        _stored_contributions,
        _validate_contribution_score,
        _validate_current_evidence,
    )

    score = match["score"]
    if type(score) not in (int, float) or not isfinite(score) or not 0 <= score <= 100:
        _error(409, "JOB_COMPARISON_STALE_CONTEXT")
    components = match["components"]
    if not isinstance(components, dict):
        _error(409, "JOB_COMPARISON_STALE_CONTEXT")
    method_version, method_scope, deduction_points = _scoring_method_receipt(components)
    allow_feedback = method_version == SCORING_METHOD_VERSION
    resolution = _current_resolution(search_criteria)
    saved_profile = components.get("scoring_profile")
    if saved_profile is not None and not isinstance(saved_profile, dict):
        _error(409, "JOB_COMPARISON_STALE_CONTEXT")
    if (resolution.profile is not None or method_version == SCORING_METHOD_VERSION
            or bool(feedback_preferences)
            or (method_scope == "ordinary"
                and "feedback_preference_score" in components)):
        if not isinstance(job, Mapping) or not isinstance(profile, Mapping):
            _error(409, "JOB_COMPARISON_STALE_CONTEXT")
        _validate_current_evidence(
            job, profile, search_criteria, match,
            method_version=method_version, scope=method_scope,
            feedback_preferences=feedback_preferences,
        )
    if resolution.profile is None:
        if saved_profile is not None and saved_profile.get("selection") != "LEGACY_DEFAULT":
            _error(409, "JOB_COMPARISON_STALE_CONTEXT")
        contributions = _stored_contributions(
            components, resolution, allow_feedback=allow_feedback,
        )
        if not contributions:
            baseline = (
                components.get("score_before_preferred_denial")
                if method_version == SCORING_METHOD_VERSION else score
            )
            if not _number(baseline):
                _error(409, "JOB_COMPARISON_STALE_CONTEXT")
            contributions = [{
                "dimension": "skills", "weight": 100.0, "raw_score": baseline,
                "weighted_contribution": baseline,
                "explanation": (
                    "Deterministic skill coverage baseline before recorded "
                    "preferred-skill deductions and reviewed feedback adjustments."
                    if method_version == SCORING_METHOD_VERSION else
                    "The saved deterministic match score is preserved because no scoring profile was selected."
                ),
                "provenance": {"source": "LEGACY_MATCH_BASELINE"},
            }]
    else:
        expected = resolution.explanation
        if (not isinstance(saved_profile, dict)
                or saved_profile.get("profile_id") != expected["profile_id"]
                or saved_profile.get("profile_version") != expected["profile_version"]
                or saved_profile.get("selected_role_family") != expected["selected_role_family"]
                or saved_profile.get("selection") != expected["selection"]):
            _error(409, "JOB_COMPARISON_STALE_CONTEXT")
        contributions = _stored_contributions(
            components, resolution, allow_feedback=allow_feedback,
        )
    _validate_contribution_score(
        score, contributions, resolution,
        deduction_points=deduction_points, allow_feedback=allow_feedback,
        feedback_receipt=(
            components.get("feedback_preference_score")
            if method_scope == "ordinary" and method_version == SCORING_METHOD_VERSION
            else None
        ),
        feedback_scope=(
            "ordinary" if method_version == SCORING_METHOD_VERSION else "legacy"
        ),
    )
    return _breakdown_contributions(
        components, contributions, method_version=method_version,
        method_scope=method_scope,
    )


def _required_requirements(attributes: Any) -> list[dict] | None:
    """Return only explicit, provenance-backed, structured required terms.

    Description mentions and untrusted/missing provenance never become comparison
    evidence. The pure service validates malformed normalized terms and preserves
    their unknown state.
    """
    if not isinstance(attributes, dict):
        return None
    if attributes.get("skill_evidence") not in {
        "structured_requirements", "structured_required_skills",
    }:
        return None
    required = attributes.get("required_skills")
    source = attributes.get("source_type")
    if (not isinstance(required, list) or not isinstance(source, str)
            or not source.strip()):
        return None
    evidence_ref = attributes.get("requirement_source_ref", attributes.get("source_ref"))
    if evidence_ref is not None and (not isinstance(evidence_ref, str) or not evidence_ref.strip()):
        return None

    provenance = {"source": source.strip()}
    if evidence_ref is not None:
        provenance["evidence_ref"] = evidence_ref.strip()
    terms = []
    for value in required:
        # Stored matching attributes have historically held taxonomy labels. Convert
        # only those explicit values to their canonical normalized labels; unknown
        # values remain verbatim for the service to report as invalid stored evidence.
        normalized_id = canonical_skill_id(value) if isinstance(value, str) else None
        normalized = skill_label(normalized_id).casefold() if normalized_id else None
        terms.append({
            "normalized_term": normalized if normalized is not None else value,
            "provenance": dict(provenance),
        })
    return terms


def create_job_comparison_router(
    store,
    compare_scored_jobs: ComparisonService | None = None,
) -> APIRouter:
    """Create a read-only endpoint over current persisted matches for one saved search."""
    router = APIRouter()

    @router.post(
        "/profiles/{profile_id}/search-profiles/{search_profile_id}/jobs/compare"
    )
    def compare_jobs(profile_id: str, search_profile_id: str, request: JobComparisonRequest):
        with store.read_snapshot() as connection:
            try:
                profile = store.profile(profile_id, connection=connection)
            except NoResultFound:
                _error(404, "JOB_COMPARISON_SCOPE_MISMATCH")

            search = connection.execute(select(m.search_profiles).where(
                m.search_profiles.c.id == search_profile_id,
                m.search_profiles.c.profile_id == profile_id,
            )).mappings().one_or_none()
            if search is None:
                _error(409, "JOB_COMPARISON_SCOPE_MISMATCH")

            context = request.membership_context
            visibility = {
                key: value for key, value in (
                    ("include_dismissed", request.include_dismissed),
                    ("include_blacklisted", request.include_blacklisted),
                ) if value is not None
            }
            if context is not None and visibility:
                _error(422, "JOB_COMPARISON_AMBIGUOUS_VISIBILITY")
            criteria = search["criteria"]
            if context is not None and (context.profile_id != profile_id or context.search_profile_id != search_profile_id):
                _error(409, "JOB_COMPARISON_SCOPE_MISMATCH")
            try:
                options = resolve_jobs_membership(
                    store, profile_id, criteria, context.query if context else JobsMembershipQuery(**visibility),
                    connection=connection,
                )
            except TypeError:
                _error(409, "JOB_COMPARISON_STALE_CONTEXT")
            except ValueError as exc:
                if context is not None:
                    raise HTTPException(422, str(exc)) from None
                _error(409, "JOB_COMPARISON_STALE_CONTEXT")
            try:
                jobs = store.jobs(profile_id=profile_id, job_ids=request.job_ids,
                                  limit=None, connection=connection, **options)
                by_job = {row["id"]: row for row in jobs}
                missing_ids = set(request.job_ids) - by_job.keys()
                if missing_ids and context is not None:
                    without_window = without_jobs_posting_window(options)
                    if without_window is not None:
                        undated_jobs = store.jobs(profile_id=profile_id, job_ids=missing_ids,
                                                 limit=None, connection=connection, **without_window)
                        if {row["id"] for row in undated_jobs} == missing_ids:
                            _error(409, "JOB_COMPARISON_STALE_VIEW")
            except (TypeError, ValueError):
                _error(409, "JOB_COMPARISON_STALE_CONTEXT")
            if missing_ids:
                _error(409, "JOB_COMPARISON_SCOPE_MISMATCH")

            match_rows = connection.execute(select(m.matches).where(
                m.matches.c.profile_id == profile_id,
                m.matches.c.job_id.in_(request.job_ids),
            )).mappings().all()
            matches_by_job = {}
            for match in match_rows:
                matches_by_job.setdefault(match["job_id"], []).append(match)
            from services.matching.user_match_feedback import (
                list_feedback_preferences_on,
            )
            feedback_preferences = list_feedback_preferences_on(
                connection, profile_id,
            )["items"]

            snapshots = []
            for job_id in request.job_ids:
                matches = matches_by_job.get(job_id, [])
                if not matches:
                    _error(409, "JOB_COMPARISON_SCOPE_MISMATCH")
                current = [row for row in matches if row["profile_version"] == profile["version"]]
                if len(current) != 1:
                    if matches:
                        _error(409, "JOB_COMPARISON_STALE_CONTEXT")
                    _error(409, "JOB_COMPARISON_SCOPE_MISMATCH")
                match = current[0]
                job = by_job[job_id]
                if match.get("score") is None:
                    from apps.api.matching_explanations import _has_confirmed_zero_denominator_coverage

                    if not _has_confirmed_zero_denominator_coverage(match, job, profile):
                        _error(409, "JOB_COMPARISON_STALE_CONTEXT")
                    contributions = []
                else:
                    try:
                        contributions = _scoring_snapshot(
                            search["criteria"], match, job=job, profile=profile,
                            feedback_preferences=feedback_preferences,
                        )
                    except HTTPException as exc:
                        if exc.status_code == 409:
                            _error(409, "JOB_COMPARISON_STALE_CONTEXT")
                        raise

                snapshot = {
                    "job_id": job_id,
                    "title": job["title"],
                    "company": job["company"],
                    "match_score": match["score"],
                    "scoring_contributions": contributions,
                }
                requirements = _required_requirements(job["attributes"])
                if requirements is not None:
                    snapshot["required_requirements"] = requirements
                snapshots.append(snapshot)

        service = compare_scored_jobs or _comparison_service()
        result = service(
            profile_id=profile_id,
            search_profile_id=search_profile_id,
            job_ids=list(request.job_ids),
            snapshots=snapshots,
        )
        if not isinstance(result, Mapping):
            _error(503, "JOB_COMPARISON_SERVICE_UNAVAILABLE")
        return dict(result)

    return router
