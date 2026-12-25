"""Offline contract tests for ordered form-matching fallback (MJ-REQ-130)."""

import math

import pytest

from services.applications.form_matching_order import (
    ARIA_FORM_ROLES,
    ARIA_ROLES,
    CONTROLLED_FUZZY,
    LABELS,
    MANUAL_REVIEW_REQUIRED,
    MATCHED,
    MATCHING_ORDER,
    MINIMUM_FUZZY_MARGIN,
    MINIMUM_FUZZY_SCORE,
    OCR_FALLBACK_ELIGIBLE,
    REASON_AMBIGUOUS_FUZZY_MATCH,
    REASON_AMBIGUOUS_MATCH,
    REASON_INVALID_MATCH_EVIDENCE,
    REASON_OCR_CAPABILITY_ATTESTATION_INVALID,
    REASON_OCR_FALLBACK_UNAVAILABLE,
    SEMANTIC_DOM,
    STABLE_ADAPTER_SELECTORS,
    SURROUNDING_TEXT,
    VISUAL_OCR_FALLBACK,
    FormMatchDecision,
    normalize_aria_role,
    resolve_form_match,
)


TIER_ARGUMENTS = {
    STABLE_ADAPTER_SELECTORS: "adapter_selectors",
    LABELS: "labels",
    ARIA_ROLES: "aria_roles",
    SEMANTIC_DOM: "semantic_dom",
    SURROUNDING_TEXT: "surrounding_text",
    CONTROLLED_FUZZY: "fuzzy_candidates",
}
SIMPLE_TIERS = (
    STABLE_ADAPTER_SELECTORS,
    LABELS,
    ARIA_ROLES,
    SEMANTIC_DOM,
    SURROUNDING_TEXT,
)


def _resolve(**overrides):
    return resolve_form_match(**overrides)


def _tier_kwargs(tier, control_id):
    if tier == CONTROLLED_FUZZY:
        return {"fuzzy_candidates": [{"control_id": control_id, "score": 0.95}]}
    return {TIER_ARGUMENTS[tier]: [control_id]}


def test_fixed_seven_tier_fallback_order_is_exact():
    assert MATCHING_ORDER == (
        STABLE_ADAPTER_SELECTORS,
        LABELS,
        ARIA_ROLES,
        SEMANTIC_DOM,
        SURROUNDING_TEXT,
        CONTROLLED_FUZZY,
        VISUAL_OCR_FALLBACK,
    )
    assert len(set(MATCHING_ORDER)) == 7


def test_aria_role_normalization_uses_extracted_role_tokens():
    for role in ARIA_FORM_ROLES:
        assert normalize_aria_role(role) == role
        assert normalize_aria_role(" " + role.upper() + " ") == role
    assert normalize_aria_role("presentation textbox") == "textbox"
    for invalid in (None, "", "   ", "presentation", "none", "generic",
                    ["textbox"], {"textbox": True}):
        assert normalize_aria_role(invalid) is None


@pytest.mark.parametrize("tier", SIMPLE_TIERS)
def test_each_simple_tier_resolves_its_unique_candidate(tier):
    decision = _resolve(**_tier_kwargs(tier, "control-1"))

    assert decision == FormMatchDecision(MATCHED, tier, "control-1", None)


def test_controlled_fuzzy_tier_resolves_unique_candidate_with_score_at_threshold():
    decision = _resolve(fuzzy_candidates=[
        {"control_id": "control-fuzzy", "score": MINIMUM_FUZZY_SCORE},
    ])

    assert decision == FormMatchDecision(
        MATCHED, CONTROLLED_FUZZY, "control-fuzzy", None,
    )


