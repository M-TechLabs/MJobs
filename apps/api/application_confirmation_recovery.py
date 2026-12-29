"""Explicit local receipt verification without application submission."""
from fastapi import APIRouter, Body, HTTPException
from sqlalchemy.orm.exc import NoResultFound
from services.applications.confirmation_recovery import ConfirmationConflict, reconcile_confirmation


def create_application_confirmation_recovery_router(store, mock_origin, operation_mode):
    router = APIRouter()

    @router.get("/profiles/{profile_id}/applications/{application_id}/confirmation-check/latest")
    def read_confirmation(profile_id: str, application_id: str):
        # This reads only durable evidence. Reloading the dashboard must never
        # trigger a provider lookup or repeat the submission step.
        from services.applications.confirmation_recovery import latest_confirmation_check

        try:
            return {"result": latest_confirmation_check(
                store, profile_id, application_id, operation_mode=operation_mode)}
        except NoResultFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        except ConfirmationConflict as error:
            raise HTTPException(409, {"code": str(error)}) from None

    @router.get("/profiles/{profile_id}/applications/{application_id}/confirmation-check",
                include_in_schema=False)
    def reject_get_confirmation(profile_id: str, application_id: str):
        raise HTTPException(405, {"code": "METHOD_NOT_ALLOWED"}, headers={"Allow": "POST"})

    @router.post("/profiles/{profile_id}/applications/{application_id}/confirmation-check")
    def check_confirmation(profile_id: str, application_id: str, payload: object = Body(...)):
        if not isinstance(payload, dict) or set(payload) != {"request_id"}:
            raise HTTPException(422, {"code": "CONFIRMATION_REQUEST_INVALID"})
        try:
            return reconcile_confirmation(store, profile_id, application_id, mock_origin,
                                          payload["request_id"], operation_mode=operation_mode)
        except NoResultFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        except ConfirmationConflict as error:
            raise HTTPException(409, {"code": str(error)}) from None
        except (ValueError, TimeoutError):
            raise HTTPException(503, {"code": "CONFIRMATION_CHECK_UNAVAILABLE"}) from None

    @router.get("/profiles/{profile_id}/applications/{application_id}/user-confirmation/latest")
    def read_user_confirmation(profile_id: str, application_id: str):
        from services.applications.user_confirmation import (
            UserConfirmationConflict,
            latest_user_confirmation,
        )

        try:
            return {"result": latest_user_confirmation(store, profile_id, application_id)}
        except NoResultFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        except UserConfirmationConflict as error:
            raise HTTPException(409, {"code": str(error)}) from None

    @router.get("/profiles/{profile_id}/applications/{application_id}/user-confirmation",
                include_in_schema=False)
    def reject_get_user_confirmation(profile_id: str, application_id: str):
        raise HTTPException(405, {"code": "METHOD_NOT_ALLOWED"}, headers={"Allow": "POST"})

    @router.post("/profiles/{profile_id}/applications/{application_id}/user-confirmation")
    def save_user_confirmation(profile_id: str, application_id: str, payload: object = Body(...)):
        from services.applications.user_confirmation import (
            UserConfirmationConflict,
            UserConfirmationValidationError,
            record_user_confirmation,
            undo_user_confirmation,
        )

        required_keys = {
            "request_id",
            "confirmed_at",
            "confirmation_url",
            "confirmation_text",
            "reference_number",
        }
        if not isinstance(payload, dict):
            raise HTTPException(422, {"code": "USER_CONFIRMATION_REQUEST_INVALID"})
        try:
            if set(payload) == {"request_id", "undo_confirmation_id"}:
                return undo_user_confirmation(store, profile_id, application_id, **payload)
            if set(payload) == required_keys or (
                set(payload) == required_keys | {"replaces_confirmation_id"}
                and payload["replaces_confirmation_id"] is not None
            ):
                return record_user_confirmation(store, profile_id, application_id, **payload)
            raise HTTPException(422, {"code": "USER_CONFIRMATION_REQUEST_INVALID"})
        except NoResultFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        except UserConfirmationValidationError as error:
            raise HTTPException(422, {"code": str(error)}) from None
        except UserConfirmationConflict as error:
            raise HTTPException(409, {"code": str(error)}) from None

    return router
