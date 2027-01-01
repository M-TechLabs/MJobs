"""Pure unit tests for offline rendered DOM/AX form observation contracts."""
from io import BytesIO
import pytest
from PIL import Image

from fixtures.form_scans import custom_rendered_form
from services.applications.form_rendered_observer import (
    AVAILABLE_ABSENT,
    AVAILABLE_USABLE,
    MAX_ARIA_SNAPSHOT_CHARS,
    MAX_OBSERVE_HTML_BYTES,
    MAX_SCREENSHOT_BYTES,
    MAX_SCREENSHOT_DIMENSION,
    STATUS_OBSERVED,
    STATUS_UNCERTAIN,
    STATUS_UNOBSERVED,
    RenderedFormObservation,
    classify_accessibility_observation,
    classify_dom_observation,
    observe_rendered_form,
    validate_rendered_form_observation,
    validate_screenshot_png,
)
from workers.operations import OperationCancelled, OperationTimedOut


BASE_METRICS = {
    "visible_controls": 0,
    "total_controls": 0,
    "has_visible_text": False,
    "visible_text_nodes": 0,
    "script_count": 0,
    "embedded_count": 0,
    "form_count": 1,
    "custom_visual_count": 1,
    "challenge_count": 0,
    "shadow_host_count": 0,
    "incomplete_resource_count": 0,
}


def test_dom_metrics_classify_absent_when_empty_and_clean():
    assert classify_dom_observation(dict(BASE_METRICS)) == (
        AVAILABLE_ABSENT,
        "DOM_TEXT_AND_CONTROLS_ABSENT",
    )


@pytest.mark.parametrize(
    "change",
    [
        {"visible_controls": 1, "total_controls": 1},
        {"has_visible_text": True},
        {"visible_text_nodes": 1},
    ],
)
def test_dom_metrics_classify_usable_when_text_or_controls_visible(change):
    metrics = {**BASE_METRICS, **change}
    assert classify_dom_observation(metrics) == (
        AVAILABLE_USABLE,
        "DOM_TEXT_OR_CONTROLS_PRESENT",
    )


@pytest.mark.parametrize(
    ("change", "expected_reason"),
    [
        ({"challenge_count": 1}, "OBSERVER_CHALLENGE_DETECTED"),
        ({"script_count": 1}, "OBSERVER_SCRIPT_PRESENT"),
        ({"embedded_count": 1}, "OBSERVER_EMBEDDED_CONTENT"),
        ({"shadow_host_count": 1}, "OBSERVER_SHADOW_DOM_PRESENT"),
        ({"incomplete_resource_count": 1}, "OBSERVER_EXTERNAL_RESOURCE_BLOCKED"),
        ({"total_controls": 1, "visible_controls": 0}, "OBSERVER_HIDDEN_CONTROLS_PRESENT"),
        ({"script_count": True}, "OBSERVER_DOM_INVALID"),
        ({"has_visible_text": 1}, "OBSERVER_DOM_INVALID"),
        ({"form_count": -1}, "OBSERVER_DOM_INVALID"),
    ],
)
def test_dom_metrics_fail_closed_when_uncertain_or_malformed(change, expected_reason):
    metrics = {**BASE_METRICS, **change}
    assert classify_dom_observation(metrics) == (None, expected_reason)


def test_dom_metrics_reject_missing_or_extra_keys():
    missing = {k: v for k, v in BASE_METRICS.items() if k != "form_count"}
    extra = {**BASE_METRICS, "extra": 0}
    assert classify_dom_observation(missing) == (None, "OBSERVER_DOM_INVALID")
    assert classify_dom_observation(extra) == (None, "OBSERVER_DOM_INVALID")
    assert classify_dom_observation(None) == (None, "OBSERVER_DOM_INVALID")


@pytest.mark.parametrize(
    "snapshot",
    [
        "",
        "   \n\n  ",
        "- img",
        "- form:\n  - img",
        "- document:\n  - form:\n    - generic:\n      - img",
        "- figure:\n  - img",
    ],
)
def test_ax_snapshot_classifies_empty_or_unnamed_containers_absent(snapshot):
    assert classify_accessibility_observation(snapshot) == (
        AVAILABLE_ABSENT,
        "AX_TREE_ABSENT",
    )


@pytest.mark.parametrize(
    ("snapshot", "expected_reason"),
    [
        ('- text: Email address', "AX_TEXT_PRESENT"),
        ('- paragraph: Application form', "AX_TEXT_PRESENT"),
        ('- textbox "Email"', "AX_INTERACTIVE_ROLE_PRESENT"),
        ('- button', "AX_INTERACTIVE_ROLE_PRESENT"),
        ('- checkbox "Agree"', "AX_INTERACTIVE_ROLE_PRESENT"),
        ('- img "Email address"', "AX_ACCESSIBLE_NAME_PRESENT"),
        ('- form "Apply":\n  - img', "AX_ACCESSIBLE_NAME_PRESENT"),
        ('- region "Details"', "AX_ACCESSIBLE_NAME_PRESENT"),
    ],
)
def test_ax_snapshot_classifies_usable_for_roles_names_or_text(snapshot, expected_reason):
    assert classify_accessibility_observation(snapshot) == (
        AVAILABLE_USABLE,
        expected_reason,
    )