@pytest.mark.parametrize(
    ("first_usable_index", "expected_tier"),
    [
        (0, STABLE_ADAPTER_SELECTORS),
        (1, LABELS),
        (2, ARIA_ROLES),
        (3, SEMANTIC_DOM),
        (4, SURROUNDING_TEXT),
        (5, CONTROLLED_FUZZY),
    ],
)
def test_first_usable_tier_wins_over_all_later_tiers(
    first_usable_index, expected_tier,
):
    kwargs = {}
    for index, tier in enumerate(
        (STABLE_ADAPTER_SELECTORS, LABELS, ARIA_ROLES, SEMANTIC_DOM,
         SURROUNDING_TEXT, CONTROLLED_FUZZY),
    ):
        if index < first_usable_index:
            continue
        kwargs.update(_tier_kwargs(tier, f"control-{tier.lower()}"))
    kwargs["trusted_visual_ocr_capability"] = True

    decision = _resolve(**kwargs)

    assert decision.status == MATCHED
    assert decision.tier == expected_tier
    assert decision.control_id == f"control-{expected_tier.lower()}"
    assert decision.reason is None


@pytest.mark.parametrize("tier_index", range(6))
def test_earlier_usable_tier_prevents_ocr_even_when_capability_is_trusted(tier_index):
    tier = MATCHING_ORDER[tier_index]
    decision = _resolve(
        **_tier_kwargs(tier, "control-earlier"),
        trusted_visual_ocr_capability=True,
    )

    assert decision.status == MATCHED
    assert decision.tier == tier
    assert decision.tier != VISUAL_OCR_FALLBACK
    assert decision.control_id == "control-earlier"


@pytest.mark.parametrize("tier", SIMPLE_TIERS + (CONTROLLED_FUZZY,))
def test_ambiguity_in_any_tier_fails_closed_without_falling_through_to_lower_tier(tier):
    if tier == CONTROLLED_FUZZY:
        kwargs = {
            "fuzzy_candidates": [
                {"control_id": "control-a", "score": 0.95},
                {"control_id": "control-b", "score": 0.94},
            ],
            "trusted_visual_ocr_capability": True,
        }
        expected_reason = REASON_AMBIGUOUS_FUZZY_MATCH
    else:
        kwargs = {TIER_ARGUMENTS[tier]: ["control-a", "control-b"]}
        # Lower tiers and trusted OCR remain present but must not decide.
        for lower_tier in MATCHING_ORDER[MATCHING_ORDER.index(tier) + 1:]:
            if lower_tier == VISUAL_OCR_FALLBACK:
                kwargs["trusted_visual_ocr_capability"] = True
            else:
                kwargs.update(_tier_kwargs(lower_tier, "control-lower"))
        expected_reason = REASON_AMBIGUOUS_MATCH

    decision = _resolve(**kwargs)

    assert decision.status == MANUAL_REVIEW_REQUIRED
    assert decision.tier == tier
    assert decision.control_id is None
    assert decision.reason == expected_reason


@pytest.mark.parametrize("evidence", [
    "control-a",
    {"control-a": True},
    {"control-a"},
    [""],
    ["   "],
    [" control-a "],
    ["control\x00a"],
    ["control\na"],
    [1],
    [None],
    ["a" * 201],
    [["control-a"]],
])
def test_malformed_simple_tier_evidence_fails_closed(evidence):
    for tier in SIMPLE_TIERS:
        decision = _resolve(**{TIER_ARGUMENTS[tier]: evidence})

        assert decision.status == MANUAL_REVIEW_REQUIRED
        assert decision.tier == tier
        assert decision.control_id is None
        assert decision.reason == REASON_INVALID_MATCH_EVIDENCE


@pytest.mark.parametrize("tier", SIMPLE_TIERS)
def test_required_tier_is_not_reached_when_earlier_tier_matches(tier):
    kwargs = _tier_kwargs(tier, "control-used")
    for later_tier in MATCHING_ORDER[MATCHING_ORDER.index(tier) + 1:]:
        if later_tier == VISUAL_OCR_FALLBACK:
            kwargs["trusted_visual_ocr_capability"] = True
        elif later_tier == CONTROLLED_FUZZY:
            kwargs["fuzzy_candidates"] = "malformed-later-tier"
        else:
            kwargs[TIER_ARGUMENTS[later_tier]] = "malformed-later-tier"

    decision = _resolve(**kwargs)

    assert decision == FormMatchDecision(MATCHED, tier, "control-used", None)


