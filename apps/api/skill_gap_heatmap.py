"""Profile-scoped read-only skill-gap heatmap endpoint."""
from __future__ import annotations

from typing import Callable

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import NoResultFound

from services.ai.tasks import AITask, AITaskConfiguration, AITaskRouter
from services.learning.skill_gap_learning_plan import create_skill_gap_learning_plan
from services.learning.skill_gap_heatmap import get_skill_gap_heatmap


class SkillGapLearningPlanRequest(BaseModel):
    """Explicit current-profile version required for a separate plan request."""

    model_config = ConfigDict(strict=True, extra="forbid")

    profile_version: str = Field(pattern=r"^[0-9a-f]{64}$")


_LEARNING_PLAN_TIMEOUT_SECONDS = 20.0


def create_skill_gap_heatmap_router(
    store,
    *,
    router_factory: Callable[[AITaskConfiguration], object] | None = None,
) -> APIRouter:
    """Build the deterministic heatmap endpoint for one profile."""
    router = APIRouter()

    @router.get("/profiles/{profile_id}/skill-gap-heatmap")
    def skill_gap_heatmap(
        profile_id: str,
        profile_version: str | None = Query(default=None, min_length=64, max_length=64),
    ):
        try:
            heatmap = get_skill_gap_heatmap(
                store, profile_id, profile_version=profile_version,
            )
        except NoResultFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "SKILL_GAP_PROFILE_NOT_FOUND"},
            ) from None
        except ValueError as error:
            if "stale" in str(error).casefold():
                raise HTTPException(
                    status_code=409,
                    detail={"code": "SKILL_GAP_PROFILE_VERSION_STALE"},
                ) from None
            raise

        return {"profile_id": profile_id, **heatmap}

    @router.post("/profiles/{profile_id}/skill-gap-heatmap/learning-plan")
    def skill_gap_learning_plan(
        profile_id: str,
        value: SkillGapLearningPlanRequest,
        request: Request,
    ):
        # Path scope is authoritative; reject a conflicting selected-profile
        # header so a stale client cannot invoke work against another profile.
        selected_profile_id = request.headers.get("X-Profile-ID")
        if selected_profile_id is not None and selected_profile_id != profile_id:
            raise HTTPException(
                status_code=404,
                detail={"code": "SKILL_GAP_PROFILE_NOT_FOUND"},
            )
        try:
            heatmap = get_skill_gap_heatmap(
                store, profile_id, profile_version=value.profile_version,
            )
        except NoResultFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "SKILL_GAP_PROFILE_NOT_FOUND"},
            ) from None
        except ValueError as error:
            if "stale" in str(error).casefold():
                raise HTTPException(
                    status_code=409,
                    detail={"code": "SKILL_GAP_PROFILE_VERSION_STALE"},
                ) from None
            raise

        try:
            configuration = AITaskConfiguration.from_mapping(
                store.ai_task_settings(profile_id),
            )
            selection = configuration.for_task(AITask.SKILL_GAP_LEARNING_PLAN)
        except (NoResultFound, TypeError, ValueError):
            result = {"status": "UNAVAILABLE", "heatmap": heatmap, "plan": None}
        else:
            if selection.provider == "disabled":
                result = create_skill_gap_learning_plan(heatmap, enabled=False)
            else:
                try:
                    router = (
                        router_factory(configuration)
                        if router_factory is not None
                        else AITaskRouter(configuration)
                    )
                    result = create_skill_gap_learning_plan(
                        heatmap,
                        router,
                        enabled=True,
                        timeout_seconds=_LEARNING_PLAN_TIMEOUT_SECONDS,
                    )
                except Exception:
                    # Keep profile response independent of provider setup errors.
                    result = {
                        "status": "UNAVAILABLE", "heatmap": heatmap, "plan": None,
                    }

        return {
            "profile_id": profile_id,
            **heatmap,
            "learning_plan_status": result["status"],
            "learning_plan": result["plan"],
        }

    return router
