"""Explicit, read-only Gmail verification assistant endpoints."""
from __future__ import annotations

import ipaddress
import logging
import os
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.exc import NoResultFound
from starlette.exceptions import HTTPException as StarletteHTTPException

from services.credentials.vault import CredentialCipher, CredentialConfigurationError
from services.mailbox.gmail_verification import (
    GmailMailboxError, GmailReadonlyMailbox, revoke_gmail_refresh_token,
)


_CIPHER_PROVIDER = "gmail-readonly-mailbox"
_LOG = logging.getLogger(__name__)


class GmailCredentialInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    refresh_token: SecretStr = Field(min_length=1, max_length=4096)


def _configuration() -> tuple[str, str] | None:
    client_id = os.environ.get("MJOBS_GMAIL_OAUTH_CLIENT_ID", "")
    client_secret = os.environ.get("MJOBS_GMAIL_OAUTH_CLIENT_SECRET", "")
    if not 1 <= len(client_id) <= 512 or not 1 <= len(client_secret) <= 4096:
        return None
    return client_id, client_secret


def _cipher() -> CredentialCipher:
    try:
        return CredentialCipher.from_environment()
    except CredentialConfigurationError:
        raise HTTPException(503, {"code": "GMAIL_CREDENTIAL_STORE_UNAVAILABLE"}) from None


class _PrivateErrorRoute(APIRoute):
    """Replace unexpected failures so their text cannot reach server tracebacks.

    These routes hold mailbox tokens and the OAuth client secret. The app's
    catch-all handler hides a response body, but the server still logs the
    original exception. BaseException is excluded so cancellation propagates.
    """

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private_handler(request):
            try:
                return await handler(request)
            except (StarletteHTTPException, RequestValidationError):
                raise
            except Exception as error:  # noqa: BLE001 - deliberate privacy boundary
                # Operators need a signal. Log the class only, never its text.
                _LOG.warning("GMAIL_ROUTE_FAILED type=%s", type(error).__name__)
                raise HTTPException(503, {"code": "GMAIL_CREDENTIAL_STORE_UNAVAILABLE"}) from None

        return private_handler


def _domain(value: str) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 1024 or any(
        ord(character) < 33 or ord(character) >= 127 for character in value
    ):
        return None
    try:
        parsed = urlsplit(value if "://" in value else "//" + value)
        host = parsed.hostname
        if not host or parsed.username is not None or parsed.password is not None:
            return None
        host = host.encode("idna").decode("ascii").casefold().rstrip(".")
        try:
            ipaddress.ip_address(host)
            return None
        except ValueError:
            pass
        if "." not in host or any(not label for label in host.split(".")):
            return None
        return host
    except (UnicodeError, ValueError):
        return None


def create_gmail_verification_router(store, *, client_factory=None) -> APIRouter:
    router = APIRouter(route_class=_PrivateErrorRoute)
    if client_factory is None:
        import httpx
        client_factory = httpx.Client

    @router.get("/profiles/{profile_id}/gmail-verification")
    def gmail_status(profile_id: str):
        try:
            result = store.gmail_credential(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "GMAIL_PROFILE_NOT_FOUND"}) from None
        result["client_configured"] = _configuration() is not None
        return result

    @router.put("/profiles/{profile_id}/gmail-verification")
    def save_gmail_credential(profile_id: str, value: GmailCredentialInput):
        if _configuration() is None:
            raise HTTPException(503, {"code": "GMAIL_OAUTH_CLIENT_NOT_CONFIGURED"})
        cipher = _cipher()
        try:
            encrypted = cipher.encrypt(
                profile_id, _CIPHER_PROVIDER, value.refresh_token.get_secret_value(),
            )
            return {"provider": "gmail", **store.save_gmail_refresh_token(profile_id, encrypted)}
        except NoResultFound:
            raise HTTPException(404, {"code": "GMAIL_PROFILE_NOT_FOUND"}) from None
        except CredentialConfigurationError as error:
            raise HTTPException(422, {"code": error.code}) from None
        except ValueError:
            raise HTTPException(422, {"code": "GMAIL_CREDENTIAL_INVALID"}) from None

    @router.delete("/profiles/{profile_id}/gmail-verification")
    def delete_gmail_credential(profile_id: str):
        try:
            encrypted = store.encrypted_gmail_refresh_token(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "GMAIL_PROFILE_NOT_FOUND"}) from None
        if encrypted is None:
            raise HTTPException(404, {"code": "GMAIL_CREDENTIAL_NOT_FOUND"})

        revocation_status = "NOT_CONFIRMED"
        try:
            # Disconnect removes local ciphertext even when the key has changed or
            # is unavailable. Do not translate this best-effort decrypt into HTTP 503.
            refresh_token = CredentialCipher.from_environment().decrypt(
                profile_id, _CIPHER_PROVIDER, encrypted,
            )
            if _configuration() is not None:
                revocation_status = (
                    "REVOKED" if revoke_gmail_refresh_token(refresh_token, client_factory)
                    else "NOT_CONFIRMED"
                )
        except CredentialConfigurationError:
            # Deletion must remain available even if the encryption key is unavailable.
            pass
        try:
            store.delete_gmail_refresh_token(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "GMAIL_PROFILE_NOT_FOUND"}) from None
        return {"profile_id": profile_id, "provider": "gmail", "configured": False,
                "revocation_status": revocation_status}

    @router.post("/profiles/{profile_id}/applications/{application_id}/gmail-verification/scan")
    def scan_gmail(profile_id: str, application_id: str):
        configuration = _configuration()
        if configuration is None:
            raise HTTPException(503, {"code": "GMAIL_OAUTH_CLIENT_NOT_CONFIGURED"})
        try:
            company_domains = [domain for value in store.application_company_domains(
                profile_id, application_id) if (domain := _domain(value))]
            encrypted = store.encrypted_gmail_refresh_token(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "GMAIL_PROFILE_OR_APPLICATION_NOT_FOUND"}) from None
        if encrypted is None:
            raise HTTPException(404, {"code": "GMAIL_CREDENTIAL_NOT_FOUND"})
        try:
            refresh_token = _cipher().decrypt(profile_id, _CIPHER_PROVIDER, encrypted)
        except CredentialConfigurationError:
            raise HTTPException(503, {"code": "GMAIL_CREDENTIAL_STORE_UNAVAILABLE"}) from None

        client_id, client_secret = configuration
        try:
            result = GmailReadonlyMailbox(
                client_id=client_id,
                client_secret=client_secret,
                refresh_token=refresh_token,
                company_domains=company_domains,
                client_factory=client_factory,
            ).scan()
        except GmailMailboxError as error:
            status_code = {
                "GMAIL_CREDENTIAL_REJECTED": 401,
                "GMAIL_SCOPE_NOT_READ_ONLY": 403,
                "GMAIL_REQUEST_TIMEOUT": 504,
            }.get(error.code, 502)
            raise HTTPException(status_code, {"code": error.code}) from None

        try:
            store.record_gmail_verification_scan(
                profile_id, application_id, result["headers_scanned"],
                len(result["candidates"]),
            )
        except NoResultFound:
            # Ownership can change between the preflight and audit. Suppress results.
            raise HTTPException(404, {"code": "GMAIL_PROFILE_OR_APPLICATION_NOT_FOUND"}) from None
        return {"profile_id": profile_id, "application_id": application_id,
                "provider": "gmail", **result}

    return router


__all__ = ["create_gmail_verification_router"]
