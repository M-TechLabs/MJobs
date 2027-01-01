"""Bounded, offline rendered DOM/accessibility observation for form review.

This module renders already-fetched application form HTML inside a strict,
zero-network, script-disabled headless Chromium context solely to observe
whether usable information exists in the rendered DOM or accessibility tree.
It never fetches remote URLs, executes page scripts, fills controls, mutates
state, or authorizes submission.

When both rendered structured sources and static metadata are explicitly
observed absent and ``capture_screenshot=True``, a single bounded PNG
screenshot of the sole visible ``<form>`` element is returned in memory for
review-only OCR fallback. Anything uncertain, incomplete, script-dependent,
blocked, challenge-bearing, or malformed fails closed to ``None``
(unobserved -> ``MANUAL_REVIEW_REQUIRED``).
"""
from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import math
import re
import time

from PIL import Image, UnidentifiedImageError

from services.applications.controlled_dry_run import ControlledDryRunError
from services.applications.form_analysis import call_bounded_browser_operation
from workers.operations import (
    OperationCancelled,
    OperationControlUnavailable,
    OperationTimedOut,
)


AVAILABLE_USABLE = "USABLE"
AVAILABLE_ABSENT = "ABSENT"
STATUS_OBSERVED = "OBSERVED"
STATUS_UNCERTAIN = "UNCERTAIN"
STATUS_UNOBSERVED = "UNOBSERVED"

MAX_OBSERVE_HTML_BYTES = 2 * 1024 * 1024
MAX_SCREENSHOT_BYTES = 8 * 1024 * 1024
MAX_SCREENSHOT_DIMENSION = 2400
MAX_SCREENSHOT_PIXELS = 4_000_000
MAX_ARIA_SNAPSHOT_CHARS = 256 * 1024
MAX_OBSERVE_TIMEOUT_MS = 10_000
DEFAULT_OBSERVE_TIMEOUT_MS = 5_000
DEFAULT_VIEWPORT = {"width": 1200, "height": 800}
SYNTHETIC_ORIGIN = "http://mjobs-form-observer.invalid/"

_SANDBOX_CSP = (
    "default-src 'none'; "
    "img-src data:; "
    "style-src 'unsafe-inline'; "
    "script-src 'none'; "
    "font-src 'none'; "
    "connect-src 'none'; "
    "form-action 'none'; "
    "base-uri 'none'; "
    "frame-src 'none'; "
    "object-src 'none'; "
    "media-src 'none'; "
    "worker-src 'none'"
)
_CONTROL_ERRORS = (
    OperationCancelled,
    OperationControlUnavailable,
    OperationTimedOut,
    ControlledDryRunError,
)
_SAFE_REASON = re.compile(r"[A-Z][A-Z0-9_]{0,79}\Z")
_METRIC_BOOL_KEYS = frozenset({"has_visible_text"})
_METRIC_INT_KEYS = frozenset({
    "visible_controls",
    "total_controls",
    "visible_text_nodes",
    "script_count",
    "embedded_count",
    "form_count",
    "custom_visual_count",
    "challenge_count",
    "shadow_host_count",
    "incomplete_resource_count",
})
_METRIC_KEYS = _METRIC_BOOL_KEYS | _METRIC_INT_KEYS

_STRUCTURAL_AX_ROLES = frozenset({
    "document", "form", "generic", "group", "main", "region", "section",
    "article", "complementary", "banner", "contentinfo", "navigation",
    "list", "listitem", "table", "row", "rowgroup", "cell", "img", "figure",
    "separator", "presentation", "none", "paragraph", "heading", "canvas",
})
_INTERACTIVE_AX_ROLES = frozenset({
    "textbox", "searchbox", "combobox", "listbox", "option", "checkbox",
    "radio", "radiogroup", "switch", "spinbutton", "slider", "button",
    "link", "menubar", "menu", "menuitem", "tab", "tabpanel", "tree",
    "treeitem", "gridcell", "alert", "status", "dialog", "alertdialog",
})
_AX_LINE_PATTERN = re.compile(
    r"^(?P<role>[a-z][a-z0-9_-]*)"
    r"(?:\s+(?P<name>\"(?:\\.|[^\"\\])*\"))?"
    r"(?P<colon>:(?:\s*(?P<text>.+))?)?\Z"
)

