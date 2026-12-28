"""MJ-REQ-018: pure source precedence and browser fallback decision tests.

All origins and candidates are synthetic. No network, database, browser or OCR
runtime is constructed or invoked.
"""
from __future__ import annotations

import json

import pytest

from services.discovery.sources.strategy_decision import (
    browser_fallback_decision,
    configured_browser_fallback,
    decide_source_collection,
    default_strategy_precedence_order,
    feed_strategy_candidate,
    normalize_strategy_candidate,
    reconcile_source_collection,
    saved_decision_from_source_metadata,
)

LOOPBACK = "http://127.0.0.1:8765"
EMPLOYER = "https://employer.example"


def available_fallback():
    return {
        "available": True,
        "tenant": "loopback-employer",
        "origin": LOOPBACK,
        "reason": "BROWSER_ORIGIN_CONFIGURED",
    }


@pytest.mark.parametrize(
    ("strategy", "tier", "order"),
    [
        ("API", "DOCUMENTED_OFFICIAL_API", 1),
        ("FEED", "RSS_ATOM", 3),
        ("RSS", "RSS_ATOM", 3),
        ("PUBLIC_JSON", "PUBLIC_STRUCTURED_JSON", 4),
        ("PUBLIC_HTML", "STRUCTURED_HTML", 5),
        ("BROWSER", "BROWSER_RENDERING", 6),
        ("ACCESSIBILITY", "ACCESSIBILITY_DOM", 7),
    ],
)
def test_automatic_strategy_ladder_orders_and_rss_alias(strategy, tier, order):
    candidate = normalize_strategy_candidate({"strategy": strategy})
    assert candidate == {
        "strategy": ("FEED" if strategy == "RSS" else strategy),
        "precedence_tier": tier,
        "precedence_order": order,
        "documented": False,
    }
    assert default_strategy_precedence_order(strategy) == order


@pytest.mark.parametrize("strategy", ["FEED", "PUBLIC_JSON"])
def test_documented_public_feed_tier_requires_explicit_documented_flag(strategy):
    candidate = normalize_strategy_candidate({
        "strategy": strategy,
        "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
        "precedence_order": 2,
        "documented": True,
    })
    assert candidate == {
        "strategy": strategy,
        "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
        "precedence_order": 2,
        "documented": True,
    }
    with pytest.raises(ValueError, match="^SOURCE_STRATEGY_CANDIDATE_INVALID$"):
        normalize_strategy_candidate({
            "strategy": strategy,
            "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
            "precedence_order": 2,
        })


@pytest.mark.parametrize(
    "candidate",
    [
        None,
        [],
        "PUBLIC_JSON",
        {"strategy": "PUBLIC_JSON", "endpoint": EMPLOYER + "/jobs.json"},
        {"strategy": "INVENTED"},
        {"strategy": "PUBLIC_JSON", "documented": "true"},
        {"strategy": "API", "precedence_tier": "RSS_ATOM"},
        {"strategy": "PUBLIC_JSON", "precedence_order": 3},
        {"strategy": "PUBLIC_JSON", "precedence_order": True},
        {"strategy": "PUBLIC_HTML", "documented": True},
    ],
)
def test_malformed_or_misordered_candidates_fail_closed(candidate):
    with pytest.raises(ValueError, match="^SOURCE_STRATEGY_CANDIDATE_INVALID$"):
        normalize_strategy_candidate(candidate)


def test_non_automatic_strategies_are_ignored_not_selected():
    decision = decide_source_collection([
        {"strategy": "MANUAL"},
        {"strategy": "ASSISTED"},
        {"strategy": "DISABLED"},
    ])
    assert decision["selected"] is None
    assert decision["strategy"] is None
    assert decision["candidate_count"] == 0
    assert decision["ignored_candidate_count"] == 3
    assert decision["browser_fallback"]["selected"] is False
    assert decision["browser_fallback"]["reason"] == "BROWSER_ORIGIN_UNCONFIGURED"
    fallback = decide_source_collection([
        {"strategy": "MANUAL"},
        {"strategy": "ASSISTED"},
        {"strategy": "DISABLED"},
    ], browser_fallback=available_fallback())
    assert fallback["strategy"] == "BROWSER"
    assert fallback["browser_fallback"]["reason"] == "BROWSER_FALLBACK_SELECTED"


@pytest.mark.parametrize(
    ("structured", "expected_strategy", "expected_tier", "expected_order"),
    [
        ({"strategy": "API"}, "API", "DOCUMENTED_OFFICIAL_API", 1),
        ({
            "strategy": "FEED",
            "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
            "precedence_order": 2,
            "documented": True,
        }, "FEED", "DOCUMENTED_PUBLIC_FEED", 2),
        ({"strategy": "RSS"}, "FEED", "RSS_ATOM", 3),
        ({"strategy": "PUBLIC_JSON"}, "PUBLIC_JSON", "PUBLIC_STRUCTURED_JSON", 4),
        ({"strategy": "PUBLIC_HTML"}, "PUBLIC_HTML", "STRUCTURED_HTML", 5),
    ],
)
def test_clean_structured_endpoint_always_bypasses_browser_fallback(
    structured, expected_strategy, expected_tier, expected_order,
):
    decision = decide_source_collection([
        {"strategy": "BROWSER"},
        structured,
        {"strategy": "ACCESSIBILITY"},
    ], browser_fallback=available_fallback())
    assert decision["selected"] == {
        "strategy": expected_strategy,
        "precedence_tier": expected_tier,
        "precedence_order": expected_order,
        "documented": expected_tier == "DOCUMENTED_PUBLIC_FEED",
    }
    assert decision["selected_index"] == 1
    assert decision["selected_from"] == "CANDIDATE"
    assert decision["strategy"] == expected_strategy
    assert decision["precedence_order"] == expected_order
    assert decision["structured_endpoint_present"] is True
    assert decision["browser_fallback"] == {
        "configured": True,
        "eligible": False,
        "selected": False,
        "reason": "STRUCTURED_ENDPOINT_PRESENT",
    }


