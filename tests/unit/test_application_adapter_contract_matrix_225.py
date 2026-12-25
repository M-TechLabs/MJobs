"""Controlled adapter contract matrix for MJ-REQ-224 / #225.

These tests add the remaining provider-specific contract assertions for the
registered application adapters using only local, synthetic fixtures:

* ATS detection and route normalization boundaries for every adapter.
* Exact, value-free static form/question review outcomes for five controlled
  fixture forms across every adapter.
* The native validation stage for the seven owned-fixture adapters that
  implement ``validate_page`` (Ashby, Breezy, Greenhouse, Lever, Recruitee,
  SmartRecruiters, Workable), driven through an in-process synthetic DOM facade
  without a Playwright runtime or network.
* The fixture upload and native confirmation boundaries for every adapter,
  including the exact owned-fixture provider allowlist.

No test here launches a browser process, reads a real page, fills a control,
selects a document, submits or confirms an application. External submission
remains OFF.
"""
from __future__ import annotations

import json
import re
from subprocess import Popen
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from services.applications.form_review_providers import analyze_application_form
from services.applications.application_adapter import (
    ContextBoundApplicationAdapter,
    access_barrier_analysis,
)
from services.applications.owned_ats_execution import (
    _adapter as native_adapter,
    _forwarding,
    native_route,
)
from services.applications.owned_ats_fixture import (
    OwnedATSFixtureError,
    freeze_fixture,
)
from services.applications.owned_ats_execution import _observe
from services.applications.provider_registry import (
    capabilities,
    get_provider,
    normalize_route,
    providers,
)
from services.ats_detection.detector import detect_ats
from tests.unit.test_application_adapter_contract import CANONICAL_ROUTES
from workers.operations import OperationCancelled, OperationTimedOut


FIXTURE_PROVIDERS = frozenset({"ashby", "greenhouse", "lever"})
VALIDATION_PROVIDERS = frozenset({
    "ashby", "breezy", "greenhouse", "lever", "recruitee", "smartrecruiters",
    "workable",
})
# Providers that advertise owned-fixture upload. Recruitee, Workable,
# SmartRecruiters, and Breezy are reachable only at the adapter boundary; the
# native owned-ATS fixture allowlist remains FIXTURE_PROVIDERS.
UPLOAD_PROVIDERS = FIXTURE_PROVIDERS | {"recruitee", "workable", "smartrecruiters", "breezy"}
UPLOAD_REJECTIONS = {
    "workday": "WORKDAY_FIXTURE_UPLOAD_UNAVAILABLE",
}
REVIEW_REASONS = frozenset({
    None, "CREDENTIAL_FIELD", "SENSITIVE_FIELD", "AMBIGUOUS_FIELD",
    "UNSAFE_IDENTIFIER", "UNIDENTIFIABLE_FIELD", "UNSUPPORTED_FIELD_TYPE",
    "UNKNOWN_QUESTION", "REQUIRED_FIELD_REVIEW",
})

PRIVATE_MARKERS = (
    "PRIVATE_EMAIL",
    "PRIVATE_NAME",
    "PRIVATE_ANSWER",
    "PRIVATE_PASSWORD",
    "PRIVATE_SITEKEY",
    "Why do you want to work here?",
)


class _SelectorLocator:
    def __init__(self, count):
        self._count = count

    def count(self):
        return self._count


class _SelectorPage:
    def __init__(self, present):
        self.present = present

    def locator(self, selector):
        return _SelectorLocator(int(selector == self.present))


@pytest.mark.parametrize("selector", [
    '[data-intervention]', '[data-auth-required]', '[data-sitekey]',
    'iframe[src*="captcha" i]', 'iframe[src*="turnstile" i]',
    'iframe[src*="challenges.cloudflare.com" i]',
    '[class*="captcha" i]', '[id*="captcha" i]',
    '[class*="challenge" i]', '[id*="challenge" i]', '[data-cf-chl]',
])
def test_context_bound_adapter_access_barriers_require_user_intervention(selector):
    result = access_barrier_analysis(_SelectorPage(selector))
    assert result == {
        "status": "USER_INTERVENTION_REQUIRED",
        "reason": "ACCESS_BARRIER_DETECTED",
        "fields": [],
    }


def test_context_bound_adapter_without_access_barrier_can_continue_analysis():
    assert access_barrier_analysis(_SelectorPage("ordinary-form")) is None


@pytest.mark.parametrize("selector", [
    '[data-intervention]', '[data-auth-required]', '[data-sitekey]',
    'iframe[src*="captcha" i]', 'iframe[src*="turnstile" i]',
    'iframe[src*="challenges.cloudflare.com" i]',
    '[class*="captcha" i]', '[id*="captcha" i]',
    '[class*="challenge" i]', '[id*="challenge" i]', '[data-cf-chl]',
])
def test_context_bound_adapter_returns_intervention_without_provider_analysis(selector):
    calls = []

    class _Implementation:
        provider = "greenhouse"

        def analyze_page(self, _page, *, check=None):
            calls.append("provider-analysis")
            return {"status": "PASS", "fields": [{"name": "email"}]}

    context = SimpleNamespace(
        route={"provider": "mock-ats", "url": "/ats/native/greenhouse/questions"},
        browser_profile=SimpleNamespace(scope="OPERATION_EPHEMERAL_FIXTURE"),
    )
    bound = ContextBoundApplicationAdapter(_Implementation(), context, "greenhouse")
    result = bound.analyze_page(_SelectorPage(selector))
    assert result == {
        "status": "USER_INTERVENTION_REQUIRED",
        "reason": "ACCESS_BARRIER_DETECTED",
        "fields": [],
    }
    assert calls == []