@pytest.mark.parametrize(
    ("snapshot", "expected_reason"),
    [
        (None, "OBSERVER_AX_INVALID"),
        (123, "OBSERVER_AX_INVALID"),
        ("x" * (MAX_ARIA_SNAPSHOT_CHARS + 1), "OBSERVER_AX_TOO_LARGE"),
        ("not-a-bullet", "OBSERVER_AX_UNCERTAIN"),
        ("- ", "OBSERVER_AX_UNCERTAIN"),
        ("- text:", "OBSERVER_AX_UNCERTAIN"),
        ("- unknownrole", "OBSERVER_AX_UNCERTAIN"),
        ('- textbox [checked]:', "OBSERVER_AX_UNCERTAIN"),
    ],
    ids=[
        "none", "non-string", "oversized", "missing-bullet",
        "empty-bullet", "empty-text", "unknown-role", "unsupported-attribute",
    ],
)
def test_ax_snapshot_fails_closed_when_malformed_or_uncertain(snapshot, expected_reason):
    assert classify_accessibility_observation(snapshot) == (None, expected_reason)


def test_validate_screenshot_png_bounds():
    valid = custom_rendered_form(width=320, height=180)
    assert validate_screenshot_png(valid) is True
    assert validate_screenshot_png(b"") is False
    assert validate_screenshot_png("not-bytes") is False
    assert validate_screenshot_png(b"JPEG\x00\x01") is False
    assert validate_screenshot_png(b"\x89PNGcorrupt") is False
    assert validate_screenshot_png(b"\x89PNG" + b"0" * MAX_SCREENSHOT_BYTES) is False

    # Oversized dimensions fail closed
    wide = Image.new("RGB", (MAX_SCREENSHOT_DIMENSION + 1, 10), "white")
    buf = BytesIO()
    wide.save(buf, format="PNG")
    assert validate_screenshot_png(buf.getvalue()) is False

    # Exceeds pixel cap even when each side is within dimension cap
    pixels = Image.new("RGB", (2400, 2000), "white")
    pbuf = BytesIO()
    pixels.save(pbuf, format="PNG")
    assert validate_screenshot_png(pbuf.getvalue()) is False


def test_validate_rendered_form_observation_enforces_invariants():
    png = custom_rendered_form(width=200, height=100)
    good_absent = RenderedFormObservation(
        dom_available=AVAILABLE_ABSENT,
        accessibility_available=AVAILABLE_ABSENT,
        screenshot_png=png,
        status=STATUS_OBSERVED,
        reason="OBSERVED_STRUCTURED_SOURCES_ABSENT",
    )
    assert validate_rendered_form_observation(good_absent) == good_absent

    good_uncertain = RenderedFormObservation(
        dom_available=None,
        accessibility_available=None,
        screenshot_png=None,
        status=STATUS_UNCERTAIN,
        reason="OBSERVER_SCRIPT_PRESENT",
    )
    assert validate_rendered_form_observation(good_uncertain) == good_uncertain

    # Rejects contradictory / invalid objects
    assert validate_rendered_form_observation(None) is None
    assert validate_rendered_form_observation({}) is None
    assert validate_rendered_form_observation(
        RenderedFormObservation(
            dom_available=AVAILABLE_USABLE,
            accessibility_available=AVAILABLE_ABSENT,
            screenshot_png=png,
            status=STATUS_OBSERVED,
            reason="OBSERVED_SOURCE_DATA_AVAILABLE",
        )
    ) is None
    assert validate_rendered_form_observation(
        RenderedFormObservation(
            dom_available=AVAILABLE_ABSENT,
            accessibility_available=None,
            screenshot_png=None,
            status=STATUS_UNCERTAIN,
            reason="OBSERVER_UNCERTAIN",
        )
    ) is None
    assert validate_rendered_form_observation(
        RenderedFormObservation(
            dom_available=None,
            accessibility_available=None,
            screenshot_png=None,
            status=STATUS_UNOBSERVED,
            reason="lowercase bad reason",
        )
    ) is None
    assert validate_rendered_form_observation(
        RenderedFormObservation(
            dom_available=AVAILABLE_ABSENT,
            accessibility_available=AVAILABLE_ABSENT,
            screenshot_png=b"not-a-png",
            status=STATUS_OBSERVED,
            reason="OBSERVED_STRUCTURED_SOURCES_ABSENT",
        )
    ) is None


def test_observe_rendered_form_rejects_bad_html_and_propagates_control_errors():
    assert observe_rendered_form(b"").reason == "OBSERVER_HTML_EMPTY"
    assert observe_rendered_form(None).reason == "OBSERVER_HTML_INVALID"
    assert observe_rendered_form(b"\xff\xfe").reason == "OBSERVER_HTML_INVALID"
    assert observe_rendered_form(
        b"a" * (MAX_OBSERVE_HTML_BYTES + 1),
    ).reason == "OBSERVER_HTML_TOO_LARGE"
    assert observe_rendered_form(
        "<form></form>", timeout_ms=0,
    ).reason == "OBSERVER_TIMEOUT_INVALID"

    with pytest.raises(OperationCancelled):
        observe_rendered_form(
            "<form></form>",
            check=lambda: (_ for _ in ()).throw(OperationCancelled("cancel")),
        )
    with pytest.raises(OperationTimedOut):
        observe_rendered_form(
            "<form></form>",
            check=lambda: (_ for _ in ()).throw(OperationTimedOut("timeout")),
        )