def test_precedence_ranks_before_input_order_not_browser_convenience():
    decision = decide_source_collection([
        {"strategy": "BROWSER"},
        {"strategy": "PUBLIC_HTML"},
        {"strategy": "PUBLIC_JSON"},
        {"strategy": "RSS"},
        {"strategy": "API"},
    ], browser_fallback=available_fallback())
    assert decision["strategy"] == "API"
    assert decision["selected_index"] == 4
    assert decision["browser_fallback"]["selected"] is False


def test_unverified_json_feed_stays_below_rss_and_above_browser():
    decision = decide_source_collection([
        {"strategy": "BROWSER"},
        {"strategy": "PUBLIC_JSON"},
        {"strategy": "RSS"},
    ], browser_fallback=available_fallback())
    assert decision["strategy"] == "FEED"
    assert decision["precedence_order"] == 3
    without_rss = decide_source_collection([
        {"strategy": "BROWSER"},
        {"strategy": "PUBLIC_JSON"},
    ], browser_fallback=available_fallback())
    assert without_rss["strategy"] == "PUBLIC_JSON"
    assert without_rss["precedence_order"] == 4
    assert without_rss["browser_fallback"]["reason"] == "STRUCTURED_ENDPOINT_PRESENT"


def test_equal_rank_ties_keep_the_first_candidate():
    first = decide_source_collection([
        {"strategy": "PUBLIC_JSON"},
        {"strategy": "PUBLIC_JSON"},
    ])
    assert first["selected_index"] == 0
    reverse = decide_source_collection([
        {"strategy": "API"},
        {"strategy": "API"},
    ])
    assert reverse["selected_index"] == 0


def test_configured_browser_fallback_is_selected_only_when_structured_is_absent():
    decision = decide_source_collection([], browser_fallback=available_fallback())
    assert decision["selected"] == {
        "strategy": "BROWSER",
        "precedence_tier": "BROWSER_RENDERING",
        "precedence_order": 6,
        "documented": False,
    }
    assert decision["selected_index"] is None
    assert decision["selected_from"] == "BROWSER_FALLBACK"
    assert decision["structured_endpoint_present"] is False
    assert decision["browser_fallback"] == {
        "configured": True,
        "eligible": True,
        "selected": True,
        "reason": "BROWSER_FALLBACK_SELECTED",
    }


def test_missing_or_malformed_browser_fallback_fails_closed():
    for fallback, reason in [
        (None, "BROWSER_ORIGIN_UNCONFIGURED"),
        ({}, "BROWSER_FALLBACK_UNAVAILABLE"),
        ({"available": "yes"}, "BROWSER_FALLBACK_UNAVAILABLE"),
        ({"available": False, "reason": "private raw value"},
         "BROWSER_FALLBACK_UNAVAILABLE"),
        ({"available": False, "reason": "BROWSER_ORIGIN_CONFIGURED"},
         "BROWSER_FALLBACK_UNAVAILABLE"),
        ({"available": True, "tenant": "fixture"},
         "BROWSER_FALLBACK_UNAVAILABLE"),
        ({"available": True, "tenant": "fixture", "origin": None},
         "BROWSER_FALLBACK_UNAVAILABLE"),
        ({"available": True, "tenant": "Bad Tenant"},
         "BROWSER_FALLBACK_UNAVAILABLE"),
        ({"available": True, "tenant": "Fixture", "origin": LOOPBACK},
         "BROWSER_FALLBACK_UNAVAILABLE"),
        ({"available": True, "tenant": "fixture", "origin": "http://example.invalid"},
         "BROWSER_FALLBACK_UNAVAILABLE"),
    ]:
        decision = decide_source_collection([], browser_fallback=fallback)
        assert decision["selected"] is None
        assert decision["strategy"] is None
        assert decision["browser_fallback"]["configured"] is False
        assert decision["browser_fallback"]["eligible"] is False
        assert decision["browser_fallback"]["selected"] is False
        assert decision["browser_fallback"]["reason"] == reason