def test_context_bound_adapter_calls_provider_analysis_when_no_access_barrier_exists():
    calls = []

    class _Implementation:
        provider = "greenhouse"

        def analyze_page(self, _page, *, check=None):
            calls.append("provider-analysis")
            return {"status": "PASS", "fields": [{"name": "email"}]}

    context = SimpleNamespace(
        route={"provider": "mock-ats", "url": "/ats/native/greenhouse/questions"},
        browser_profile=SimpleNamespace(scope="OPERATION_EPHEMERAL_FIXTURE"),
    )
    bound = ContextBoundApplicationAdapter(_Implementation(), context, "greenhouse")
    result = bound.analyze_page(_SelectorPage("ordinary-form"))
    assert result["status"] == "PASS"
    assert calls == ["provider-analysis"]


def test_owned_execution_maps_adapter_barrier_to_intervention_stop():
    class _InitialBarrierPage:
        def locator(self, _selector):
            return _SelectorLocator(0)

    class _BarrierAdapter:
        def analyze_page(self, _page, *, check=None):
            return {
                "status": "USER_INTERVENTION_REQUIRED",
                "reason": "ACCESS_BARRIER_DETECTED",
                "fields": [],
            }

    with pytest.raises(OwnedATSFixtureError, match="OWNED_ATS_INTERVENTION_REQUIRED"):
        _observe(_InitialBarrierPage(), {"provider": "greenhouse"}, lambda: None,
                 adapter=_BarrierAdapter())

CONTROLLED_STATIC_FORMS = {
    "standard_contact": (
        '<form><input id="email" name="email" type="email" aria-label="Email" '
        'value="PRIVATE_EMAIL"><input id="full_name" name="full_name" type="text" '
        'aria-label="Full name" value="PRIVATE_NAME"></form>'
    ),
    "custom_question": (
        '<form><textarea id="custom_q" name="custom_q" '
        'aria-label="Why do you want to work here?" required>'
        "PRIVATE_ANSWER</textarea></form>"
    ),
    "credential": (
        '<form><input id="password" name="password" type="password" '
        'aria-label="Password" value="PRIVATE_PASSWORD"></form>'
    ),
    "challenge": (
        '<form><div class="cf-turnstile" data-sitekey="PRIVATE_SITEKEY"></div>'
        '<input id="email" name="email" type="email" aria-label="Email"></form>'
    ),
    "malformed": '<form><input id="email" name="email" type="email"',
}

