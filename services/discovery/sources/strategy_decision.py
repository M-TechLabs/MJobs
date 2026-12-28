"""MJ-REQ-018 source collection strategy precedence and browser fallback decisions.

This module is a pure, fail-closed decision boundary. It performs no network,
database, browser, or filesystem I/O. Callers supply observed source candidates
and, optionally, the result of the trusted browser-origin configuration check.

The documented ladder is:

1. documented official API
2. documented public feed
3. RSS / Atom
4. public structured JSON endpoint
5. structured HTML
6. browser rendering
7. accessibility / DOM interpretation
8. OCR only if truly necessary

A clean structured endpoint (rungs 1-5) always wins over a browser or
accessibility fallback. Browser fallback is selected only when no structured
candidate exists and a trusted same-origin browser configuration explicitly
allows it; otherwise the decision fails closed.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping

from services.discovery.sources.contract import (
    REQUIREMENT_COLLECTION_PRECEDENCE,
    CollectionStrategy,
    collection_precedence_order,
)
from services.discovery.sources.errors import SourceError

_STRATEGY_ALIASES = {
    "RSS": CollectionStrategy.FEED,
    "FEED": CollectionStrategy.FEED,
}
_ALLOWED_TIERS = {
    CollectionStrategy.API: ("DOCUMENTED_OFFICIAL_API",),
    CollectionStrategy.FEED: ("RSS_ATOM", "DOCUMENTED_PUBLIC_FEED"),
    CollectionStrategy.PUBLIC_JSON: (
        "PUBLIC_STRUCTURED_JSON", "DOCUMENTED_PUBLIC_FEED",
    ),
    CollectionStrategy.PUBLIC_HTML: ("STRUCTURED_HTML",),
    CollectionStrategy.BROWSER: ("BROWSER_RENDERING",),
    CollectionStrategy.ACCESSIBILITY: ("ACCESSIBILITY_DOM",),
}
_DOCUMENTED_TIERS = frozenset({
    "DOCUMENTED_OFFICIAL_API", "DOCUMENTED_PUBLIC_FEED",
})
_DEFAULT_TIER = {
    CollectionStrategy.API: "DOCUMENTED_OFFICIAL_API",
    CollectionStrategy.FEED: "RSS_ATOM",
    CollectionStrategy.PUBLIC_JSON: "PUBLIC_STRUCTURED_JSON",
    CollectionStrategy.PUBLIC_HTML: "STRUCTURED_HTML",
    CollectionStrategy.BROWSER: "BROWSER_RENDERING",
    CollectionStrategy.ACCESSIBILITY: "ACCESSIBILITY_DOM",
}
_STRUCTURED_MAX_ORDER = collection_precedence_order("STRUCTURED_HTML")
_BROWSER_ORDER = collection_precedence_order("BROWSER_RENDERING")
_CANDIDATE_KEYS = frozenset({
    "strategy", "precedence_tier", "precedence_order", "documented",
})
_FALLBACK_REASONS = frozenset({
    "BROWSER_ORIGIN_CONFIGURED",
    "BROWSER_ORIGIN_UNCONFIGURED",
    "BROWSER_ORIGIN_AMBIGUOUS",
    "BROWSER_ORIGIN_INVALID",
    "BROWSER_CONFIGURATION_INVALID",
    "BROWSER_FALLBACK_UNAVAILABLE",
})
_CONFIG_BYTES = 8192
_MAX_TENANTS = 20
_TENANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z", re.ASCII)
_SAVED_SOURCE_STRATEGIES = {
    "API": CollectionStrategy.API.value,
    "PUBLIC_API": CollectionStrategy.API.value,
    "FEED": CollectionStrategy.FEED.value,
    "RSS": CollectionStrategy.FEED.value,
    "PUBLIC_JSON": CollectionStrategy.PUBLIC_JSON.value,
    "STRUCTURED_JSON": CollectionStrategy.PUBLIC_JSON.value,
    "PUBLIC_HTML": CollectionStrategy.PUBLIC_HTML.value,
    "HTML": CollectionStrategy.PUBLIC_HTML.value,
    "SEARCH_PAGE": CollectionStrategy.PUBLIC_HTML.value,
    "BROWSER": CollectionStrategy.BROWSER.value,
    "ACCESSIBILITY": CollectionStrategy.ACCESSIBILITY.value,
}
_NON_AUTOMATIC_SOURCE_STRATEGIES = frozenset({
    "UNKNOWN", "FIXTURE", "MANUAL", "ASSISTED", "DISABLED",
})


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("SOURCE_STRATEGY_DUPLICATE_KEY")
        result[key] = value
    return result


def _invalid(candidate) -> bool:
    return not isinstance(candidate, Mapping)


def _normalize_strategy(value) -> CollectionStrategy | None:
    if isinstance(value, CollectionStrategy):
        return value if value in _ALLOWED_TIERS else None
    if not isinstance(value, str):
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    token = value.strip().upper()
    strategy = _STRATEGY_ALIASES.get(token)
    if strategy is None:
        try:
            strategy = CollectionStrategy(token)
        except ValueError:
            raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID") from None
    return strategy if strategy in _ALLOWED_TIERS else None


def default_strategy_precedence_order(strategy) -> int:
    """Return the base ladder order for one implemented automatic strategy."""
    normalized = _normalize_strategy(strategy)
    if normalized is None:
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    order = collection_precedence_order(_DEFAULT_TIER[normalized])
    if order is None:
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    return order


def normalize_strategy_candidate(candidate) -> dict | None:
    """Validate one observed candidate, returning None for non-automatic strategies."""
    if _invalid(candidate) or any(key not in _CANDIDATE_KEYS for key in candidate):
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    strategy = _normalize_strategy(candidate.get("strategy"))
    if strategy is None:
        return None
    documented = candidate.get("documented", False)
    if type(documented) is not bool:
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    tier = candidate.get("precedence_tier")
    order = candidate.get("precedence_order")
    if tier is None:
        tier = _DEFAULT_TIER[strategy]
        if order is not None:
            expected = collection_precedence_order(tier)
            if type(order) is not int or order != expected:
                raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    else:
        if not isinstance(tier, str) or tier not in _ALLOWED_TIERS[strategy]:
            raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
        expected = collection_precedence_order(tier)
        if order is not None and (type(order) is not int or order != expected):
            raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    if tier == "DOCUMENTED_PUBLIC_FEED" and documented is not True:
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    if documented and tier not in _DOCUMENTED_TIERS:
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    expected_order = collection_precedence_order(tier)
    if (expected_order is None
            or tier not in REQUIREMENT_COLLECTION_PRECEDENCE):
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    return {
        "strategy": strategy.value,
        "precedence_tier": tier,
        "precedence_order": expected_order,
        "documented": documented,
    }


def feed_strategy_candidate(feed, fallback_order=None) -> dict:
    """Build one validated candidate from an admitted employer feed record."""
    if not isinstance(feed, Mapping):
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    alias = feed.get("strategy")
    documented = False
    verification = None
    if "declaration" in feed:
        declaration = feed["declaration"]
        if not isinstance(declaration, Mapping):
            raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
        verified = declaration.get("endpoint_documentation_verified", False)
        if type(verified) is not bool:
            raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
        documented = verified
        if "verification" in declaration:
            verification = declaration["verification"]
            if not isinstance(verification, Mapping):
                raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    candidate = {"strategy": alias, "documented": documented}
    if documented and verification is None:
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    if verification is not None:
        tier = verification.get("precedence_tier")
        order = verification.get("precedence_order")
        if not isinstance(tier, str) or type(order) is not int:
            raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
        candidate["precedence_tier"] = tier
        candidate["precedence_order"] = order
    elif fallback_order is not None:
        if type(fallback_order) is not int or not 1 <= fallback_order <= len(
                REQUIREMENT_COLLECTION_PRECEDENCE):
            raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
        tier = REQUIREMENT_COLLECTION_PRECEDENCE[fallback_order - 1]
        candidate["precedence_tier"] = tier
        candidate["precedence_order"] = fallback_order
    normalized = normalize_strategy_candidate(candidate)
    if normalized is None:
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    return normalized


def _browser_origin(value):
    """Match the browser adapter's trusted HTTP(S) origin boundary."""
    from services.discovery.sources.browser import _origin as browser_origin

    return browser_origin(value)