@pytest.mark.parametrize(
    ("fallback", "reason"),
    [
        ({
            "available": True,
            "tenant": "loopback-employer",
            "origin": LOOPBACK,
            "reason": "BROWSER_ORIGIN_AMBIGUOUS",
        }, "BROWSER_ORIGIN_AMBIGUOUS"),
        ({
            "available": True,
            "tenant": "loopback-employer",
            "origin": LOOPBACK,
            "reason": "BROWSER_ORIGIN_UNCONFIGURED",
        }, "BROWSER_ORIGIN_UNCONFIGURED"),
        ({
            "available": True,
            "tenant": "loopback-employer",
            "origin": LOOPBACK,
            "reason": "BROWSER_ORIGIN_INVALID",
        }, "BROWSER_ORIGIN_INVALID"),
        ({
            "available": True,
            "tenant": "loopback-employer",
            "origin": LOOPBACK,
            "reason": "BROWSER_CONFIGURATION_INVALID",
        }, "BROWSER_CONFIGURATION_INVALID"),
        ({
            "available": True,
            "tenant": "loopback-employer",
            "origin": LOOPBACK,
            "reason": "BROWSER_FALLBACK_UNAVAILABLE",
        }, "BROWSER_FALLBACK_UNAVAILABLE"),
        ({
            "available": True,
            "tenant": "loopback-employer",
            "origin": LOOPBACK,
        }, "BROWSER_FALLBACK_UNAVAILABLE"),
        ({
            "available": True,
            "tenant": "loopback-employer",
            "origin": LOOPBACK,
            "reason": "private raw value",
        }, "BROWSER_FALLBACK_UNAVAILABLE"),
    ],
)
def test_contradictory_available_browser_fallback_reason_fails_closed(
    fallback, reason,
):
    decision = decide_source_collection([], browser_fallback=fallback)
    assert decision["selected"] is None
    assert decision["strategy"] is None
    assert decision["browser_fallback"] == {
        "configured": False,
        "eligible": False,
        "selected": False,
        "reason": reason,
    }


def test_explicit_browser_and_accessibility_candidates_follow_ladder_without_structured():
    browser = decide_source_collection([
        {"strategy": "ACCESSIBILITY"},
        {"strategy": "BROWSER"},
    ])
    assert browser["strategy"] == "BROWSER"
    assert browser["precedence_order"] == 6
    assert browser["browser_fallback"]["reason"] == "EXPLICIT_BROWSER_CANDIDATE"
    assert browser["browser_fallback"]["selected"] is True
    accessibility = decide_source_collection([{"strategy": "ACCESSIBILITY"}])
    assert accessibility["strategy"] == "ACCESSIBILITY"
    assert accessibility["precedence_order"] == 7
    assert accessibility["browser_fallback"]["reason"] == "EXPLICIT_LOWER_TIER_CANDIDATE"
    assert accessibility["browser_fallback"]["selected"] is False


def test_configured_browser_fallback_outranks_explicit_accessibility_candidate():
    decision = decide_source_collection(
        [{"strategy": "ACCESSIBILITY"}],
        browser_fallback=available_fallback(),
    )
    assert decision["selected"] == {
        "strategy": "BROWSER",
        "precedence_tier": "BROWSER_RENDERING",
        "precedence_order": 6,
        "documented": False,
    }
    assert decision["selected_index"] is None
    assert decision["selected_from"] == "BROWSER_FALLBACK"
    assert decision["browser_fallback"] == {
        "configured": True,
        "eligible": True,
        "selected": True,
        "reason": "BROWSER_FALLBACK_SELECTED",
    }
    explicit = decide_source_collection([
        {"strategy": "ACCESSIBILITY"},
        {"strategy": "BROWSER"},
    ], browser_fallback=available_fallback())
    assert explicit["selected_index"] == 1
    assert explicit["selected_from"] == "CANDIDATE"
    assert explicit["strategy"] == "BROWSER"
    assert explicit["browser_fallback"]["reason"] == "EXPLICIT_BROWSER_CANDIDATE"


def test_feed_candidate_requires_truthful_documented_provenance():
    unverified = feed_strategy_candidate({
        "strategy": "PUBLIC_JSON",
        "declaration": {
            "endpoint_documentation_verified": False,
            "verification": {
                "precedence_tier": "PUBLIC_STRUCTURED_JSON",
                "precedence_order": 4,
            },
        },
    }, 4)
    assert unverified["precedence_order"] == 4
    assert unverified["documented"] is False
    verified = feed_strategy_candidate({
        "strategy": "PUBLIC_JSON",
        "declaration": {
            "endpoint_documentation_verified": True,
            "verification": {
                "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
                "precedence_order": 2,
            },
        },
    }, 4)
    assert verified["precedence_order"] == 2
    assert verified["documented"] is True
    with pytest.raises(ValueError, match="^SOURCE_STRATEGY_CANDIDATE_INVALID$"):
        feed_strategy_candidate({
            "strategy": "PUBLIC_JSON",
            "declaration": {
                "endpoint_documentation_verified": False,
                "verification": {
                    "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
                    "precedence_order": 2,
                },
            },
        }, 4)
    with pytest.raises(ValueError, match="^SOURCE_STRATEGY_CANDIDATE_INVALID$"):
        feed_strategy_candidate({"strategy": "PUBLIC_JSON"}, 9)
    with pytest.raises(ValueError, match="^SOURCE_STRATEGY_CANDIDATE_INVALID$"):
        feed_strategy_candidate(None, 4)