_DOM_METRICS_SCRIPT = r"""body => {
  const doc = body.ownerDocument;
  const view = doc.defaultView;
  const visible = el => {
    if (!el || el.nodeType !== 1 || !view) return false;
    const style = view.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const controlSelector = [
    'input:not([type="hidden"])',
    'select',
    'textarea',
    'button',
    '[role="textbox"]',
    '[role="combobox"]',
    '[role="checkbox"]',
    '[role="radio"]',
    '[role="listbox"]',
    '[role="button"]',
    '[contenteditable]:not([contenteditable="false"])',
  ].join(', ');
  const allControls = Array.from(doc.querySelectorAll(controlSelector));
  const visibleControls = allControls.filter(visible).length;
  const hasVisibleText = String(body.innerText || '').trim().length > 0;
  const visibleTextNodes = Array.from(
    doc.querySelectorAll('label, legend, h1, h2, h3, h4, h5, h6, p, span, div')
  ).filter(
    el => el.children.length === 0 && visible(el) && String(el.textContent || '').trim().length > 0
  ).length;
  const scriptCount = doc.querySelectorAll('script').length;
  const embeddedCount = doc.querySelectorAll(
    'iframe, frame, object, embed, applet, portal'
  ).length;
  const formCount = doc.querySelectorAll('form').length;
  const customVisualCount = Array.from(
    doc.querySelectorAll('form canvas, form img, form svg, form picture')
  ).filter(visible).length;
  const challengeCount = doc.querySelectorAll(
    '[class*="captcha" i], [id*="captcha" i], [class*="turnstile" i], ' +
    '[id*="turnstile" i], [class*="recaptcha" i], [class*="hcaptcha" i], ' +
    '[class*="cf-chl" i], [data-sitekey]'
  ).length;
  const shadowHostCount = Array.from(doc.querySelectorAll('*')).filter(
    el => Boolean(el.shadowRoot)
  ).length;
  const brokenImages = Array.from(doc.querySelectorAll('img')).filter(
    img => !img.complete || img.naturalWidth === 0
  ).length;
  const externalResources = Array.from(
    doc.querySelectorAll('link[rel~="stylesheet" i][href], [src], [srcset]')
  ).filter(el => {
    for (const attr of ['href', 'src', 'srcset']) {
      const value = el.getAttribute(attr);
      if (value && !/^data:/i.test(value.trim())) return true;
    }
    return false;
  }).length;
  return {
    visible_controls: visibleControls,
    total_controls: allControls.length,
    has_visible_text: hasVisibleText,
    visible_text_nodes: visibleTextNodes,
    script_count: scriptCount,
    embedded_count: embeddedCount,
    form_count: formCount,
    custom_visual_count: customVisualCount,
    challenge_count: challengeCount,
    shadow_host_count: shadowHostCount,
    incomplete_resource_count: brokenImages + externalResources,
  };
}"""


@dataclass(frozen=True)
class RenderedFormObservation:
    """Value-free result of observing rendered DOM and accessibility trees."""

    dom_available: str | None = None
    accessibility_available: str | None = None
    screenshot_png: bytes | None = None
    status: str = STATUS_UNOBSERVED
    reason: str = "OBSERVER_UNAVAILABLE"


def _uncertain(reason: str) -> RenderedFormObservation:
    safe_reason = (
        reason if isinstance(reason, str) and _SAFE_REASON.fullmatch(reason)
        else "OBSERVER_UNCERTAIN"
    )
    return RenderedFormObservation(
        dom_available=None,
        accessibility_available=None,
        screenshot_png=None,
        status=STATUS_UNCERTAIN,
        reason=safe_reason,
    )


def _remaining_ms(deadline: float, check=None) -> int:
    if check is not None:
        check()
    remaining_seconds = deadline - time.monotonic()
    caller_remaining = getattr(check, "remaining_seconds", None) if check is not None else None
    if callable(caller_remaining):
        remaining_seconds = min(remaining_seconds, float(caller_remaining()))
    if not math.isfinite(remaining_seconds) or remaining_seconds <= 0:
        raise OperationTimedOut("Rendered form observation deadline expired")
    return max(1, min(MAX_OBSERVE_TIMEOUT_MS, int(remaining_seconds * 1000)))