def configured_browser_fallback(origin, *, environ=None) -> dict:
    """Return the trusted browser tenant for one exact origin, or fail closed.

    Mirrors ``MJOBS_BROWSER_COLLECTION_ORIGINS`` validation used by the browser
    adapter without constructing a browser or exposing configured values on
    malformed input. Only one exact canonical origin match is admissible.
    """
    requested = None
    try:
        requested = _browser_origin(origin)
    except (SourceError, TypeError, ValueError):
        return {
            "available": False,
            "tenant": None,
            "origin": None,
            "reason": "BROWSER_ORIGIN_INVALID",
        }
    env = os.environ if environ is None else environ
    try:
        raw = env.get("MJOBS_BROWSER_COLLECTION_ORIGINS", "")
    except (AttributeError, TypeError, ValueError):
        raw = ""
    if not isinstance(raw, str):
        return {
            "available": False,
            "tenant": None,
            "origin": requested,
            "reason": "BROWSER_CONFIGURATION_INVALID",
        }
    if not raw:
        return {
            "available": False,
            "tenant": None,
            "origin": requested,
            "reason": "BROWSER_ORIGIN_UNCONFIGURED",
        }
    if len(raw.encode("utf-8", errors="replace")) > _CONFIG_BYTES:
        return {
            "available": False,
            "tenant": None,
            "origin": requested,
            "reason": "BROWSER_CONFIGURATION_INVALID",
        }
    try:
        configured = json.loads(raw, object_pairs_hook=_unique_json_object)
    except (TypeError, ValueError, RecursionError):
        configured = None
    if (not isinstance(configured, dict) or not configured
            or len(configured) > _MAX_TENANTS):
        return {
            "available": False,
            "tenant": None,
            "origin": requested,
            "reason": "BROWSER_CONFIGURATION_INVALID",
        }
    matches = []
    valid = True
    for tenant, value in configured.items():
        if (not isinstance(tenant, str) or not _TENANT.fullmatch(tenant)
                or tenant != tenant.casefold()):
            valid = False
            break
        try:
            configured_origin = _browser_origin(value)
        except (SourceError, TypeError, ValueError):
            valid = False
            break
        if configured_origin == requested:
            matches.append(tenant)
    if not valid:
        return {
            "available": False,
            "tenant": None,
            "origin": requested,
            "reason": "BROWSER_CONFIGURATION_INVALID",
        }
    if len(matches) > 1:
        return {
            "available": False,
            "tenant": None,
            "origin": requested,
            "reason": "BROWSER_ORIGIN_AMBIGUOUS",
        }
    if not matches:
        return {
            "available": False,
            "tenant": None,
            "origin": requested,
            "reason": "BROWSER_ORIGIN_UNCONFIGURED",
        }
    return {
        "available": True,
        "tenant": matches[0],
        "origin": requested,
        "reason": "BROWSER_ORIGIN_CONFIGURED",
    }