@pytest.mark.parametrize(
    ("feed", "fallback_order"),
    [
        ({
            "strategy": "PUBLIC_JSON",
            "declaration": {
                "endpoint_documentation_verified": False,
                "verification": {"precedence_tier": "RSS_ATOM"},
            },
        }, 4),
        ({
            "strategy": "PUBLIC_JSON",
            "declaration": {
                "endpoint_documentation_verified": False,
                "verification": {"precedence_order": 3},
            },
        }, 4),
        ({
            "strategy": "PUBLIC_JSON",
            "declaration": {
                "endpoint_documentation_verified": False,
                "verification": {
                    "precedence_tier": "PUBLIC_STRUCTURED_JSON",
                    "precedence_order": "4",
                },
            },
        }, 4),
        ({
            "strategy": "PUBLIC_JSON",
            "declaration": {
                "endpoint_documentation_verified": False,
                "verification": {
                    "precedence_tier": "PUBLIC_STRUCTURED_JSON",
                    "precedence_order": True,
                },
            },
        }, 4),
        ({
            "strategy": "PUBLIC_JSON",
            "declaration": {
                "endpoint_documentation_verified": False,
                "verification": "VERIFIED",
            },
        }, 4),
        ({
            "strategy": "PUBLIC_JSON",
            "declaration": "verified",
        }, 4),
        ({
            "strategy": "PUBLIC_JSON",
            "declaration": {
                "endpoint_documentation_verified": "true",
                "verification": {
                    "precedence_tier": "PUBLIC_STRUCTURED_JSON",
                    "precedence_order": 4,
                },
            },
        }, 4),
        ({
            "strategy": "PUBLIC_JSON",
            "declaration": {
                "endpoint_documentation_verified": True,
            },
        }, 2),
    ],
    ids=[
        "missing-order",
        "missing-tier",
        "string-order",
        "bool-order",
        "non-mapping-verification",
        "non-mapping-declaration",
        "non-bool-verified-flag",
        "verified-without-verification",
    ],
)
def test_malformed_feed_declaration_or_verification_fails_closed(
    feed, fallback_order,
):
    with pytest.raises(ValueError, match="^SOURCE_STRATEGY_CANDIDATE_INVALID$"):
        feed_strategy_candidate(feed, fallback_order)


@pytest.mark.parametrize(
    "official",
    [
        {
            "strategy": "API",
            "documented": True,
        },
        {
            "strategy": "API",
            "precedence_tier": "DOCUMENTED_OFFICIAL_API",
            "precedence_order": 1,
            "documented": True,
        },
    ],
    ids=["implicit-official-tier", "explicit-official-tier"],
)
def test_credential_free_documented_official_api_outranks_stale_fallbacks(
    official,
):
    stale_fallbacks = [
        feed_strategy_candidate({
            "strategy": "FEED",
            "declaration": {
                "endpoint_documentation_verified": True,
                "verification": {
                    "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
                    "precedence_order": 2,
                },
            },
        }, 2),
        feed_strategy_candidate({
            "strategy": "PUBLIC_JSON",
            "declaration": {
                "endpoint_documentation_verified": False,
                "verification": {
                    "precedence_tier": "PUBLIC_STRUCTURED_JSON",
                    "precedence_order": 4,
                },
            },
        }, 4),
        normalize_strategy_candidate({"strategy": "PUBLIC_HTML"}),
        normalize_strategy_candidate({"strategy": "BROWSER"}),
        normalize_strategy_candidate({"strategy": "ACCESSIBILITY"}),
    ]
    decision = decide_source_collection(
        [*stale_fallbacks, official],
        browser_fallback=available_fallback(),
    )
    assert decision["selected"] == {
        "strategy": "API",
        "precedence_tier": "DOCUMENTED_OFFICIAL_API",
        "precedence_order": 1,
        "documented": True,
    }
    assert decision["selected_index"] == len(stale_fallbacks)
    assert decision["selected_from"] == "CANDIDATE"
    assert decision["strategy"] == "API"
    assert decision["precedence_tier"] == "DOCUMENTED_OFFICIAL_API"
    assert decision["precedence_order"] == 1
    assert decision["documented"] is True
    assert decision["structured_endpoint_present"] is True
    assert decision["browser_fallback"] == {
        "configured": True,
        "eligible": False,
        "selected": False,
        "reason": "STRUCTURED_ENDPOINT_PRESENT",
    }


def test_reconcile_cleans_obsolete_browser_fallback_for_documented_official_api():
    fallback = available_fallback()
    previous = decide_source_collection([], browser_fallback=fallback)
    assert previous["selected_from"] == "BROWSER_FALLBACK"
    before = json.loads(json.dumps(previous))
    result = reconcile_source_collection(
        previous,
        [{"strategy": "API", "documented": True}],
        browser_fallback=fallback,
    )
    decision = result["decision"]
    assert decision["selected"] == {
        "strategy": "API",
        "precedence_tier": "DOCUMENTED_OFFICIAL_API",
        "precedence_order": 1,
        "documented": True,
    }
    assert decision["selected_index"] == 0
    assert decision["selected_from"] == "CANDIDATE"
    assert decision["strategy"] == "API"
    assert decision["browser_fallback"] == {
        "configured": True,
        "eligible": False,
        "selected": False,
        "reason": "STRUCTURED_ENDPOINT_PRESENT",
    }
    reconciliation = result["reconciliation"]
    assert reconciliation["previous_selected_from"] == "BROWSER_FALLBACK"
    assert reconciliation["previous_selected"]["strategy"] == "BROWSER"
    assert reconciliation["previous_verified"] is False
    assert reconciliation["routing_preserved"] is False
    assert reconciliation["obsolete_fallback_metadata_cleared"] is True
    assert reconciliation["cleanup_reason"] == "DOCUMENTED_OFFICIAL_API_SELECTED"
    assert reconciliation["previous_selection_superseded"] is True
    assert reconciliation["superseding_selection"] == decision["selected"]
    assert "selected" in reconciliation["cleared_metadata_fields"]
    assert "browser_fallback.selected" in reconciliation["cleared_metadata_fields"]
    assert reconciliation["malformed_candidates_unselected"] is False
    assert json.loads(json.dumps(previous)) == before
    tier_only = reconcile_source_collection(
        previous,
        [{"strategy": "API"}],
        browser_fallback=fallback,
    )
    assert tier_only["decision"]["selected"] == {
        "strategy": "API",
        "precedence_tier": "DOCUMENTED_OFFICIAL_API",
        "precedence_order": 1,
        "documented": False,
    }
    assert tier_only["reconciliation"]["obsolete_fallback_metadata_cleared"] is True


