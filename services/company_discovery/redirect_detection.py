"""Review-only ATS detection from a denied cross-origin redirect target."""
from __future__ import annotations

from services.ats_detection.detector import detect_ats


def blocked_redirect_detection(client, visible_url: str):
    """Return review evidence when a blocked redirect names a canonical public ATS URL.

    The denied destination is never fetched. Only structural detection evidence
    and the already-validated unverified tenant hint are returned; raw redirect
    Location values, query strings, fragments and response bodies are omitted.
    """
    details = (client.blocked_redirect()
               if callable(getattr(client, "blocked_redirect", None)) else None)
    if not isinstance(details, dict) or details.get("duplicate_location") is True:
        return None
    from services.dedupe.route_redirects import blocked_ats_hint_from_redirect
    hint = blocked_ats_hint_from_redirect(details.get("location"), details.get("target"))
    if not isinstance(hint, dict) or not hint.get("candidate_url"):
        return None
    try:
        detected = detect_ats(str(visible_url), "", redirect_chain=[hint["candidate_url"]])
    except (ValueError, RecursionError):
        return None
    if detected.status != "MATCH" or detected.provider != hint["provider"]:
        return None
    return {
        "status": detected.status,
        "provider": detected.provider,
        "confidence": detected.confidence,
        "evidence": list(detected.evidence),
        "candidates": [
            {"provider": item.provider, "confidence": item.confidence,
             "evidence": list(item.evidence)}
            for item in detected.candidates
        ],
        "visible_careers_url": str(visible_url),
        "application_supported": detected.application_supported,
        "redirect_detection": {
            "provider": hint["provider"],
            "tenant": hint["tenant"],
            "verified": False,
            "destination_fetched": False,
        },
    }