# Provider groups for each controlled fixture.  The helper below validates that
# every fixture partitions the registered adapters exactly once.
STATIC_OUTCOMES = {
    "standard_contact": {
        ("ANALYZED", None): (
            "ashby", "dayforce", "greenhouse", "icims", "jobvite", "lever",
            "oracle_taleo", "recruitee", "successfactors",
        ),
        ("REVIEW_REQUIRED", "FORM_SEMANTICS_UNSUPPORTED"): ("bamboohr",),
        ("REVIEW_REQUIRED", "MANUAL_REVIEW_REQUIRED"): ("breezy",),
        ("REVIEW_REQUIRED", "FORM_REQUIRES_HUMAN_REVIEW"): ("generic_html",),
        ("REVIEW_REQUIRED", "DOM_INSPECTION_REQUIRED"): (
            "smartrecruiters", "teamtailor", "workable",
        ),
        ("REVIEW_REQUIRED", "WORKDAY_DYNAMIC_SEMANTICS_UNOBSERVED"): ("workday",),
    },
    "custom_question": {
        ("ANALYZED", None): ("greenhouse",),
        ("REVIEW_REQUIRED", "FORM_REQUIRES_HUMAN_REVIEW"): (
            "ashby", "dayforce", "generic_html", "icims", "jobvite", "lever",
            "oracle_taleo", "recruitee", "successfactors",
        ),
        ("REVIEW_REQUIRED", "FORM_SEMANTICS_UNSUPPORTED"): ("bamboohr",),
        ("REVIEW_REQUIRED", "MANUAL_REVIEW_REQUIRED"): ("breezy",),
        ("REVIEW_REQUIRED", "DOM_INSPECTION_REQUIRED"): (
            "smartrecruiters", "teamtailor", "workable",
        ),
        ("REVIEW_REQUIRED", "WORKDAY_DYNAMIC_SEMANTICS_UNOBSERVED"): ("workday",),
    },
    "credential": {
        ("REVIEW_REQUIRED", "FORM_REQUIRES_HUMAN_REVIEW"): (
            "ashby", "dayforce", "generic_html", "greenhouse", "icims",
            "jobvite", "lever", "oracle_taleo", "recruitee", "successfactors",
        ),
        ("REVIEW_REQUIRED", "MANUAL_REVIEW_REQUIRED"): ("breezy",),
        ("REVIEW_REQUIRED", "FORM_SEMANTICS_UNSUPPORTED"): ("bamboohr",),
        ("REVIEW_REQUIRED", "DOM_INSPECTION_REQUIRED"): (
            "smartrecruiters", "teamtailor", "workable",
        ),
        ("REVIEW_REQUIRED", "WORKDAY_DYNAMIC_SEMANTICS_UNOBSERVED"): ("workday",),
    },
    "challenge": {
        ("REVIEW_REQUIRED", "CHALLENGE_PROTECTED"): (
            "ashby", "breezy", "dayforce", "greenhouse", "icims", "jobvite",
            "lever", "oracle_taleo", "recruitee", "successfactors", "workday",
        ),
        ("REVIEW_REQUIRED", "FORM_SEMANTICS_UNSUPPORTED"): ("bamboohr",),
        ("REVIEW_REQUIRED", "FORM_REQUIRES_HUMAN_REVIEW"): ("generic_html",),
        ("REVIEW_REQUIRED", "DOM_INSPECTION_REQUIRED"): (
            "smartrecruiters", "teamtailor", "workable",
        ),
    },
    "malformed": {
        ("REVIEW_REQUIRED", "MARKUP_PARSE_FAILED"): (
            "ashby", "breezy", "dayforce", "icims", "jobvite", "lever",
            "oracle_taleo", "recruitee", "successfactors",
        ),
        ("REVIEW_REQUIRED", "FORM_SEMANTICS_UNSUPPORTED"): ("bamboohr",),
        ("UNKNOWN", "FORM_STRUCTURE_UNSUPPORTED"): ("generic_html",),
        ("REVIEW_REQUIRED", "NO_FORM_CONTROLS"): ("greenhouse",),
        ("REVIEW_REQUIRED", "DOM_INSPECTION_REQUIRED"): (
            "smartrecruiters", "teamtailor", "workable",
        ),
        ("REVIEW_REQUIRED", "INVALID_WORKDAY_MARKUP"): ("workday",),
    },
}


def _status_expectations(fixture_name: str) -> dict[str, tuple[str, str | None]]:
    """Expand and validate one matrix row before exercising the adapters."""
    groups = STATIC_OUTCOMES[fixture_name]
    expected: dict[str, tuple[str, str | None]] = {}
    for outcome, members in groups.items():
        assert len(members) == len(set(members)), (fixture_name, outcome, members)
        assert not (set(members) & set(expected)), (fixture_name, outcome, members)
        for provider in members:
            expected[provider] = outcome
    assert set(expected) == set(providers()), (fixture_name, sorted(set(providers()) - set(expected)))
    assert set(expected) == set(CANONICAL_ROUTES), fixture_name
    return expected


def _assert_value_free(report: dict, provider: str) -> None:
    allowed_top_level = {"status", "reason", "fields"}
    if provider == "workday":
        allowed_top_level.add("dynamic_review")
    assert set(report) <= allowed_top_level
    assert {"status", "reason", "fields"} <= set(report)
    assert report["status"] in {"ANALYZED", "REVIEW_REQUIRED", "UNKNOWN"}
    assert isinstance(report["fields"], list)
    for field in report["fields"]:
        assert set(field) == {"id", "name", "type", "required", "review_reason"}
        assert isinstance(field["type"], str)
        assert type(field["required"]) is bool
        assert field["review_reason"] in REVIEW_REASONS
    serialized = json.dumps(report, sort_keys=True)
    for marker in PRIVATE_MARKERS:
        assert marker not in serialized, (marker, serialized)
    assert "submission" not in serialized
    assert "confirmation" not in serialized


def _offline_sentinels():
    return (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    )


@pytest.mark.parametrize("fixture_name", tuple(CONTROLLED_STATIC_FORMS))
def test_static_contract_matrix_matches_each_registered_adapter_value_free(fixture_name):
    expectations = _status_expectations(fixture_name)
    markup = CONTROLLED_STATIC_FORMS[fixture_name]
    first, second, browser = _offline_sentinels()
    with first, second, browser:
        for provider in providers():
            report = analyze_application_form(
                provider, markup, route_url=CANONICAL_ROUTES[provider],
            )
            repeat = analyze_application_form(
                provider, markup, route_url=CANONICAL_ROUTES[provider],
            )
            assert report == repeat, (fixture_name, provider)
            assert (report["status"], report["reason"]) == expectations[provider], (
                fixture_name, provider, report,
            )
            _assert_value_free(report, provider)