def test_reconcile_preserves_verified_route_and_unselects_malformed_alternative():
    verified_feed = feed_strategy_candidate({
        "strategy": "FEED",
        "declaration": {
            "endpoint_documentation_verified": True,
            "verification": {
                "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
                "precedence_order": 2,
            },
        },
    }, 2)
    stale_json = feed_strategy_candidate({
        "strategy": "PUBLIC_JSON",
        "declaration": {
            "endpoint_documentation_verified": False,
            "verification": {
                "precedence_tier": "PUBLIC_STRUCTURED_JSON",
                "precedence_order": 4,
            },
        },
    }, 4)
    previous = decide_source_collection(
        [stale_json, verified_feed], browser_fallback=available_fallback(),
    )
    assert previous["selected_index"] == 1
    assert previous["selected"] == verified_feed
    before = json.loads(json.dumps(previous))
    malformed = {
        "strategy": "API",
        "precedence_tier": "DOCUMENTED_OFFICIAL_API",
        "precedence_order": False,
        "documented": True,
    }
    result = reconcile_source_collection(
        previous,
        [malformed, verified_feed],
        browser_fallback=available_fallback(),
    )
    decision = result["decision"]
    assert decision["selected"] == previous["selected"]
    assert decision["selected_index"] == 1
    assert decision["selected_from"] == "CANDIDATE"
    assert decision["browser_fallback"] == {
        "configured": True,
        "eligible": False,
        "selected": False,
        "reason": "STRUCTURED_ENDPOINT_PRESENT",
    }
    reconciliation = result["reconciliation"]
    assert reconciliation["previous_verified"] is True
    assert reconciliation["routing_preserved"] is True
    assert reconciliation["previous_selection_superseded"] is False
    assert reconciliation["superseding_selection"] is None
    assert reconciliation["malformed_candidate_indices"] == [0]
    assert reconciliation["malformed_candidate_count"] == 1
    assert reconciliation["malformed_candidates_unselected"] is True
    assert reconciliation["obsolete_fallback_metadata_cleared"] is False
    assert json.loads(json.dumps(previous)) == before


def test_reconcile_keeps_previously_verified_route_over_same_tier_newcomer():
    verified_feed = feed_strategy_candidate({
        "strategy": "FEED",
        "declaration": {
            "endpoint_documentation_verified": True,
            "verification": {
                "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
                "precedence_order": 2,
            },
        },
    }, 2)
    stale_json = feed_strategy_candidate({
        "strategy": "PUBLIC_JSON",
        "declaration": {
            "endpoint_documentation_verified": False,
            "verification": {
                "precedence_tier": "PUBLIC_STRUCTURED_JSON",
                "precedence_order": 4,
            },
        },
    }, 4)
    previous = decide_source_collection(
        [stale_json, verified_feed], browser_fallback=available_fallback(),
    )
    newcomer = feed_strategy_candidate({
        "strategy": "PUBLIC_JSON",
        "declaration": {
            "endpoint_documentation_verified": True,
            "verification": {
                "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
                "precedence_order": 2,
            },
        },
    }, 2)
    result = reconcile_source_collection(
        previous,
        [stale_json, newcomer, verified_feed],
        browser_fallback=available_fallback(),
    )
    decision = result["decision"]
    assert decision["selected"] == verified_feed
    assert decision["selected_index"] == 2
    reconciliation = result["reconciliation"]
    assert reconciliation["routing_preserved"] is True
    assert reconciliation["obsolete_fallback_metadata_cleared"] is False


def test_reconcile_unselects_malformed_alternatives_without_browser_fallback():
    previous = decide_source_collection(
        [], browser_fallback=available_fallback(),
    )
    malformed = {
        "strategy": "PUBLIC_JSON",
        "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
        "precedence_order": 2,
        "documented": False,
    }
    result = reconcile_source_collection(
        previous,
        [malformed, {"strategy": "MANUAL"}],
        browser_fallback=available_fallback(),
    )
    decision = result["decision"]
    assert decision["selected"] is None
    assert decision["selected_index"] is None
    assert decision["selected_from"] is None
    assert decision["strategy"] is None
    assert decision["precedence_tier"] is None
    assert decision["precedence_order"] is None
    assert decision["documented"] is False
    assert decision["structured_endpoint_present"] is False
    assert decision["browser_fallback"] == {
        "configured": True,
        "eligible": False,
        "selected": False,
        "reason": "MALFORMED_CANDIDATE_PRESENT",
    }
    assert decision["candidate_count"] == 0
    assert decision["ignored_candidate_count"] == 1
    reconciliation = result["reconciliation"]
    assert reconciliation["malformed_candidate_indices"] == [0]
    assert reconciliation["malformed_candidates_unselected"] is True
    assert reconciliation["obsolete_fallback_metadata_cleared"] is False