@pytest.mark.parametrize("tier", SIMPLE_TIERS)
def test_duplicate_identical_control_identifier_is_one_candidate(tier):
    decision = _resolve(**{TIER_ARGUMENTS[tier]: ["control-1", "control-1"]})

    assert decision == FormMatchDecision(MATCHED, tier, "control-1", None)


@pytest.mark.parametrize("absent", [None, [], ()])
def test_absent_or_empty_tier_is_skipped(absent):
    kwargs = {TIER_ARGUMENTS[tier]: absent for tier in SIMPLE_TIERS}
    kwargs["fuzzy_candidates"] = absent
    kwargs["trusted_visual_ocr_capability"] = True

    decision = _resolve(**kwargs)

    assert decision == FormMatchDecision(
        OCR_FALLBACK_ELIGIBLE, VISUAL_OCR_FALLBACK, None, None,
    )


def test_all_non_ocr_tiers_absent_and_trusted_capability_only_allows_ocr_eligibility():
    decision = _resolve(trusted_visual_ocr_capability=True)

    assert decision == FormMatchDecision(
        OCR_FALLBACK_ELIGIBLE, VISUAL_OCR_FALLBACK, None, None,
    )
    assert decision.control_id is None


@pytest.mark.parametrize("capability", [False, None, 0, 1, "true", [], {}])
def test_missing_or_nonliteral_ocr_capability_fails_closed_to_manual_review(capability):
    decision = _resolve(trusted_visual_ocr_capability=capability)

    assert decision.status == MANUAL_REVIEW_REQUIRED
    assert decision.tier == VISUAL_OCR_FALLBACK
    assert decision.control_id is None
    expected = (REASON_OCR_FALLBACK_UNAVAILABLE
                if capability is False
                else REASON_OCR_CAPABILITY_ATTESTATION_INVALID)
    assert decision.reason == expected


def test_default_resolution_with_no_evidence_fails_closed_to_manual_review():
    assert _resolve() == FormMatchDecision(
        MANUAL_REVIEW_REQUIRED,
        VISUAL_OCR_FALLBACK,
        None,
        REASON_OCR_FALLBACK_UNAVAILABLE,
    )


def test_fuzzy_candidates_below_threshold_are_not_matches():
    decision = _resolve(
        fuzzy_candidates=[
            {"control_id": "control-weak", "score": MINIMUM_FUZZY_SCORE - 0.01},
        ],
        trusted_visual_ocr_capability=True,
    )

    assert decision == FormMatchDecision(
        OCR_FALLBACK_ELIGIBLE, VISUAL_OCR_FALLBACK, None, None,
    )


def test_fuzzy_top_candidate_must_lead_runner_up_by_controlled_margin():
    margin_met = _resolve(fuzzy_candidates=[
        {"control_id": "control-b", "score": 0.95},
        {"control_id": "control-a", "score": 0.95 - MINIMUM_FUZZY_MARGIN},
        {"control_id": "control-c", "score": 0.80},
    ])
    assert margin_met == FormMatchDecision(
        MATCHED, CONTROLLED_FUZZY, "control-b", None,
    )

    for runner_up_score in (0.95, 0.94, 0.90, 0.86):
        ambiguous = _resolve(
            fuzzy_candidates=[
                {"control_id": "control-b", "score": 0.95},
                {"control_id": "control-a", "score": runner_up_score},
            ],
            trusted_visual_ocr_capability=True,
        )
        assert ambiguous.status == MANUAL_REVIEW_REQUIRED
        assert ambiguous.tier == CONTROLLED_FUZZY
        assert ambiguous.reason == REASON_AMBIGUOUS_FUZZY_MATCH


