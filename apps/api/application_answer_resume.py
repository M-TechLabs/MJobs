"""Public exact-binding API for a reviewed mock-application resume."""
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm.exc import NoResultFound

from packages.persistence import models as m
from services.applications.answer_resume import admit_resume, read_resume, read_review
from services.applications.attempt_history import AttemptConflict
from services.applications.owner_answer_approval import (
    OwnerAnswerApprovalRegistry,
    OwnerAnswerScope,
)
from services.applications.preflight import latest_preflight
from services.answers.question_sensitivity import classify_question


class AnswerResumeInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    request_id: str = Field(min_length=1, max_length=128,
                            pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
    question_id: str = Field(min_length=1, max_length=128)
    question_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    form_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    answer_id: str = Field(min_length=1, max_length=128)
    expected_profile_version: str = Field(min_length=1, max_length=128)


class OwnerAnswerChallengeInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    question_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]{1,80}$")
    question: str = Field(min_length=1, max_length=2000)
    form_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_profile_version: str = Field(min_length=1, max_length=128)
    answer: str = Field(min_length=1, max_length=10_000)


class OwnerAnswerConfirmationInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    challenge_id: str = Field(min_length=32, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    answer: str = Field(min_length=1, max_length=10_000)
    submit: bool = False


def create_application_answer_resume_router(store, operation_mode, mock_origin=None,
                                            output_dir=None):
    router = APIRouter()
    owner_challenges = OwnerAnswerApprovalRegistry()

    def require_fixture():
        if operation_mode != "FIXTURE":
            raise HTTPException(409, {"code": "FIXTURE_OPERATION_DISABLED"})

    def conflict(error):
        raise HTTPException(409, {"code": error.code}) from None

    def require_owner_screen_action(request):
        # This is a same-origin screen-action gate, not an OS-backed identity
        # credential. A different local process under the same user can spoof
        # browser headers, so the local single-user guarantee is necessarily
        # limited to refusing requests without this screen context.
        expected_origin = f"{request.url.scheme}://{request.url.netloc}"
        if (request.headers.get("origin") != expected_origin
                or request.headers.get("sec-fetch-site") != "same-origin"
                or request.headers.get("x-mjobs-owner-screen-action") != "confirm-held-answer"):
            raise HTTPException(403, {"code": "OWNER_SCREEN_ACTION_REQUIRED"})

    def current_owner_scope(profile_id, application_id, question_id):
        application = store.application(application_id)
        if application.get("profile_id") != profile_id:
            raise NoResultFound("APPLICATION_NOT_FOUND")
        if application.get("target") != "MOCK":
            raise AttemptConflict("APPLICATION_RUN_TARGET_UNSUPPORTED")
        profile = store.profile(profile_id)
        preflight = latest_preflight(store, application_id)
        if (not preflight or preflight.get("is_current") is not True
                or not isinstance(preflight.get("metadata_fingerprint"), str)):
            raise AttemptConflict("APPLICATION_ANSWER_REVIEW_STALE")
        rows = [row for row in preflight.get("missing", [])
                if isinstance(row, dict) and row.get("question_id") == question_id]
        if len(rows) != 1:
            raise AttemptConflict("OWNER_APPROVAL_QUESTION_NOT_HELD")
        question = rows[0].get("question")
        preferences = profile.get("preferences") if isinstance(profile, dict) else None
        reviewed = (preferences.get("reviewed_ordinary_questions", [])
                    if isinstance(preferences, dict) else [])
        if (not isinstance(question, str)
                or classify_question(question, reviewed) not in {"SENSITIVE", "UNKNOWN"}):
            raise AttemptConflict("OWNER_APPROVAL_QUESTION_NOT_HELD")
        with store.engine.connect() as connection:
            route_row = connection.execute(select(m.routes).where(
                m.routes.c.id == application.get("route_id"),
            )).mappings().one_or_none()
        if route_row is None:
            raise AttemptConflict("APPLICATION_ANSWER_REVIEW_STALE")
        return OwnerAnswerScope(
            profile_id=profile_id,
            application_id=application_id,
            route_id=application["route_id"],
            profile_version=profile["version"],
            form_fingerprint=preflight["metadata_fingerprint"],
            question_id=question_id,
            question=question,
        )

    @router.get(
        "/profiles/{profile_id}/applications/{application_id}"
        "/answer-review-resumes/questions/{question_id}",
    )
    def answer_review(profile_id: str, application_id: str, question_id: str):
        require_fixture()
        try:
            return read_review(store, profile_id, application_id, question_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        except AttemptConflict as error:
            conflict(error)

    @router.post(
        "/profiles/{profile_id}/applications/{application_id}/answer-review-resumes",
        status_code=202,
    )
    def answer_resume(profile_id: str, application_id: str, value: AnswerResumeInput):
        require_fixture()
        try:
            return admit_resume(store, profile_id, application_id, value.model_dump())
        except NoResultFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        except AttemptConflict as error:
            conflict(error)

    @router.get(
        "/profiles/{profile_id}/applications/{application_id}"
        "/answer-review-resumes/{request_id}",
        responses={
            202: {"description": "Resume request is pending; the receipt body is returned."},
        },
    )
    def answer_resume_read(
        profile_id: str, application_id: str, request_id: str, response: Response,
    ):
        require_fixture()
        try:
            result, receipt = read_resume(
                store, profile_id, application_id, request_id,
            )
            if result is None:
                response.status_code = 202
                return receipt
            return result
        except NoResultFound:
            raise HTTPException(404, {"code": "APPLICATION_RUN_NOT_FOUND"}) from None
        except AttemptConflict as error:
            conflict(error)

    @router.post(
        "/profiles/{profile_id}/applications/{application_id}/owner-answer-challenges",
        status_code=201,
    )
    def owner_answer_challenge(profile_id: str, application_id: str,
                               value: OwnerAnswerChallengeInput, request: Request):
        require_fixture()
        require_owner_screen_action(request)
        try:
            scope = current_owner_scope(profile_id, application_id, value.question_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        except AttemptConflict as error:
            conflict(error)
        if (scope.question != value.question
                or scope.form_fingerprint != value.form_fingerprint
                or scope.profile_version != value.expected_profile_version):
            raise HTTPException(409, {"code": "OWNER_APPROVAL_SCOPE_CHANGED"})
        challenge_id = owner_challenges.issue(scope, value.answer)
        return {"challenge_id": challenge_id, "expires_in_seconds": 120}

    @router.post(
        "/profiles/{profile_id}/applications/{application_id}/owner-answer-approvals",
        status_code=200,
    )
    def owner_answer_confirm(profile_id: str, application_id: str,
                             value: OwnerAnswerConfirmationInput, request: Request):
        require_fixture()
        require_owner_screen_action(request)
        challenge_scope = owner_challenges.scope(value.challenge_id)
        if challenge_scope is None:
            raise HTTPException(409, {"code": "OWNER_APPROVAL_USED_OR_EXPIRED"})
        try:
            current = current_owner_scope(
                profile_id, application_id, challenge_scope.question_id,
            )
        except (NoResultFound, AttemptConflict):
            current = None
        approval = owner_challenges.consume(value.challenge_id, current, value.answer)
        if approval is None:
            raise HTTPException(409, {"code": "OWNER_APPROVAL_VOID_OR_USED"})
        if mock_origin is None or output_dir is None:
            raise HTTPException(409, {"code": "OWNER_APPROVAL_EXECUTION_UNAVAILABLE"})
        from services.applications.mock_adapter import apply_mock
        result = apply_mock(
            store, application_id, mock_origin, output_dir,
            submit=value.submit,
            request_id="owner-" + value.challenge_id[:48],
            owner_approval=approval,
        )
        return {"application_id": application_id, "state": result.get("state"),
                "route_id": approval.scope.route_id,
                "question_id": approval.scope.question_id,
                "form_fingerprint": approval.scope.form_fingerprint,
                "external_submission_enabled": False}

    return router