def _decode_bounded_html(html) -> tuple[str | None, str | None]:
    if isinstance(html, bytes):
        raw = html
    elif isinstance(html, str):
        try:
            raw = html.encode("utf-8")
        except UnicodeEncodeError:
            return None, "OBSERVER_HTML_INVALID"
    else:
        return None, "OBSERVER_HTML_INVALID"
    if not raw:
        return None, "OBSERVER_HTML_EMPTY"
    if len(raw) > MAX_OBSERVE_HTML_BYTES:
        return None, "OBSERVER_HTML_TOO_LARGE"
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "OBSERVER_HTML_INVALID"


def classify_dom_observation(metrics) -> tuple[str | None, str]:
    """Classify value-free DOM aggregate metrics into USABLE, ABSENT, or None."""
    if type(metrics) is not dict or set(metrics) != _METRIC_KEYS:
        return None, "OBSERVER_DOM_INVALID"
    for key in _METRIC_BOOL_KEYS:
        if type(metrics[key]) is not bool:
            return None, "OBSERVER_DOM_INVALID"
    for key in _METRIC_INT_KEYS:
        value = metrics[key]
        if type(value) is not int or value < 0:
            return None, "OBSERVER_DOM_INVALID"
    if metrics["challenge_count"] > 0:
        return None, "OBSERVER_CHALLENGE_DETECTED"
    if metrics["script_count"] > 0:
        return None, "OBSERVER_SCRIPT_PRESENT"
    if metrics["embedded_count"] > 0:
        return None, "OBSERVER_EMBEDDED_CONTENT"
    if metrics["shadow_host_count"] > 0:
        return None, "OBSERVER_SHADOW_DOM_PRESENT"
    if metrics["incomplete_resource_count"] > 0:
        return None, "OBSERVER_EXTERNAL_RESOURCE_BLOCKED"
    if (metrics["visible_controls"] > 0
            or metrics["has_visible_text"]
            or metrics["visible_text_nodes"] > 0):
        return AVAILABLE_USABLE, "DOM_TEXT_OR_CONTROLS_PRESENT"
    if metrics["total_controls"] > 0:
        return None, "OBSERVER_HIDDEN_CONTROLS_PRESENT"
    return AVAILABLE_ABSENT, "DOM_TEXT_AND_CONTROLS_ABSENT"


def classify_accessibility_observation(snapshot) -> tuple[str | None, str]:
    """Classify a Playwright aria_snapshot YAML string into USABLE, ABSENT, or None.

    Never retains or returns snapshot text. Unrecognized lines or oversized
    snapshots fail closed to ``None`` so uncertain states hold for review.
    """
    if type(snapshot) is not str:
        return None, "OBSERVER_AX_INVALID"
    if len(snapshot) > MAX_ARIA_SNAPSHOT_CHARS:
        return None, "OBSERVER_AX_TOO_LARGE"
    usable_reason = None
    for raw_line in snapshot.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith("- "):
            return None, "OBSERVER_AX_UNCERTAIN"
        entry = line[2:].strip()
        if not entry:
            return None, "OBSERVER_AX_UNCERTAIN"
        if entry.startswith("text:"):
            if not entry[5:].strip():
                return None, "OBSERVER_AX_UNCERTAIN"
            reason = "AX_TEXT_PRESENT"
        else:
            match = _AX_LINE_PATTERN.fullmatch(entry)
            if match is None:
                return None, "OBSERVER_AX_UNCERTAIN"
            role = match.group("role")
            if role not in _STRUCTURAL_AX_ROLES and role not in _INTERACTIVE_AX_ROLES:
                return None, "OBSERVER_AX_UNCERTAIN"
            name = match.group("name")
            inline_text = match.group("text")
            if inline_text is not None and inline_text.strip():
                reason = "AX_TEXT_PRESENT"
            elif role in _INTERACTIVE_AX_ROLES:
                reason = "AX_INTERACTIVE_ROLE_PRESENT"
            elif name is not None and name != '""':
                reason = "AX_ACCESSIBLE_NAME_PRESENT"
            else:
                reason = None
        if usable_reason is None and reason is not None:
            usable_reason = reason
    if usable_reason is not None:
        return AVAILABLE_USABLE, usable_reason
    return AVAILABLE_ABSENT, "AX_TREE_ABSENT"