def test_reconcile_documented_api_wins_with_malformed_alternative_unselected():
    fallback = available_fallback()
    previous = decide_source_collection([], browser_fallback=fallback)
    malformed = {
        "strategy": "BROWSER",
        "precedence_tier": "BROWSER_RENDERING",
        "precedence_order": 5,
    }
    official = {"strategy": "API", "documented": True}
    result = reconcile_source_collection(
        previous,
        [malformed, official],
        browser_fallback=fallback,
    )
    decision = result["decision"]
    assert decision["selected"] == {
        "strategy": "API",
        "precedence_tier": "DOCUMENTED_OFFICIAL_API",
        "precedence_order": 1,
        "documented": True,
    }
    assert decision["selected_index"] == 1
    assert decision["browser_fallback"]["selected"] is False
    reconciliation = result["reconciliation"]
    assert reconciliation["malformed_candidate_indices"] == [0]
    assert reconciliation["malformed_candidates_unselected"] is True
    assert reconciliation["obsolete_fallback_metadata_cleared"] is True
    assert reconciliation["routing_preserved"] is False


def test_reconcile_invalid_saved_decision_fails_closed():
    previous = decide_source_collection([
        {"strategy": "API", "documented": True},
    ])
    broken = [
        None,
        {},
        {"version": 1},
        {**previous, "version": True},
        {**previous, "strategy": "BROWSER"},
        {**previous, "selected_index": True},
        {**previous, "selected_from": "BROWSER_FALLBACK"},
        {**previous, "browser_fallback": {"selected": "yes"}},
    ]
    for value in broken:
        with pytest.raises(
            ValueError, match="^SOURCE_STRATEGY_DECISION_INVALID$",
        ):
            reconcile_source_collection(value, [])


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"collection_strategy": "BROWSER"}, {
            "strategy": "BROWSER",
            "precedence_tier": "BROWSER_RENDERING",
            "precedence_order": 6,
            "documented": False,
        }),
        ({"collection_strategy": "ACCESSIBILITY"}, {
            "strategy": "ACCESSIBILITY",
            "precedence_tier": "ACCESSIBILITY_DOM",
            "precedence_order": 7,
            "documented": False,
        }),
        ({"collection_strategy": "API"}, {
            "strategy": "API",
            "precedence_tier": "DOCUMENTED_OFFICIAL_API",
            "precedence_order": 1,
            "documented": True,
        }),
        ({"collection_strategy": "PUBLIC_API"}, {
            "strategy": "API",
            "precedence_tier": "DOCUMENTED_OFFICIAL_API",
            "precedence_order": 1,
            "documented": True,
        }),
        ({"collection_strategy": "RSS"}, {
            "strategy": "FEED",
            "precedence_tier": "RSS_ATOM",
            "precedence_order": 3,
            "documented": False,
        }),
        ({"collection_strategy": "FEED"}, {
            "strategy": "FEED",
            "precedence_tier": "RSS_ATOM",
            "precedence_order": 3,
            "documented": False,
        }),
        ({"collection_strategy": "PUBLIC_JSON"}, {
            "strategy": "PUBLIC_JSON",
            "precedence_tier": "PUBLIC_STRUCTURED_JSON",
            "precedence_order": 4,
            "documented": False,
        }),
        ({"collection_strategy": "STRUCTURED_JSON"}, {
            "strategy": "PUBLIC_JSON",
            "precedence_tier": "PUBLIC_STRUCTURED_JSON",
            "precedence_order": 4,
            "documented": False,
        }),
        ({"collection_strategy": "PUBLIC_HTML"}, {
            "strategy": "PUBLIC_HTML",
            "precedence_tier": "STRUCTURED_HTML",
            "precedence_order": 5,
            "documented": False,
        }),
        ({"collection_strategy": "HTML"}, {
            "strategy": "PUBLIC_HTML",
            "precedence_tier": "STRUCTURED_HTML",
            "precedence_order": 5,
            "documented": False,
        }),
        ({"collection_strategy": "SEARCH_PAGE"}, {
            "strategy": "PUBLIC_HTML",
            "precedence_tier": "STRUCTURED_HTML",
            "precedence_order": 5,
            "documented": False,
        }),
    ],
)
def test_restore_prior_source_decision_from_persisted_metadata(metadata, expected):
    decision = saved_decision_from_source_metadata(metadata)
    assert decision["version"] == 1
    assert decision["selected"] == expected
    assert decision["selected_index"] == 0
    assert decision["selected_from"] == "CANDIDATE"
    assert decision["candidate_count"] == 1


@pytest.mark.parametrize("metadata", [
    {},
    {"collection_strategy": None},
    {"collection_strategy": ""},
    {"collection_strategy": "UNKNOWN"},
    {"collection_strategy": "FIXTURE"},
    {"collection_strategy": "MANUAL"},
    {"collection_strategy": "ASSISTED"},
    {"collection_strategy": "DISABLED"},
])
def test_restore_prior_source_decision_skips_non_automatic_metadata(metadata):
    assert saved_decision_from_source_metadata(metadata) is None