def _normalize_fallback(value) -> dict:
    unavailable = {
        "available": False,
        "tenant": None,
        "origin": None,
        "reason": "BROWSER_FALLBACK_UNAVAILABLE",
    }
    if value is None:
        return {**unavailable, "reason": "BROWSER_ORIGIN_UNCONFIGURED"}
    if not isinstance(value, Mapping):
        return {**unavailable, "reason": "BROWSER_FALLBACK_UNAVAILABLE"}
    available = value.get("available")
    if type(available) is not bool:
        return {**unavailable, "reason": "BROWSER_FALLBACK_UNAVAILABLE"}
    reason = value.get("reason")
    if not isinstance(reason, str) or reason not in _FALLBACK_REASONS:
        return {**unavailable, "reason": "BROWSER_FALLBACK_UNAVAILABLE"}
    if not available:
        if reason == "BROWSER_ORIGIN_CONFIGURED":
            reason = "BROWSER_FALLBACK_UNAVAILABLE"
        return {
            "available": False,
            "tenant": None,
            "origin": None,
            "reason": reason,
        }
    if reason != "BROWSER_ORIGIN_CONFIGURED":
        return {
            "available": False,
            "tenant": None,
            "origin": None,
            "reason": reason,
        }
    tenant = value.get("tenant")
    if (not isinstance(tenant, str) or not _TENANT.fullmatch(tenant)
            or tenant != tenant.casefold()):
        return {**unavailable, "reason": "BROWSER_FALLBACK_UNAVAILABLE"}
    origin = value.get("origin")
    if origin is None:
        return {**unavailable, "reason": "BROWSER_FALLBACK_UNAVAILABLE"}
    try:
        origin = _browser_origin(origin)
    except (SourceError, TypeError, ValueError):
        return {**unavailable, "reason": "BROWSER_FALLBACK_UNAVAILABLE"}
    return {
        "available": True,
        "tenant": tenant,
        "origin": origin,
        "reason": "BROWSER_ORIGIN_CONFIGURED",
    }