def test_static_matrix_covers_detection_and_route_normalization_boundaries():
    assert set(CONTROLLED_STATIC_FORMS) == set(STATIC_OUTCOMES)
    for fixture_name in CONTROLLED_STATIC_FORMS:
        _status_expectations(fixture_name)
    first, second, browser = _offline_sentinels()
    with first, second, browser:
        for provider in providers():
            url = CANONICAL_ROUTES[provider]
            detected = detect_ats(url)
            assert detected.application_supported is False
            if provider == "generic_html":
                assert detected.status == "NO_MATCH"
                assert detected.provider is None
            else:
                assert detected.status == "MATCH"
                assert detected.provider == provider

            normalized = normalize_route(provider, {"provider": provider, "url": url})
            assert normalized is not None, provider
            assert normalized["provider"] == provider

            declared = capabilities(provider)
            assert declared is not None
            for key in ("submission", "document_upload", "live_form_interaction",
                        "autofill", "confirmation"):
                assert declared.get(key, False) is False, (provider, key)


REMAINING_PROVIDER_JOURNEYS = frozenset({
    "bamboohr", "generic_html", "icims", "recruitee",
    "teamtailor", "workday",
})

DECIDED_REVIEW_ONLY_PROVIDERS = frozenset({
    "bamboohr", "generic_html", "icims", "teamtailor", "workday",
})


@pytest.mark.parametrize("provider", sorted(DECIDED_REVIEW_ONLY_PROVIDERS))
def test_decided_review_only_providers_refuse_actions_and_handoff(provider):
    """Pin Dylan's product decision without adding provider action behavior."""
    adapter = get_provider(provider)
    declared = capabilities(provider)
    assert adapter is not None and declared is not None
    assert adapter.requires_human_review({
        "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        "fields": [{"id": "synthetic", "review_reason": "UNKNOWN_QUESTION"}],
    }) is True
    for capability in ("autofill", "document_upload",
                       "mock_fixture_upload", "live_form_interaction", "submission"):
        assert declared.get(capability, False) is False, (provider, capability)
    assert "field_fill" not in getattr(adapter, "owned_fixture_actions", frozenset()), provider
    for operation in ("fill", "fill_mock_fixture_fields", "set_input_files",
                      "click", "submit"):
        assert not callable(getattr(adapter, operation, None)), (provider, operation)
    confirmation = getattr(adapter, "detect_mock_fixture_confirmation", None)
    poison = _ForbiddenFixtureInput()
    if provider == "workday":
        assert callable(confirmation)
        with pytest.raises(ValueError, match="^WORKDAY_OWNED_FIXTURE_REQUIRED$"):
            confirmation(SimpleNamespace(url="https://acme.wd5.myworkdayjobs.com/en-US/board/job/role_R123"))
    else:
        assert confirmation is None, provider
    upload = getattr(adapter, "upload_mock_fixture_documents", None)
    if provider == "workday":
        assert callable(upload)
        with pytest.raises(ValueError, match="^WORKDAY_FIXTURE_UPLOAD_UNAVAILABLE$"):
            upload(_ForbiddenFixtureInput(), _ForbiddenFixtureInput(), _ForbiddenFixtureInput())
    else:
        assert upload is None, provider


@pytest.mark.parametrize("provider", sorted(REMAINING_PROVIDER_JOURNEYS))
def test_remaining_provider_fixture_journey_stays_review_only(provider):
    """Walk a sanitized provider-shaped route and form through review gates."""
    assert REMAINING_PROVIDER_JOURNEYS < set(providers())
    route = normalize_route(
        provider,
        {"provider": provider, "url": CANONICAL_ROUTES[provider]},
    )
    assert route is not None
    assert route["provider"] == provider
    assert route["url"].startswith("https://")

    first, second, browser = _offline_sentinels()
    with first, second, browser:
        report = analyze_application_form(
            provider,
            '<form><label for="custom_q">Unrecognized synthetic question</label>'
            '<textarea id="custom_q" name="custom_q" required>'
            'SYNTHETIC_ANSWER_225</textarea></form>',
            route_url=route["url"],
        )
        repeat = analyze_application_form(
            provider,
            '<form><label for="custom_q">Unrecognized synthetic question</label>'
            '<textarea id="custom_q" name="custom_q" required>'
            'SYNTHETIC_ANSWER_225</textarea></form>',
            route_url=route["url"],
        )
    assert report == repeat, provider
    assert report["status"] in {"REVIEW_REQUIRED", "UNKNOWN"}, (provider, report)
    assert "SYNTHETIC_ANSWER_225" not in json.dumps(report, sort_keys=True)
    assert all("value" not in field for field in report["fields"])

    adapter = get_provider(provider)
    assert adapter is not None
    review = getattr(adapter, "requires_human_review", None)
    assert callable(review) and review(report), (provider, report)
    declared = capabilities(provider)
    assert declared is not None
    assert declared.get("mock_fixture_upload", False) is (provider in UPLOAD_PROVIDERS), provider
    assert declared.get("document_upload", False) is False, provider
    assert declared.get("live_form_interaction", False) is False, provider
    assert declared.get("submission", False) is False, provider

    # The journey records explicit closed outcomes for action stages. A
    # provider-specific upload stub may reject before inspecting any fixture
    # input; providers without that surface must not grow one accidentally.
    for operation in ("fill", "click", "set_input_files", "submit", "confirm"):
        assert not callable(getattr(adapter, operation, None)), (provider, operation)
    upload = getattr(adapter, "upload_mock_fixture_documents", None)
    poison = _ForbiddenFixtureInput()
    if provider in UPLOAD_REJECTIONS:
        assert callable(upload), provider
        checked = []
        with pytest.raises(ValueError, match="^" + re.escape(UPLOAD_REJECTIONS[provider]) + "$"):
            upload(poison, poison, poison,
                   check=lambda: (checked.append("check") or True))
        assert checked == ["check"], provider
    elif provider in UPLOAD_PROVIDERS:
        assert callable(upload), provider
    else:
        assert upload is None, provider

    validate = getattr(adapter, "validate_page", None)
    if provider in {"recruitee", "workable"}:
        assert callable(validate), provider
        validation_page = _SyntheticFormPage(
            _contact_controls(), [{"validates": True, "valid": True}],
        )
        validation_analysis = adapter.analyze_page(validation_page)
        assert validate(validation_page, validation_analysis) == {
            "status": "PASS", "reason": None,
        }
    elif provider == "workday":
        assert callable(validate), provider
        assert validate(poison) == {
            "status": "UNKNOWN", "reason": "WORKDAY_DOM_INSPECTION_UNAVAILABLE",
        }
    else:
        assert validate is None, provider