@pytest.mark.parametrize("metadata", [
    None,
    [],
    {"collection_strategy": 4},
    {"collection_strategy": "INVENTED"},
])
def test_restore_prior_source_decision_rejects_malformed_metadata(metadata):
    with pytest.raises(
        ValueError, match="^SOURCE_STRATEGY_SNAPSHOT_INVALID$",
    ):
        saved_decision_from_source_metadata(metadata)


def test_restore_prior_source_decision_accepts_confirmed_matching_source():
    metadata = {
        "company_id": "company-1",
        "provider": "browser",
        "tenant": "fixture",
        "endpoint": "https://employer.example/careers",
        "career_url": "https://employer.example/careers",
        "collection_strategy": "BROWSER",
        "collector_source_id": None,
    }
    decision = saved_decision_from_source_metadata(
        metadata, confirmed_source=dict(metadata),
    )
    assert decision["selected"]["strategy"] == "BROWSER"
    assert decision["selected"]["precedence_order"] == 6


def test_restore_prior_source_decision_uses_confirmed_strategy_when_snapshot_omits_it():
    metadata = {
        "company_id": "company-1",
        "provider": "json_feed",
        "tenant": "fixture",
        "endpoint": "https://employer.example/jobs.json",
        "collector_source_id": None,
    }
    confirmed = {
        **metadata,
        "collection_strategy": "PUBLIC_JSON",
    }
    decision = saved_decision_from_source_metadata(
        metadata, confirmed_source=confirmed,
    )
    assert decision["selected"]["strategy"] == "PUBLIC_JSON"
    assert decision["selected"]["precedence_order"] == 4


@pytest.mark.parametrize(
    ("field", "stale_value"),
    [
        ("company_id", "company-other"),
        ("provider", "rss"),
        ("tenant", "other-tenant"),
        ("endpoint", "https://other.example/careers"),
        ("career_url", "https://other.example/careers"),
        ("collection_strategy", "BROWSER"),
        ("collector_source_id", "collector-other"),
    ],
)
def test_restore_prior_source_decision_rejects_outdated_confirmed_context(
    field, stale_value,
):
    confirmed = {
        "company_id": "company-1",
        "provider": "json_feed",
        "tenant": "fixture",
        "endpoint": "https://employer.example/jobs.json",
        "career_url": "https://employer.example/careers",
        "collection_strategy": "PUBLIC_JSON",
        "collector_source_id": None,
    }
    stale = {**confirmed, field: stale_value}
    assert saved_decision_from_source_metadata(
        stale, confirmed_source=confirmed,
    ) is None


def test_restore_prior_source_decision_rejects_malformed_confirmed_source():
    with pytest.raises(
        ValueError, match="^SOURCE_STRATEGY_SNAPSHOT_INVALID$",
    ):
        saved_decision_from_source_metadata(
            {"collection_strategy": "PUBLIC_JSON"},
            confirmed_source=[],
        )


def test_restore_prior_source_decision_rejects_missing_confirmed_identity():
    assert saved_decision_from_source_metadata(
        {"collection_strategy": "BROWSER"},
        confirmed_source={
            "company_id": "company-1",
            "collection_strategy": "BROWSER",
        },
    ) is None


def test_configured_browser_fallback_matches_exact_canonical_origin_and_loopback():
    configured = json.dumps({"loopback-employer": LOOPBACK})
    result = configured_browser_fallback(
        LOOPBACK, environ={"MJOBS_BROWSER_COLLECTION_ORIGINS": configured},
    )
    assert result == {
        "available": True,
        "tenant": "loopback-employer",
        "origin": LOOPBACK,
        "reason": "BROWSER_ORIGIN_CONFIGURED",
    }
    normalized = configured_browser_fallback(
        EMPLOYER,
        environ={"MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({
            "fixture": "https://EMPLOYER.example:443",
        })},
    )
    assert normalized["available"] is True
    assert normalized["tenant"] == "fixture"
    assert normalized["origin"] == EMPLOYER


@pytest.mark.parametrize(
    ("configured", "reason"),
    [
        ("", "BROWSER_ORIGIN_UNCONFIGURED"),
        (json.dumps({"other": "https://other.example"}), "BROWSER_ORIGIN_UNCONFIGURED"),
        ("{malformed", "BROWSER_CONFIGURATION_INVALID"),
        ("[]", "BROWSER_CONFIGURATION_INVALID"),
        ("{}", "BROWSER_CONFIGURATION_INVALID"),
        (json.dumps({"Fixture": EMPLOYER}), "BROWSER_CONFIGURATION_INVALID"),
        (json.dumps({"fixture": "https://employer.example/careers"}),
         "BROWSER_CONFIGURATION_INVALID"),
        (json.dumps({"fixture": "http://employer.example"}),
         "BROWSER_CONFIGURATION_INVALID"),
        (json.dumps({"fixture": "https://employer.example?x=1"}),
         "BROWSER_CONFIGURATION_INVALID"),
        (json.dumps({"a": EMPLOYER, "b": EMPLOYER}), "BROWSER_ORIGIN_AMBIGUOUS"),
        ("x" * 8200, "BROWSER_CONFIGURATION_INVALID"),
        (json.dumps({f"t{i}": f"https://t{i}.example" for i in range(21)}),
         "BROWSER_CONFIGURATION_INVALID"),
    ],
)
def test_malformed_or_ambiguous_browser_configuration_fails_closed(configured, reason):
    result = configured_browser_fallback(
        EMPLOYER, environ={"MJOBS_BROWSER_COLLECTION_ORIGINS": configured},
    )
    assert result["available"] is False
    assert result["tenant"] is None
    assert result["reason"] == reason