def _candidate_payload(candidate) -> dict:
    return {
        key: candidate[key]
        for key in ("strategy", "precedence_tier", "precedence_order", "documented")
    }


def _is_documented_official_api(selected) -> bool:
    return bool(
        selected is not None
        and selected["strategy"] == CollectionStrategy.API.value
        and selected["precedence_tier"] == "DOCUMENTED_OFFICIAL_API"
        and selected["precedence_order"] == 1
    )


def _is_verified_previous_selected(selected_from, selected) -> bool:
    if selected_from != "CANDIDATE" or selected is None:
        return False
    return bool(
        selected["documented"] is True
        or (
            selected["strategy"] == CollectionStrategy.API.value
            and selected["precedence_tier"] == "DOCUMENTED_OFFICIAL_API"
        )
    )


def _previous_decision_route(previous_decision):
    if (not isinstance(previous_decision, Mapping)
            or type(previous_decision.get("version")) is not int
            or previous_decision.get("version") != 1):
        raise ValueError("SOURCE_STRATEGY_DECISION_INVALID")
    if any(
        key not in previous_decision
        for key in ("selected", "selected_from", "selected_index")
    ):
        raise ValueError("SOURCE_STRATEGY_DECISION_INVALID")
    selected_raw = previous_decision.get("selected")
    if selected_raw is None:
        selected = None
    else:
        selected = normalize_strategy_candidate(selected_raw)
        if selected is None:
            raise ValueError("SOURCE_STRATEGY_DECISION_INVALID")
    selected_from = previous_decision.get("selected_from")
    selected_index = previous_decision.get("selected_index")
    if selected is None:
        if selected_from is not None or selected_index is not None:
            raise ValueError("SOURCE_STRATEGY_DECISION_INVALID")
    elif selected_from == "CANDIDATE":
        if type(selected_index) is not int or selected_index < 0:
            raise ValueError("SOURCE_STRATEGY_DECISION_INVALID")
    elif selected_from == "BROWSER_FALLBACK":
        if (selected_index is not None
                or selected["strategy"] != CollectionStrategy.BROWSER.value):
            raise ValueError("SOURCE_STRATEGY_DECISION_INVALID")
    else:
        raise ValueError("SOURCE_STRATEGY_DECISION_INVALID")
    expected_fields = {
        "strategy": selected["strategy"] if selected else None,
        "precedence_tier": selected["precedence_tier"] if selected else None,
        "precedence_order": selected["precedence_order"] if selected else None,
        "documented": bool(selected and selected["documented"]),
    }
    for key, expected in expected_fields.items():
        if key in previous_decision and previous_decision[key] != expected:
            raise ValueError("SOURCE_STRATEGY_DECISION_INVALID")
    browser_fallback = previous_decision.get("browser_fallback")
    if browser_fallback is not None and not isinstance(browser_fallback, Mapping):
        raise ValueError("SOURCE_STRATEGY_DECISION_INVALID")
    if browser_fallback is not None:
        for key in ("selected", "eligible"):
            if key in browser_fallback and type(browser_fallback[key]) is not bool:
                raise ValueError("SOURCE_STRATEGY_DECISION_INVALID")
    previous_fallback_metadata = bool(
        (
            isinstance(browser_fallback, Mapping)
            and (
                browser_fallback.get("selected") is True
                or browser_fallback.get("eligible") is True
            )
        )
        or (
            selected is not None
            and (
                selected_from == "BROWSER_FALLBACK"
                or selected["strategy"] in {
                    CollectionStrategy.BROWSER.value,
                    CollectionStrategy.ACCESSIBILITY.value,
                }
            )
        )
    )
    return selected, selected_from, selected_index, previous_fallback_metadata