def test_seven_stage_contract_matrix_accounts_for_every_registered_adapter():
    """Pin the locally testable boundary for every requirement stage.

    Provider journeys remain outside this offline contract. Each registered
    adapter must still be explicitly accounted for at all seven stages, and
    unsupported actions must not appear as callable adapter operations.
    """
    registered = set(providers())
    stage_providers = {
        "ats_detection": registered - {"generic_html"},
        "navigation": registered,
        "field_fill": FIXTURE_PROVIDERS | {"recruitee", "workable", "smartrecruiters", "breezy"},
        "upload": set(UPLOAD_PROVIDERS),
        "question_handling": registered,
        "validation": set(VALIDATION_PROVIDERS),
        "confirmation": FIXTURE_PROVIDERS | {"recruitee", "workable", "smartrecruiters", "breezy"},
    }
    assert set(stage_providers) == {
        "ats_detection", "navigation", "field_fill", "upload",
        "question_handling", "validation", "confirmation",
    }

    for stage, supported in stage_providers.items():
        assert supported <= registered, (stage, supported - registered)

    for provider in sorted(registered):
        adapter = get_provider(provider)
        declared = capabilities(provider)
        assert adapter is not None and declared is not None, provider

        detected = detect_ats(CANONICAL_ROUTES[provider])
        if provider == "generic_html":
            assert (detected.status, detected.provider) == ("NO_MATCH", None)
        else:
            assert (detected.status, detected.provider) == ("MATCH", provider)

        assert normalize_route(
            provider, {"provider": provider, "url": CANONICAL_ROUTES[provider]},
        ) is not None, ("navigation", provider)

        # Fill and confirmation are limited to owned fixtures; public capabilities
        # remain disabled even when that fixture-only contract is available.
        assert not declared.get("autofill", False), ("field_fill", provider)
        assert not declared.get("live_form_interaction", False), ("field_fill", provider)
        assert not declared.get("confirmation", False), ("confirmation", provider)
        for operation in ("fill", "click", "set_input_files", "submit", "confirm"):
            assert not callable(getattr(adapter, operation, None)), (operation, provider)

        # Metadata analysis is the local question contract; ambiguity remains
        # behind a human review gate rather than becoming an automatic answer.
        report = analyze_application_form(
            provider,
            '<form><textarea name="custom_q" aria-label="Unrecognized question">'
            'SYNTHETIC_ANSWER</textarea></form>',
            route_url=CANONICAL_ROUTES[provider],
        )
        assert report["status"] in {"ANALYZED", "REVIEW_REQUIRED", "UNKNOWN"}, (
            "question_handling", provider, report,
        )
        assert adapter.requires_human_review(report), (
            "question_handling", provider, report,
        )
        _assert_value_free(report, provider)
        assert "SYNTHETIC_ANSWER" not in json.dumps(report, sort_keys=True)

        assert declared.get("mock_fixture_upload", False) is (
            provider in stage_providers["upload"]
        ), ("upload", provider)
        owned_actions = getattr(adapter, "owned_fixture_actions", frozenset())
        assert ("field_fill" in owned_actions) is (
            provider in stage_providers["field_fill"]
        ), ("field_fill", provider)
        assert ("confirmation" in owned_actions) is (
            provider in stage_providers["confirmation"]
        ), ("confirmation", provider)
        assert callable(getattr(adapter, "validate_page", None)) is (
            provider in stage_providers["validation"] or provider == "workday"
        ), ("validation", provider)
        if provider == "workday":
            assert adapter.validate_page(_ForbiddenFixtureInput()) == {
                "status": "UNKNOWN", "reason": "WORKDAY_DOM_INSPECTION_UNAVAILABLE",
            }