def test_fuzzy_tie_is_ambiguous_and_sorted_deterministically():
    decision = _resolve(fuzzy_candidates=[
        {"control_id": "control-b", "score": 0.9},
        {"control_id": "control-a", "score": 0.9},
    ])

    assert decision.status == MANUAL_REVIEW_REQUIRED
    assert decision.tier == CONTROLLED_FUZZY
    assert decision.reason == REASON_AMBIGUOUS_FUZZY_MATCH


@pytest.mark.parametrize("evidence", [
    [{"control_id": "control-a", "score": 0.9, "extra": 1}],
    [{"control_id": "control-a"}],
    [{"score": 0.9}],
    [{"control_id": "", "score": 0.9}],
    [{"control_id": " control-a", "score": 0.9}],
    [{"control_id": "control-a", "score": True}],
    [{"control_id": "control-a", "score": "0.9"}],
    [{"control_id": "control-a", "score": None}],
    [{"control_id": "control-a", "score": math.nan}],
    [{"control_id": "control-a", "score": math.inf}],
    [{"control_id": "control-a", "score": -0.1}],
    [{"control_id": "control-a", "score": 1.1}],
    [{"control_id": "control-a", "score": 10**400}],
    [{"control_id": "control-a", "score": -(10**400)}],
    [{"control_id": "control-a", "score": 0.9},
     {"control_id": "control-a", "score": 0.9}],
    [{"control_id": "control-a", "score": 0.9}, "control-b"],
    "control-a",
    {"control_id": "control-a", "score": 0.9},
])
def test_malformed_fuzzy_evidence_fails_closed(evidence):
    decision = _resolve(
        fuzzy_candidates=evidence,
        trusted_visual_ocr_capability=True,
    )

    assert decision.status == MANUAL_REVIEW_REQUIRED
    assert decision.tier == CONTROLLED_FUZZY
    assert decision.control_id is None
    assert decision.reason == REASON_INVALID_MATCH_EVIDENCE


def test_earlier_usable_tier_ignores_malformed_later_fuzzy_and_ocr_capability():
    decision = _resolve(
        labels=["control-label"],
        fuzzy_candidates="malformed",
        trusted_visual_ocr_capability="not-a-boolean",
    )

    assert decision == FormMatchDecision(MATCHED, LABELS, "control-label", None)


def test_decision_is_immutable_and_does_not_echo_unselected_candidates():
    decision = _resolve(
        adapter_selectors=["control-selector"],
        labels=["control-label"],
    )

    assert decision.control_id == "control-selector"
    assert decision.control_id not in {"control-label"}
    with pytest.raises(AttributeError):
        decision.control_id = "other"


def test_tuple_evidence_and_control_id_boundaries_are_accepted():
    max_length_id = "a" * 200
    for tier in SIMPLE_TIERS:
        decision = _resolve(**{TIER_ARGUMENTS[tier]: (max_length_id, max_length_id)})
        assert decision == FormMatchDecision(MATCHED, tier, max_length_id, None)

    fuzzy = _resolve(fuzzy_candidates=(
        {"control_id": max_length_id, "score": 1},
    ))
    assert fuzzy == FormMatchDecision(
        MATCHED, CONTROLLED_FUZZY, max_length_id, None,
    )


def test_fuzzy_float_margin_boundary_is_inclusive_and_stable():
    for top_score, runner_up_score in ((0.95, 0.85), (0.9, 0.8), (1.0, 0.9)):
        decision = _resolve(fuzzy_candidates=[
            {"control_id": "control-top", "score": top_score},
            {"control_id": "control-runner", "score": runner_up_score},
        ])
        assert decision == FormMatchDecision(
            MATCHED, CONTROLLED_FUZZY, "control-top", None,
        )


def test_invalid_ocr_capability_is_not_consulted_after_controlled_fuzzy_match():
    decision = _resolve(
        fuzzy_candidates=[{"control_id": "control-fuzzy", "score": 0.9}],
        trusted_visual_ocr_capability="untrusted",
    )

    assert decision == FormMatchDecision(
        MATCHED, CONTROLLED_FUZZY, "control-fuzzy", None,
    )
