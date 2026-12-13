"""Explicit, read-only Dice preview endpoint."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import NoResultFound


class DicePreviewRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    keyword: str = Field(min_length=1, max_length=200)
    location: str | None = Field(default=None, max_length=200)


def create_dice_preview_router(store, operation_mode: str):
    router = APIRouter()

    @router.post("/profiles/{profile_id}/source-previews/dice")
    def preview_dice(profile_id: str, payload: DicePreviewRequest):
        if operation_mode != "PERSONAL":
            raise HTTPException(403, {"code": "DICE_PREVIEW_FIXTURE_MODE"})
        try:
            # The profile data is used only to establish existence. It is never
            # passed to, or included in inputs for, the external provider.
            store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, "Profile not found") from None

        try:
            # The provider leaf may be composed independently; keep import lazy
            # so create_app remains usable while that component is unavailable.
            from services.discovery.dice_preview import search_dice_jobs

            jobs = search_dice_jobs(payload.keyword, payload.location)
        except Exception:
            raise HTTPException(503, {"code": "DICE_PREVIEW_UNAVAILABLE"}) from None

        try:
            public_jobs = [
                {"title": job["title"], "company": job["company"], "url": job["url"]}
                for job in jobs
            ]
        except (KeyError, TypeError):
            raise HTTPException(503, {"code": "DICE_PREVIEW_UNAVAILABLE"}) from None
        return {"provider": "dice", "jobs": public_jobs}

    return router
