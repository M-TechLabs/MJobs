"""Shared same-origin owner-screen action gate for local mutations.

The headers are a browser screen-context check, not an OS-backed identity
proof. Another process running under the same Windows account can still forge
them. Only the interactive owner UI may request these actions.
"""
from __future__ import annotations

from fastapi import HTTPException, Request


def require_owner_screen_action(request: Request, action: str) -> None:
    expected_origin = f"{request.url.scheme}://{request.url.netloc}"
    if (request.headers.getlist("x-mjobs-actor")
            or request.headers.getlist("origin") != [expected_origin]
            or request.headers.getlist("sec-fetch-site") != ["same-origin"]
            or request.headers.getlist("x-mjobs-owner-screen-action") != [action]):
        raise HTTPException(403, {"code": "OWNER_SCREEN_ACTION_REQUIRED"})
