"""Profile-scoped, read-only auto-submit rule explanation (MJ-REQ-150)."""
from fastapi import APIRouter, HTTPException
from sqlalchemy.orm.exc import NoResultFound

from services.applications.auto_submit_facts import read_auto_submit_rule


def create_application_auto_submit_rule_router(store):
    router = APIRouter()

    @router.get("/profiles/{profile_id}/applications/{application_id}/auto-submit-rule")
    def get_auto_submit_rule(profile_id: str, application_id: str):
        try:
            return read_auto_submit_rule(store, profile_id, application_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None

    return router