def test_invalid_requested_origin_fails_closed():
    result = configured_browser_fallback(
        "https://employer.example:8443/careers",
        environ={"MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({"fixture": EMPLOYER})},
    )
    assert result["available"] is False
    assert result["reason"] == "BROWSER_ORIGIN_INVALID"


def test_duplicate_browser_tenant_keys_in_configuration_fail_closed():
    configured = (
        '{"loopback-employer": "https://other.example", '
        '"loopback-employer": "http://127.0.0.1:8765"}'
    )
    result = configured_browser_fallback(
        LOOPBACK,
        environ={"MJOBS_BROWSER_COLLECTION_ORIGINS": configured},
    )
    assert result["available"] is False
    assert result["tenant"] is None
    assert result["reason"] == "BROWSER_CONFIGURATION_INVALID"


def test_deeply_nested_browser_configuration_fails_closed():
    configured = "[" * 4000 + "]" * 4000
    assert len(configured) <= 8192
    result = configured_browser_fallback(
        EMPLOYER,
        environ={"MJOBS_BROWSER_COLLECTION_ORIGINS": configured},
    )
    assert result["available"] is False
    assert result["tenant"] is None
    assert result["reason"] == "BROWSER_CONFIGURATION_INVALID"


@pytest.mark.parametrize("configured", [None, 42, ["https://employer.example"]])
def test_non_string_browser_configuration_fails_closed(configured):
    result = configured_browser_fallback(
        EMPLOYER, environ={"MJOBS_BROWSER_COLLECTION_ORIGINS": configured},
    )
    assert result["available"] is False
    assert result["tenant"] is None
    assert result["reason"] == "BROWSER_CONFIGURATION_INVALID"


def test_loopback_fake_sources_choose_structured_over_browser_or_browser_when_absent():
    env = {"MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({
        "loopback-employer": LOOPBACK,
    })}
    structured = browser_fallback_decision([
        {"strategy": "PUBLIC_JSON"},
        {"strategy": "BROWSER"},
    ], origin=LOOPBACK, environ=env)
    assert structured["strategy"] == "PUBLIC_JSON"
    assert structured["browser_fallback"]["configured"] is True
    assert structured["browser_fallback"]["selected"] is False
    fallback = browser_fallback_decision((), origin=LOOPBACK, environ=env)
    assert fallback["strategy"] == "BROWSER"
    assert fallback["selected_from"] == "BROWSER_FALLBACK"
    assert fallback["browser_fallback"]["selected"] is True


@pytest.mark.parametrize(
    "origin",
    [
        " https://employer.example",
        "https://employer.example\n",
        "https://employer.example\t",
        "https://employer.example\r",
    ],
    ids=["leading-space", "newline", "tab", "carriage-return"],
)
def test_whitespace_or_control_character_origins_fail_closed(origin):
    requested = configured_browser_fallback(
        origin,
        environ={"MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({
            "fixture": EMPLOYER,
        })},
    )
    assert requested == {
        "available": False,
        "tenant": None,
        "origin": None,
        "reason": "BROWSER_ORIGIN_INVALID",
    }
    configured = configured_browser_fallback(
        EMPLOYER,
        environ={"MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({
            "fixture": origin,
        })},
    )
    assert configured == {
        "available": False,
        "tenant": None,
        "origin": EMPLOYER,
        "reason": "BROWSER_CONFIGURATION_INVALID",
    }


@pytest.mark.parametrize(
    ("configured", "expected_code"),
    [
        (
            '{"fixture": "https://other.example", '
            '"fixture": "http://127.0.0.1:8765"}',
            "BROWSER_CONFIGURATION_INVALID",
        ),
        ("[" * 4000 + "]" * 4000, "BROWSER_CONFIGURATION_INVALID"),
        (
            json.dumps({"fixture": "http://127.0.0.1:8765\n"}),
            "BROWSER_ORIGIN_INVALID",
        ),
    ],
    ids=["duplicate-tenant-key", "deeply-nested", "whitespace-origin"],
)
@pytest.mark.parametrize("provider", ["browser", "accessibility"])
def test_browser_runtime_refuses_malformed_origin_configuration(
    monkeypatch, provider, configured, expected_code,
):
    from services.discovery.sources.errors import SourceError
    from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY

    monkeypatch.setenv("MJOBS_BROWSER_COLLECTION_ORIGINS", configured)
    with pytest.raises(SourceError) as raised:
        DEFAULT_SOURCE_ADAPTER_REGISTRY.create({
            "provider": provider,
            "tenant": "fixture",
        })
    assert raised.value.code == expected_code


def test_decision_is_json_serializable_and_does_not_echo_raw_inputs():
    candidate = {"strategy": "PUBLIC_JSON"}
    decision = decide_source_collection([candidate], browser_fallback=available_fallback())
    assert candidate == {"strategy": "PUBLIC_JSON"}
    encoded = json.dumps(decision, sort_keys=True)
    assert "loopback-employer" not in encoded
    assert LOOPBACK not in encoded
    assert decision["version"] == 1