def validate_screenshot_png(png_bytes) -> bool:
    """Validate bounded single-frame PNG screenshot bytes without retaining them."""
    if type(png_bytes) is not bytes or not png_bytes:
        return False
    if len(png_bytes) > MAX_SCREENSHOT_BYTES or not png_bytes.startswith(b"\x89PNG"):
        return False
    try:
        with Image.open(BytesIO(png_bytes)) as image:
            if image.format != "PNG":
                return False
            if getattr(image, "n_frames", 1) != 1:
                return False
            width, height = image.size
            if (type(width) is not int or type(height) is not int
                    or not 1 <= width <= MAX_SCREENSHOT_DIMENSION
                    or not 1 <= height <= MAX_SCREENSHOT_DIMENSION
                    or width * height > MAX_SCREENSHOT_PIXELS):
                return False
            image.load()
            return True
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return False


def validate_rendered_form_observation(observation) -> RenderedFormObservation | None:
    """Validate an observation object from an injected or default observer."""
    if not isinstance(observation, RenderedFormObservation):
        return None
    if observation.status not in (STATUS_OBSERVED, STATUS_UNCERTAIN, STATUS_UNOBSERVED):
        return None
    if type(observation.reason) is not str or not _SAFE_REASON.fullmatch(observation.reason):
        return None
    if observation.dom_available not in (None, AVAILABLE_USABLE, AVAILABLE_ABSENT):
        return None
    if observation.accessibility_available not in (None, AVAILABLE_USABLE, AVAILABLE_ABSENT):
        return None
    if observation.status != STATUS_OBSERVED:
        if (observation.dom_available is not None
                or observation.accessibility_available is not None
                or observation.screenshot_png is not None):
            return None
        return observation
    screenshot = observation.screenshot_png
    if screenshot is not None:
        if (observation.dom_available != AVAILABLE_ABSENT
                or observation.accessibility_available != AVAILABLE_ABSENT
                or not validate_screenshot_png(screenshot)):
            return None
    return observation