def _decide_normalized(normalized, fallback, *, ignored_count) -> dict:
    structured = [
        candidate for candidate in normalized
        if candidate["precedence_order"] <= _STRUCTURED_MAX_ORDER
    ]
    selected = None
    selected_from = None
    if structured:
        selected = min(
            structured,
            key=lambda candidate: (candidate["precedence_order"], candidate["_index"]),
        )
        selected_from = "CANDIDATE"
        fallback_result = {
            "configured": fallback["available"],
            "eligible": False,
            "selected": False,
            "reason": "STRUCTURED_ENDPOINT_PRESENT",
        }
    else:
        ordered = sorted(
            normalized,
            key=lambda candidate: (candidate["precedence_order"], candidate["_index"]),
        )
        best_candidate = ordered[0] if ordered else None
        if fallback["available"] and (
                best_candidate is None
                or _BROWSER_ORDER < best_candidate["precedence_order"]):
            selected = {
                "strategy": CollectionStrategy.BROWSER.value,
                "precedence_tier": "BROWSER_RENDERING",
                "precedence_order": _BROWSER_ORDER,
                "documented": False,
                "_index": None,
            }
            selected_from = "BROWSER_FALLBACK"
            fallback_result = {
                "configured": True,
                "eligible": True,
                "selected": True,
                "reason": "BROWSER_FALLBACK_SELECTED",
            }
        elif best_candidate is not None:
            selected = best_candidate
            selected_from = "CANDIDATE"
            is_browser = selected["strategy"] == CollectionStrategy.BROWSER.value
            fallback_result = {
                "configured": fallback["available"],
                "eligible": is_browser,
                "selected": is_browser,
                "reason": ("EXPLICIT_BROWSER_CANDIDATE" if is_browser
                           else "EXPLICIT_LOWER_TIER_CANDIDATE"),
            }
        else:
            fallback_result = {
                "configured": False,
                "eligible": False,
                "selected": False,
                "reason": fallback["reason"],
            }
    selected_payload = (
        _candidate_payload(selected) if selected is not None else None
    )
    return {
        "version": 1,
        "selected": selected_payload,
        "selected_index": (selected["_index"] if selected is not None
                           and selected_from == "CANDIDATE" else None),
        "selected_from": selected_from,
        "strategy": selected_payload["strategy"] if selected_payload else None,
        "precedence_tier": (selected_payload["precedence_tier"]
                            if selected_payload else None),
        "precedence_order": (selected_payload["precedence_order"]
                             if selected_payload else None),
        "documented": bool(selected_payload and selected_payload["documented"]),
        "structured_endpoint_present": bool(structured),
        "browser_fallback": fallback_result,
        "candidate_count": len(normalized),
        "ignored_candidate_count": ignored_count,
    }