@pytest.mark.parametrize("provider", sorted(CANONICAL_ROUTES))
@pytest.mark.parametrize("route_kind", ("lookalike_host", "http_scheme"))
def test_navigation_route_normalization_rejects_lookalike_or_downgraded_url(
    provider, route_kind,
):
    canonical = CANONICAL_ROUTES[provider]
    if route_kind == "lookalike_host":
        supplied_url = f"https://{provider}.lookalike.invalid/apply"
    else:
        supplied_url = canonical.replace("https://", "http://", 1)
    assert normalize_route(
        provider, {"provider": provider, "url": supplied_url},
    ) is None, (provider, route_kind)


class _ForbiddenFixtureInput:
    """Any attribute read on a rejected input is a contract failure."""

    def __getattribute__(self, name):
        raise AssertionError("rejected fixture input was inspected")


class _SyntheticLocator:
    """Read-only DOM locator facade for in-process validation contracts."""

    def __init__(self, page: "_SyntheticFormPage", selector: str):
        self._page = page
        self._selector = selector

    @property
    def first(self):
        return self

    def locator(self, selector: str) -> "_SyntheticLocator":
        return _SyntheticLocator(self._page, selector)

    def count(self) -> int:
        self._page.reads.append(("count", self._selector))
        if self._selector == "form":
            return self._page.form_count
        if any(tag in self._selector for tag in ("input", "select", "textarea")):
            return len(self._page.controls)
        return self._page.challenge_count

    def evaluate(self, script: str, *args, **kwargs):
        if "willValidate" in script:
            self._page.reads.append(("evaluate", "validity"))
            if ".every(" in script:
                return all(
                    not item.get("validates", True) or item.get("valid") is True
                    for item in self._page.validity
                )
            return list(self._page.validity)
        if "getBoundingClientRect" in script or "hit_test_visible" in script:
            self._page.reads.append(("evaluate", "interactivity"))
            return [{
                "tag": control.get("tag"),
                "input_type": control.get("input_type"),
                "name": control.get("name"),
                "id": control.get("id"),
                "visible": True,
                "editable": True,
                "interactive": True,
                "user_visible": True,
                "hit_test_visible": True,
                "user_editable": True,
                "clip_geometry_transformed": False,
                "paint_styles": [{
                    "clip_path": "none", "clip": "auto",
                    "contain": "none", "opacity": "1",
                }],
                "control_rect": {"left": 0, "top": 0, "right": 10, "bottom": 10},
                "overflow_clip_regions": [],
            } for control in self._page.controls]
        self._page.reads.append(("evaluate", "metadata"))
        return list(self._page.controls)

    def evaluate_all(self, script: str, *args, **kwargs):
        return self.evaluate(script, *args, **kwargs)

    def _forbidden(self, *args, **kwargs):
        raise AssertionError("adapter attempted a mutating browser action")

    fill = click = check = set_input_files = select_option = press = _forbidden


class _SyntheticFormPage:
    """Minimal controlled page metadata consumed by the shared DOM analyzer."""

    def __init__(self, controls, validity, *, form_count=1, challenge_count=0, url=None):
        self.controls = list(controls)
        self.validity = list(validity)
        self.form_count = form_count
        self.challenge_count = challenge_count
        self.reads = []
        if url is not None:
            self.url = url

    def locator(self, selector: str) -> _SyntheticLocator:
        return _SyntheticLocator(self, selector)


def _control(name: str, input_type: str = "text", *, tag: str = "input",
             aria_label: str | None = None):
    return {
        "tag": tag,
        "labels": [],
        "name": name,
        "id": name,
        "placeholder": None,
        "aria_label": aria_label,
        "input_type": input_type if tag == "input" else None,
        "nearby_text": None,
        "section_heading": None,
        "fieldset_legend": None,
        "unsafe_text_context": False,
        "options": [],
    }


def _contact_controls():
    return [_control("email", "email", aria_label="Email")]


def _custom_question_controls():
    return [
        _control("email", "email", aria_label="Email"),
        _control("custom_q", tag="textarea",
                 aria_label="Why do you want to work here?"),
    ]


def _document_controls():
    return [
        _control("resume", "file", aria_label="Resume"),
        _control("cover_letter", "file", aria_label="Cover letter"),
    ]


VALIDATION_EXPECTED = {
    "greenhouse": {
        "custom_question": (False, {"status": "PASS", "reason": None}),
        "documents": (False, {"status": "PASS", "reason": None}),
    },
    "lever": {
        "custom_question": (True, {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        }),
        "documents": (True, {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        }),
    },
    "ashby": {
        "custom_question": (True, {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        }),
        "documents": (True, {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        }),
    },
    "recruitee": {
        "custom_question": (True, {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        }),
        "documents": (True, {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        }),
    },
    "workable": {
        "custom_question": (True, {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        }),
        "documents": (True, {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        }),
    },
    "smartrecruiters": {
        "custom_question": (True, {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        }),
        "documents": (True, {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        }),
    },
    "breezy": {
        "custom_question": (True, {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        }),
        "documents": (True, {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        }),
    },
}