def observe_rendered_form(
    html,
    *,
    capture_screenshot: bool = False,
    check=None,
    timeout_ms: int | None = None,
) -> RenderedFormObservation:
    """Render fetched HTML offline and observe DOM/AX availability safely.

    Never executes page scripts or accesses external network resources. Only
    captures a bounded PNG screenshot of the sole visible ``<form>`` when both
    DOM and accessibility tree are explicitly observed ``ABSENT`` and
    ``capture_screenshot`` is literal ``True``.
    """
    decoded_html, decode_error = _decode_bounded_html(html)
    if decode_error is not None:
        return _uncertain(decode_error)

    timeout = DEFAULT_OBSERVE_TIMEOUT_MS if timeout_ms is None else timeout_ms
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0):
        return _uncertain("OBSERVER_TIMEOUT_INVALID")
    budget_seconds = min(float(timeout), float(MAX_OBSERVE_TIMEOUT_MS)) / 1000.0
    deadline = time.monotonic() + budget_seconds
    _remaining_ms(deadline, check)

    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return _uncertain("OBSERVER_BACKEND_UNAVAILABLE")

    blocked_requests = 0
    visited: list[str] = []
    browser = None
    context = None
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                args=["--disable-gpu"],
                timeout=_remaining_ms(deadline, check),
            )
            try:
                context = browser.new_context(
                    viewport=dict(DEFAULT_VIEWPORT),
                    java_script_enabled=False,
                    service_workers="block",
                    accept_downloads=False,
                )
                page = context.new_page()

                def local_only(route):
                    nonlocal blocked_requests
                    request = route.request
                    if (request.url == SYNTHETIC_ORIGIN
                            and request.method == "GET"
                            and request.is_navigation_request()
                            and request.frame == page.main_frame
                            and request.redirected_from is None
                            and not visited):
                        visited.append(request.url)
                        route.fulfill(
                            status=200,
                            content_type="text/html; charset=utf-8",
                            body=decoded_html,
                            headers={"Content-Security-Policy": _SANDBOX_CSP},
                        )
                    else:
                        blocked_requests += 1
                        route.abort()

                context.route("**/*", local_only)
                step_timeout = _remaining_ms(deadline, check)
                page.set_default_timeout(step_timeout)
                page.set_default_navigation_timeout(step_timeout)
                page.goto(
                    SYNTHETIC_ORIGIN,
                    wait_until="load",
                    timeout=_remaining_ms(deadline, check),
                )
                _remaining_ms(deadline, check)

                if (blocked_requests > 0
                        or context.pages != [page]
                        or len(page.frames) != 1
                        or page.url != SYNTHETIC_ORIGIN
                        or visited != [SYNTHETIC_ORIGIN]):
                    return _uncertain(
                        "OBSERVER_EXTERNAL_RESOURCE_BLOCKED"
                        if blocked_requests > 0
                        else "OBSERVER_FRAME_UNSUPPORTED"
                    )

                metrics = call_bounded_browser_operation(
                    page,
                    page.locator("body"),
                    "evaluate",
                    _DOM_METRICS_SCRIPT,
                    check=check,
                )
                dom_available, dom_reason = classify_dom_observation(metrics)
                if dom_available is None:
                    return _uncertain(dom_reason)

                snapshot = page.locator("body").aria_snapshot(
                    timeout=_remaining_ms(deadline, check),
                )
                accessibility_available, ax_reason = classify_accessibility_observation(
                    snapshot,
                )
                if accessibility_available is None:
                    return _uncertain(ax_reason)

                screenshot_png = None
                reason = (
                    "OBSERVED_SOURCE_DATA_AVAILABLE"
                    if AVAILABLE_USABLE in (dom_available, accessibility_available)
                    else "OBSERVED_STRUCTURED_SOURCES_ABSENT"
                )
                if (capture_screenshot is True
                        and dom_available == AVAILABLE_ABSENT
                        and accessibility_available == AVAILABLE_ABSENT):
                    if metrics["form_count"] != 1:
                        return _uncertain("OBSERVER_FORM_BOUNDARY_AMBIGUOUS")
                    if not metrics["custom_visual_count"]:
                        return _uncertain("OBSERVER_SCREENSHOT_EMPTY")
                    form_locator = page.locator("form").first
                    box = form_locator.bounding_box(
                        timeout=_remaining_ms(deadline, check),
                    )
                    if (not isinstance(box, dict)
                            or not all(
                                isinstance(box.get(axis), (int, float))
                                and not isinstance(box.get(axis), bool)
                                and math.isfinite(box[axis])
                                for axis in ("width", "height")
                            )
                            or box["width"] < 1 or box["height"] < 1):
                        return _uncertain("OBSERVER_SCREENSHOT_EMPTY")
                    if (box["width"] > MAX_SCREENSHOT_DIMENSION
                            or box["height"] > MAX_SCREENSHOT_DIMENSION
                            or box["width"] * box["height"] > MAX_SCREENSHOT_PIXELS):
                        return _uncertain("OBSERVER_SCREENSHOT_TOO_LARGE")
                    raw_png = form_locator.screenshot(
                        type="png",
                        animations="disabled",
                        timeout=_remaining_ms(deadline, check),
                    )
                    if not validate_screenshot_png(raw_png):
                        return _uncertain("OBSERVER_SCREENSHOT_INVALID")
                    screenshot_png = raw_png

                _remaining_ms(deadline, check)
                return RenderedFormObservation(
                    dom_available=dom_available,
                    accessibility_available=accessibility_available,
                    screenshot_png=screenshot_png,
                    status=STATUS_OBSERVED,
                    reason=reason,
                )
            finally:
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass
                if browser is not None:
                    try:
                        browser.close()
                    except Exception:
                        pass
    except _CONTROL_ERRORS:
        raise
    except Exception:
        return _uncertain("OBSERVER_EXECUTION_FAILED")