def decide_source_collection(candidates: Iterable = (), *, browser_fallback=None) -> dict:
    """Choose the preferred strategy using the MJ-REQ-018 precedence ladder.

    ``candidates`` are observed endpoint candidates accepted by
    ``normalize_strategy_candidate``. ``browser_fallback`` is the result of
    ``configured_browser_fallback`` (or an equivalently shaped trusted value).
    The decision never selects a browser or accessibility strategy above a
    clean structured endpoint, and never selects any strategy when no clean
    structured endpoint or explicitly configured fallback exists.
    """
    if isinstance(candidates, (str, bytes)) or candidates is None:
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    try:
        supplied = list(candidates)
    except TypeError:
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID") from None
    normalized = []
    ignored = 0
    for index, raw in enumerate(supplied):
        candidate = normalize_strategy_candidate(raw)
        if candidate is None:
            ignored += 1
            continue
        normalized.append({**candidate, "_index": index})
    fallback = _normalize_fallback(browser_fallback)
    return _decide_normalized(normalized, fallback, ignored_count=ignored)


_SOURCE_IDENTITY_FIELDS = (
    "company_id", "provider", "tenant", "endpoint", "career_url",
    "collection_strategy", "collector_source_id",
)


def saved_decision_from_source_metadata(
    source_metadata, *, confirmed_source=None,
) -> dict | None:
    """Recover a bounded version-1 decision from persisted source metadata.

    Reads only the existing ``collection_strategy`` metadata used by source
    rows and request/monitoring snapshots. Non-automatic or unset strategies
    return ``None``; malformed metadata fails closed. When a confirmed live
    source is supplied, persisted identity fields must agree with it or the
    outdated metadata is rejected without being associated with that source.
    """
    if not isinstance(source_metadata, Mapping):
        raise ValueError("SOURCE_STRATEGY_SNAPSHOT_INVALID")
    if confirmed_source is not None:
        if not isinstance(confirmed_source, Mapping):
            raise ValueError("SOURCE_STRATEGY_SNAPSHOT_INVALID")
        if ("company_id" not in source_metadata
                or "company_id" not in confirmed_source):
            return None
        for key in _SOURCE_IDENTITY_FIELDS:
            if (key in source_metadata and key in confirmed_source
                    and source_metadata[key] != confirmed_source[key]):
                return None
        raw = confirmed_source.get("collection_strategy")
    else:
        raw = source_metadata.get("collection_strategy")
    if raw is None:
        raw = source_metadata.get("collection_strategy")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("SOURCE_STRATEGY_SNAPSHOT_INVALID")
    token = raw.strip().upper()
    if not token or token in _NON_AUTOMATIC_SOURCE_STRATEGIES:
        return None
    strategy = _SAVED_SOURCE_STRATEGIES.get(token)
    if strategy is None:
        raise ValueError("SOURCE_STRATEGY_SNAPSHOT_INVALID")
    candidate = {"strategy": strategy}
    if strategy == CollectionStrategy.API.value:
        candidate["documented"] = True
    return decide_source_collection([candidate])