@pytest.mark.parametrize("provider", sorted(VALIDATION_PROVIDERS))
def test_synthetic_validation_stage_proves_contract_for_implemented_adapters(provider):
    assert set(VALIDATION_EXPECTED) == set(VALIDATION_PROVIDERS)
    adapter = get_provider(provider)
    assert adapter is not None
    first, second, browser = _offline_sentinels()
    with first, second, browser:
        # A complete, valid standard contact control passes the native validity
        # check without reading or returning applicant values.
        page = _SyntheticFormPage(
            _contact_controls(), [{"validates": True, "valid": True}],
            url=f"http://127.0.0.1:8090/ats/native/{provider}/A",
        )
        analysis = adapter.analyze_page(page)
        assert analysis["status"] == "PASS"
        assert adapter.requires_human_review(analysis) is False
        assert adapter.validate_page(page, analysis) == {"status": "PASS", "reason": None}
        assert all(mode in {"count", "evaluate"} for mode, _ in page.reads)
        assert "value" not in json.dumps(analysis, sort_keys=True)

        # Native constraint failures block the stage while preserving output.
        invalid = _SyntheticFormPage(
            _contact_controls(), [{"validates": True, "valid": False}],
            url=f"http://127.0.0.1:8090/ats/native/{provider}/A",
        )
        invalid_analysis = adapter.analyze_page(invalid)
        assert adapter.validate_page(invalid, invalid_analysis) == {
            "status": "REVIEW_REQUIRED", "reason": "FORM_FIELDS_INVALID",
        }

        # A controlled DOM change invalidates the previously reviewed analysis.
        changed = _SyntheticFormPage(
            _contact_controls(), [{"validates": True, "valid": True}],
            url=f"http://127.0.0.1:8090/ats/native/{provider}/A",
        )
        previous = adapter.analyze_page(changed)
        changed.controls.append(
            _control("full_name", "text", aria_label="Full name"),
        )
        assert adapter.validate_page(changed, previous) == {
            "status": "UNKNOWN", "reason": "FORM_CHANGED",
        }

        # A control-count mismatch between analysis and validity check fails closed.
        for validity_entries in (
            [],
            [{"validates": True, "valid": True}, {"validates": True, "valid": True}],
        ):
            mismatched = _SyntheticFormPage(
                _contact_controls(), validity_entries,
                url=f"http://127.0.0.1:8090/ats/native/{provider}/A",
            )
            mismatched_analysis = adapter.analyze_page(mismatched)
            assert adapter.validate_page(mismatched, mismatched_analysis) == {
                "status": "UNKNOWN", "reason": "FORM_CONTROL_COUNT_CHANGED",
            }, (provider, validity_entries)

        # Malformed per-control validity entries fail closed as REVIEW_REQUIRED.
        bad_entries = (
            (
                None,
                {"valid": True},
                {"validates": "yes", "valid": True},
                {"validates": True},
                {"validates": False, "valid": "yes"},
                {"validates": 1, "valid": 1},
                {"validates": True, "valid": True, "extra": True},
            )
            if provider in {"workable", "breezy", "smartrecruiters"}
            else (None,)
        )
        for bad_entry in bad_entries:
            malformed = _SyntheticFormPage(
                _contact_controls(), [bad_entry],
                url=f"http://127.0.0.1:8090/ats/native/{provider}/A",
            )
            malformed_analysis = adapter.analyze_page(malformed)
            assert adapter.validate_page(malformed, malformed_analysis) == {
                "status": "REVIEW_REQUIRED", "reason": "FORM_FIELDS_INVALID",
            }, (provider, bad_entry)

        # Unknown custom questions and file controls retain each provider's
        # established review policy; Greenhouse's metadata-only acceptance is
        # still not an action, upload or submission permission.
        for fixture_name, controls, validity in (
            ("custom_question", _custom_question_controls(),
             [{"validates": True, "valid": True}, {"validates": True, "valid": True}]),
            ("documents", _document_controls(), []),
        ):
            expected_review, expected_validation = VALIDATION_EXPECTED[provider][fixture_name]
            fixture = _SyntheticFormPage(
                controls, validity,
                url=f"http://127.0.0.1:8090/ats/native/{provider}/A",
            )
            fixture_analysis = adapter.analyze_page(fixture)
            assert fixture_analysis["status"] == "PASS"
            assert adapter.requires_human_review(fixture_analysis) is expected_review, (
                provider, fixture_name, fixture_analysis,
            )
            assert adapter.validate_page(fixture, fixture_analysis) == expected_validation, (
                provider, fixture_name,
            )
            assert "PRIVATE_" not in json.dumps(fixture_analysis, sort_keys=True)
            assert all(mode in {"count", "evaluate"} for mode, _ in fixture.reads)


@pytest.mark.parametrize("provider", sorted(VALIDATION_PROVIDERS))
@pytest.mark.parametrize("error_type", (OperationCancelled, OperationTimedOut))
def test_validation_stage_preserves_operation_control_failure_before_page_access(
    provider, error_type,
):
    adapter = get_provider(provider)
    error = error_type("synthetic operation control failure")

    def check():
        raise error

    with pytest.raises(error_type) as caught:
        adapter.validate_page(_ForbiddenFixtureInput(), None, check=check)
    assert caught.value is error