def reconcile_source_collection(
    previous_decision, candidates: Iterable = (), *, browser_fallback=None,
) -> dict:
    """Advance a saved decision with safe fallback-metadata cleanup.

    Malformed candidate alternatives are excluded and reported as unselected
    rather than being selected or allowing a browser fallback. A previously
    verified structured source keeps its selected candidate when it remains at
    the winning precedence tier. When a documented official API becomes
    available and supersedes an earlier fallback selection, obsolete fallback
    selection metadata is cleared from the new decision and reported.
    """
    (
        previous_selected,
        previous_from,
        previous_index,
        previous_fallback_metadata,
    ) = _previous_decision_route(previous_decision)
    if isinstance(candidates, (str, bytes)) or candidates is None:
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID")
    try:
        supplied = list(candidates)
    except TypeError:
        raise ValueError("SOURCE_STRATEGY_CANDIDATE_INVALID") from None
    normalized = []
    malformed_indices = []
    ignored = 0
    for index, raw in enumerate(supplied):
        try:
            candidate = normalize_strategy_candidate(raw)
        except ValueError as failure:
            if str(failure) != "SOURCE_STRATEGY_CANDIDATE_INVALID":
                raise
            malformed_indices.append(index)
            continue
        if candidate is None:
            ignored += 1
            continue
        normalized.append({**candidate, "_index": index})
    fallback = _normalize_fallback(browser_fallback)
    decision = _decide_normalized(
        normalized, fallback, ignored_count=ignored,
    )
    if malformed_indices and not decision["structured_endpoint_present"]:
        configured = decision["browser_fallback"]["configured"]
        decision = {
            **decision,
            "selected": None,
            "selected_index": None,
            "selected_from": None,
            "strategy": None,
            "precedence_tier": None,
            "precedence_order": None,
            "documented": False,
            "browser_fallback": {
                "configured": configured,
                "eligible": False,
                "selected": False,
                "reason": "MALFORMED_CANDIDATE_PRESENT",
            },
        }
    previous_payload = (
        _candidate_payload(previous_selected)
        if previous_selected is not None else None
    )
    previous_verified = _is_verified_previous_selected(
        previous_from, previous_selected,
    )
    routing_preserved = False
    if (previous_verified and previous_payload is not None
            and decision["selected_from"] == "CANDIDATE"
            and decision["selected"] is not None
            and decision["precedence_order"]
                == previous_payload["precedence_order"]):
        matching = [
            candidate for candidate in normalized
            if _candidate_payload(candidate) == previous_payload
        ]
        if matching:
            chosen = next(
                (
                    candidate for candidate in matching
                    if candidate["_index"] == previous_index
                ),
                matching[0],
            )
            decision = {
                **decision,
                "selected": _candidate_payload(chosen),
                "selected_index": chosen["_index"],
                "selected_from": "CANDIDATE",
                "strategy": chosen["strategy"],
                "precedence_tier": chosen["precedence_tier"],
                "precedence_order": chosen["precedence_order"],
                "documented": bool(chosen["documented"]),
                "browser_fallback": {
                    "configured": decision["browser_fallback"]["configured"],
                    "eligible": False,
                    "selected": False,
                    "reason": "STRUCTURED_ENDPOINT_PRESENT",
                },
            }
            routing_preserved = True
    obsolete_cleared = bool(
        previous_fallback_metadata
        and _is_documented_official_api(decision["selected"])
    )
    cleared_fields = []
    if obsolete_cleared:
        if previous_from == "BROWSER_FALLBACK" or (
                previous_selected is not None
                and previous_selected["strategy"] in {
                    CollectionStrategy.BROWSER.value,
                    CollectionStrategy.ACCESSIBILITY.value,
                }):
            cleared_fields.extend([
                "selected", "selected_index", "selected_from", "strategy",
                "precedence_tier", "precedence_order", "documented",
            ])
        previous_fallback = previous_decision.get("browser_fallback")
        if (isinstance(previous_fallback, Mapping)
                and (
                    previous_fallback.get("selected") is True
                    or previous_fallback.get("eligible") is True
                )):
            cleared_fields.extend([
                "browser_fallback.selected",
                "browser_fallback.eligible",
                "browser_fallback.reason",
            ])
    selected_superseded = bool(
        previous_payload is not None
        and decision["selected"] != previous_payload
    )
    return {
        "version": 1,
        "decision": decision,
        "reconciliation": {
            "previous_selected": previous_payload,
            "previous_selected_index": previous_index,
            "previous_selected_from": previous_from,
            "previous_verified": previous_verified,
            "routing_preserved": routing_preserved,
            "previous_selection_superseded": selected_superseded,
            "superseding_selection": (
                decision["selected"] if selected_superseded else None
            ),
            "malformed_candidate_indices": malformed_indices,
            "malformed_candidate_count": len(malformed_indices),
            "malformed_candidates_unselected": bool(malformed_indices),
            "obsolete_fallback_metadata_cleared": obsolete_cleared,
            "cleanup_reason": (
                "DOCUMENTED_OFFICIAL_API_SELECTED" if obsolete_cleared else None
            ),
            "cleared_metadata_fields": cleared_fields,
        },
    }


def browser_fallback_decision(candidates: Iterable = (), *, origin,
                              environ=None) -> dict:
    """Convenience wrapper combining trusted browser configuration and decision."""
    return decide_source_collection(
        candidates,
        browser_fallback=configured_browser_fallback(origin, environ=environ),
    )