def test_validation_stage_surface_matrix_is_complete_and_fail_closed():
    assert VALIDATION_PROVIDERS <= set(providers())
    assert "workday" not in VALIDATION_PROVIDERS
    workday = get_provider("workday")
    assert workday is not None
    assert workday.analyze_page(_ForbiddenFixtureInput()) == {
        "provider": "workday", "status": "UNKNOWN",
        "reason": "WORKDAY_DOM_INSPECTION_UNAVAILABLE", "fields": [],
    }
    assert workday.validate_page(_ForbiddenFixtureInput()) == {
        "status": "UNKNOWN", "reason": "WORKDAY_DOM_INSPECTION_UNAVAILABLE",
    }
    for provider in set(providers()) - VALIDATION_PROVIDERS - {"workday"}:
        adapter = get_provider(provider)
        assert adapter is not None
        assert callable(getattr(adapter, "validate_page", None)) is False, provider


def test_fixture_upload_and_owned_provider_allowlist_cover_every_registered_adapter():
    registered = set(providers())
    assert registered == set(CANONICAL_ROUTES)
    assert FIXTURE_PROVIDERS <= registered
    assert set(UPLOAD_REJECTIONS) <= registered
    without_upload_surface = registered - UPLOAD_PROVIDERS - set(UPLOAD_REJECTIONS)
    assert without_upload_surface == {
        "bamboohr", "dayforce", "generic_html", "icims", "jobvite", "oracle_taleo",
        "successfactors", "teamtailor",
    }
    poison = _ForbiddenFixtureInput()

    for provider in sorted(registered):
        adapter = get_provider(provider)
        declared = capabilities(provider)
        assert adapter is not None and declared is not None
        assert declared.get("mock_fixture_upload", False) is (
            provider in UPLOAD_PROVIDERS
        ), provider
        upload = getattr(adapter, "upload_mock_fixture_documents", None)
        if provider in UPLOAD_PROVIDERS or provider in UPLOAD_REJECTIONS:
            assert callable(upload), provider
        else:
            assert upload is None, provider
        if provider in UPLOAD_REJECTIONS:
            checked = []
            with pytest.raises(ValueError, match=f"^{UPLOAD_REJECTIONS[provider]}$"):
                upload(poison, poison, poison, check=lambda: checked.append("check"))
            assert checked == ["check"], provider
        for forbidden in ("fill", "set_input_files", "click", "submit", "confirmation"):
            assert not callable(getattr(adapter, forbidden, None)), (provider, forbidden)

    for provider in sorted(registered - FIXTURE_PROVIDERS):
        with pytest.raises(
            OwnedATSFixtureError, match="^OWNED_ATS_PROVIDER_UNSUPPORTED$",
        ):
            freeze_fixture(
                workspace_mode="FIXTURE",
                application_id="application-1",
                provider=provider,
                route=poison,
                origin=poison,
                page_url=poison,
                template=poison,
                analysis=poison,
                profile=poison,
                document_version=1,
                documents=(),
            )
        with pytest.raises(
            OwnedATSFixtureError, match="^OWNED_ATS_PROVIDER_UNSUPPORTED$",
        ):
            native_adapter({"provider": provider})

    for provider in sorted(FIXTURE_PROVIDERS):
        assert native_adapter({"provider": provider}) is not None


def test_native_route_and_confirmation_boundaries_are_limited_to_owned_adapters():
    origin = "http://127.0.0.1:8090"
    for provider in providers():
        # A public provider URL is never upgraded to the owned fixture path.
        assert native_route({"provider": provider, "url": CANONICAL_ROUTES[provider]},
                            origin) is None, provider
        native_url = f"{origin}/ats/native/{provider}/B"
        native_route_input = {
            "provider": "mock-ats", "tenant": "example", "requisition": "B",
            "url": native_url,
        }
        if provider in FIXTURE_PROVIDERS:
            assert native_route(native_route_input, origin) == {
                "provider": provider,
                "requisition": "B",
                "path": f"/ats/native/{provider}/B",
            }
        else:
            with pytest.raises(
                OwnedATSFixtureError, match="^OWNED_ATS_NATIVE_ROUTE_INVALID$",
            ):
                native_route(native_route_input, origin)

    for provider in sorted(FIXTURE_PROVIDERS):
        path = f"/ats/native/{provider}/B"
        native = {"provider": provider, "requisition": "B", "path": path}
        dry = _forwarding(native, origin, "application-1", "request-1", submit=False)
        assert dry["routes"] == [("GET", path)]
        if provider == "ashby":
            with pytest.raises(
                OwnedATSFixtureError, match="^OWNED_ATS_ASHBY_SUBMISSION_UNSUPPORTED$",
            ):
                _forwarding(native, origin, "application-1", "request-1", submit=True)
        else:
            submitted = _forwarding(
                native, origin, "application-1", "request-1", submit=True,
            )
            assert submitted["routes"] == [
                ("GET", path), ("POST", path + "/submit"),
            ]
