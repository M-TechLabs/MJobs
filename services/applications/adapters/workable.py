"""Review-first route and form metadata boundary for Workable applications.

This adapter recognizes public Workable job routes and reuses the shared
value-free form analyzer. Challenge widgets are refused before metadata or
control-state reads, and unknown prompts, ARIA read-only controls, transformed
clipping containers, or challenge-protected controls require manual review.
It has no live form action, upload, confirmation, or submission path.
"""
from __future__ import annotations

import re
import ipaddress
from collections.abc import Mapping
from urllib.parse import urlsplit

from services.applications.adapters.lever import _known_contact_field
from services.applications.adapters.greenhouse import (
    GreenhouseApplicationAdapter, fixture_receipt_path, owned_fixture_review_required,
)
from services.applications.form_analysis import (
    analyze_form_page, call_bounded_browser_operation, count_page_selector,
)
from workers.operations import (
    OperationCancelled, OperationControlUnavailable, OperationTimedOut,
)

_FIXTURE_PATH = re.compile(r"/ats/native/workable/[A-Za-z0-9_-]{1,80}(?:/confirmation)?\Z")


def _require_owned_fixture(page):
    """Limit Workable fixture interactions to explicitly named loopback pages."""
    try:
        parsed = urlsplit(page.url)
        host = parsed.hostname
        loopback = host == "localhost"
        if host:
            try:
                loopback = loopback or ipaddress.ip_address(host).is_loopback
            except ValueError:
                pass
    except (AttributeError, ValueError):
        parsed, loopback = None, False
    if (parsed is None or parsed.scheme != "http" or not loopback
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or not _FIXTURE_PATH.fullmatch(parsed.path)):
        raise ValueError("WORKABLE_OWNED_FIXTURE_REQUIRED")


_WORKABLE_HOST = "apply.workable.com"
_TENANT = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}\Z", re.I | re.ASCII)
_REQUISITION = re.compile(r"[a-z0-9][a-z0-9_-]{4,39}\Z", re.I | re.ASCII)
_CHALLENGE_MARKERS = re.compile(
    r"\b(captcha|recaptcha|hcaptcha|turnstile|challenge|cloudflare|bot verification|human verification)\b",
    re.I,
)
_CHALLENGE_SELECTOR = (
    'iframe[src*="captcha" i], iframe[title*="captcha" i], '
    'iframe[src*="challenge" i], iframe[title*="challenge" i], '
    '[class*="captcha" i], [id*="captcha" i], [name*="captcha" i], '
    'iframe[src*="turnstile" i], iframe[src*="challenges.cloudflare.com" i], '
    '[class*="turnstile" i], [id*="turnstile" i], '
    '[class*="cf-chl-" i], [id*="cf-chl-" i], [data-cf-chl], '
    '[class*="challenge" i], [id*="challenge" i], [data-sitekey]'
)
_INTERACTIVE_INPUT_TYPES = {
    "text", "email", "tel", "url", "search", "number", "date",
    "datetime-local", "time", "month", "week", "checkbox", "radio", "password",
}
_CONTROL_INTERACTIVITY_SCRIPT = r"""nodes => nodes.map(node => {
  const tag = node.tagName.toLowerCase();
  const inputType = tag === 'input'
    ? (node.getAttribute('type') || 'text').toLowerCase()
    : null;
  const normalized = value => {
    if (value === null) return null;
    const result = String(value).replace(/\s+/g, ' ').trim();
    return result || null;
  };
  const rect = node.getBoundingClientRect();
  const viewport = window.visualViewport;
  const viewportLeft = viewport ? viewport.offsetLeft : 0;
  const viewportTop = viewport ? viewport.offsetTop : 0;
  const viewportRight = viewportLeft + (viewport ? viewport.width : document.documentElement.clientWidth);
  const viewportBottom = viewportTop + (viewport ? viewport.height : document.documentElement.clientHeight);
  let visible = node.getClientRects().length > 0
    && rect.width > 0 && rect.height > 0
    && rect.left >= viewportLeft && rect.top >= viewportTop
    && rect.right <= viewportRight && rect.bottom <= viewportBottom;
  const ancestors = [];
  for (let current = node; current; current = current.parentElement) ancestors.push(current);
  const styles = ancestors.map(current => getComputedStyle(current));
  const hasNonIdentityTransform = style => (
    style.transform !== 'none' || !['none', '1'].includes(style.scale)
    || !['none', '0deg'].includes(style.rotate)
    || !['none', '0px'].includes(style.translate)
    || !['1', 'normal'].includes(style.zoom)
  );
  for (let index = 0; index < ancestors.length; index += 1) {
    const ancestor = ancestors[index];
    const style = styles[index];
    if (ancestor.hidden || ancestor.getAttribute('aria-hidden') === 'true'
        || ancestor.getAttribute('aria-disabled') === 'true'
        || style.display === 'none' || style.visibility === 'hidden'
        || style.visibility === 'collapse' || style.contentVisibility === 'hidden'
        || Number(style.opacity) === 0 || style.pointerEvents === 'none'
        || style.clipPath !== 'none' || style.clip !== 'auto'
        || style.maskImage !== 'none' || style.filter !== 'none') {
      visible = false;
    }
    if (visible && index > 0) {
      const clipsX = ['hidden', 'clip', 'scroll', 'auto'].includes(style.overflowX);
      const clipsY = ['hidden', 'clip', 'scroll', 'auto'].includes(style.overflowY);
      if (clipsX || clipsY) {
        let transformedClip = false;
        for (let transformIndex = index; transformIndex < styles.length; transformIndex += 1) {
          if (hasNonIdentityTransform(styles[transformIndex])) {
            transformedClip = true;
            break;
          }
        }
        if (transformedClip) {
          // Client rects and clientWidth/Height use different coordinate spaces
          // under a transform; fail closed instead of guessing visibility.
          visible = false;
        } else {
          const ancestorRect = ancestor.getBoundingClientRect();
          const clipLeft = ancestorRect.left + ancestor.clientLeft;
          const clipTop = ancestorRect.top + ancestor.clientTop;
          const clipRight = clipLeft + ancestor.clientWidth;
          const clipBottom = clipTop + ancestor.clientHeight;
          if ((clipsX && (rect.left < clipLeft || rect.right > clipRight))
              || (clipsY && (rect.top < clipTop || rect.bottom > clipBottom))) {
            visible = false;
          }
        }
      }
    }
  }
  if (visible) {
    const samplePoints = [0.25, 0.5, 0.75];
    for (const xFraction of samplePoints) {
      for (const yFraction of samplePoints) {
        const hit = document.elementFromPoint(
          rect.left + rect.width * xFraction,
          rect.top + rect.height * yFraction
        );
        if (!hit || (hit !== node && !node.contains(hit))) {
          visible = false;
          break;
        }
      }
      if (!visible) break;
    }
  }
  const interactiveTypes = new Set([
    'text', 'email', 'tel', 'url', 'search', 'number', 'date',
    'datetime-local', 'time', 'month', 'week', 'checkbox', 'radio', 'password'
  ]);
  let ariaReadonly = false;
  for (let current = node; current; current = current.parentElement) {
    const value = current.getAttribute('aria-readonly');
    if (value !== null && String(value).trim().toLowerCase() !== 'false') {
      ariaReadonly = true;
      break;
    }
  }
  const inert = node.closest('[inert]') !== null;
  const interactive = !inert && (tag === 'select' || tag === 'textarea'
    || (tag === 'input' && interactiveTypes.has(inputType)));
  const editable = !inert && !ariaReadonly && !node.matches(':disabled')
    && !((tag === 'input' || tag === 'textarea') && node.readOnly);
  return {
    tag,
    input_type: inputType,
    name: normalized(node.getAttribute('name')),
    id: normalized(node.getAttribute('id')),
    visible,
    editable,
    interactive
  };
})"""

_BUDGETED_CONTROL_INTERACTIVITY_SCRIPT = (
    "form => { const nodes = []; "
    "const visit = root => { "
    "for (const node of root.querySelectorAll('input, select, textarea')) nodes.push(node); "
    "for (const element of root.querySelectorAll('*')) "
    "if (element.shadowRoot) visit(element.shadowRoot); }; "
    "visit(form); return (" + _CONTROL_INTERACTIVITY_SCRIPT + ")(nodes); }"
)


class WorkableApplicationAdapter:
    """Recognize Workable job routes and inspect forms without acting on them."""

    provider = "workable"

    # Owned-fixture actions this adapter claims; kept out of capabilities() so the
    # frozen seven-key confidence contract (adapter_confidence.py) stays unchanged.
    owned_fixture_actions = frozenset({"field_fill", "confirmation"})

    def capabilities(self) -> dict[str, bool]:
        """Declare only route and review behavior implemented in this slice."""
        return {
            "route_normalization": True,
            "form_metadata_extraction": True,
            "human_review_for_uncertainty": True,
            "mock_fixture_upload": True,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        }

    def analyze_page(self, page, *, check=None) -> dict:
        """Analyze value-free controls and detect common embedded challenge widgets."""
        if check is not None:
            check()
        try:
            challenge_count = count_page_selector(
                page, _CHALLENGE_SELECTOR, check=check
            )
        except (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
            # Preserve durable stop/control failures instead of returning form metadata.
            raise
        except Exception:
            if check is not None:
                check()
            return {"status": "UNKNOWN", "reason": "CHALLENGE_CHECK_UNAVAILABLE", "fields": []}
        if check is not None:
            check()
        if challenge_count:
            return {"status": "UNKNOWN", "reason": "CHALLENGE_PROTECTED_FORM", "fields": []}
        if check is not None:
            check()
        if check is not None:
            analysis = analyze_form_page(page, check=check)
        else:
            analysis = analyze_form_page(page)
        if analysis.get("status") != "PASS":
            return analysis
        if check is not None:
            check()
        try:
            if check is not None:
                control_states = call_bounded_browser_operation(
                    page, page.locator("form"), "evaluate",
                    _BUDGETED_CONTROL_INTERACTIVITY_SCRIPT, check=check,
                )
            else:
                control_states = page.locator(
                    "form input, form select, form textarea"
                ).evaluate_all(_CONTROL_INTERACTIVITY_SCRIPT)
        except (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
            # Preserve durable stop/control failures instead of returning form metadata.
            raise
        except Exception:
            if check is not None:
                check()
            return {"status": "UNKNOWN", "reason": "CONTROL_INTERACTIVITY_UNAVAILABLE", "fields": []}
        if check is not None:
            check()
        fields = analysis.get("fields")
        if not isinstance(fields, list) or not isinstance(control_states, list) \
                or len(fields) != len(control_states):
            return {"status": "UNKNOWN", "reason": "CONTROL_INTERACTIVITY_COUNT_CHANGED", "fields": []}
        enriched_fields = []
        for field, state in zip(fields, control_states):
            if not isinstance(field, Mapping) or not isinstance(state, Mapping):
                return {"status": "UNKNOWN", "reason": "CONTROL_INTERACTIVITY_METADATA_INVALID", "fields": []}
            field_type = field.get("input_type")
            if isinstance(field_type, str):
                field_type = field_type.casefold()
            identity = (
                field.get("tag") == state.get("tag")
                and field_type == state.get("input_type")
                and field.get("name") == state.get("name")
                and field.get("id") == state.get("id")
            )
            if not identity:
                return {"status": "UNKNOWN", "reason": "FORM_CONTROL_METADATA_CHANGED", "fields": []}
            if any(type(state.get(key)) is not bool
                   for key in ("visible", "editable", "interactive")):
                return {"status": "UNKNOWN", "reason": "CONTROL_INTERACTIVITY_METADATA_INVALID", "fields": []}
            enriched = dict(field)
            enriched.update({key: state[key] for key in ("visible", "editable", "interactive")})
            enriched_fields.append(enriched)
        result = dict(analysis)
        result["fields"] = enriched_fields
        return result

    def normalize_route(self, route: Mapping) -> dict | None:
        """Normalize an allowlisted Workable posting URL or reject it."""
        if not isinstance(route, Mapping):
            return None
        provider = route.get("provider")
        url = route.get("url")
        if (not isinstance(provider, str) or not provider.isascii()
                or provider.casefold() != self.provider):
            return None
        if not isinstance(url, str) or not url or len(url) > 2048:
            return None
        if any(ord(character) <= 0x20 or ord(character) == 0x7f for character in url):
            return None
        try:
            parsed = urlsplit(url)
            if not parsed.netloc.isascii() or not parsed.path.isascii():
                return None
            port = parsed.port
        except ValueError:
            return None
        if (parsed.scheme.casefold() != "https"
                or (parsed.hostname or "").casefold() != _WORKABLE_HOST
                or parsed.username is not None or parsed.password is not None
                or port is not None or parsed.fragment):
            return None

        parts = parsed.path.split("/")
        if len(parts) == 5 and parts[-1] == "":
            parts = parts[:-1]
        if len(parts) != 4 or parts[0] != "" or parts[2] != "j":
            return None
        tenant, requisition = parts[1], parts[3]
        if not _TENANT.fullmatch(tenant) or not _REQUISITION.fullmatch(requisition):
            return None
        tenant, requisition = tenant.casefold(), requisition.casefold()
        supplied_tenant = route.get("tenant")
        supplied_requisition = route.get("requisition")
        if supplied_tenant is not None and (
                not isinstance(supplied_tenant, str)
                or not supplied_tenant.isascii()
                or supplied_tenant.casefold() != tenant):
            return None
        if supplied_requisition is not None and (
                not isinstance(supplied_requisition, str)
                or not supplied_requisition.isascii()
                or supplied_requisition.casefold() != requisition):
            return None
        return {
            "provider": self.provider,
            "tenant": tenant,
            "requisition": requisition,
            "url": f"https://{_WORKABLE_HOST}/{tenant}/j/{requisition}",
        }

    def validate_page(self, page, analysis=None, *, check=None) -> dict:
        """Validate a reviewed Workable form without exposing entered values."""
        if check is not None:
            check()
        current = self.analyze_page(page, check=check)
        if analysis is not None and current != analysis:
            return {"status": "UNKNOWN", "reason": "FORM_CHANGED"}
        if self._review_required_for_page(page, current):
            return {"status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW"}
        if check is not None:
            check()
        try:
            validity = call_bounded_browser_operation(
                page, page.locator("form"), "evaluate",
                'form => Array.from(form.querySelectorAll('
                '\'input:not([type="file"]), select, textarea\')).map(node => ({'
                "validates: Boolean(node.willValidate), "
                "valid: Boolean(node.validity && node.validity.valid)"
                "}))",
                check=check,
            )
        except (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
            raise
        except Exception:
            if check is not None:
                check()
            return {"status": "UNKNOWN", "reason": "FORM_VALIDATION_UNAVAILABLE"}
        if check is not None:
            check()
        non_file_fields = [field for field in current["fields"]
                           if (field.get("input_type") or "").casefold() != "file"]
        if not isinstance(validity, list) or len(validity) != len(non_file_fields):
            return {"status": "UNKNOWN", "reason": "FORM_CONTROL_COUNT_CHANGED"}
        if any(not isinstance(item, Mapping)
               or set(item.keys()) != {"validates", "valid"}
               or type(item.get("validates")) is not bool
               or type(item.get("valid")) is not bool
               or (item["validates"] and not item["valid"])
               for item in validity):
            return {"status": "REVIEW_REQUIRED", "reason": "FORM_FIELDS_INVALID"}
        return {"status": "PASS", "reason": None}

    def fill_mock_fixture_fields(self, page, analysis, approved_values, *, check=None):
        """Fill exact, reviewed ordinary controls on a local Workable fixture."""
        if check is not None:
            check()
        _require_owned_fixture(page)
        current = self.analyze_page(page, check=check)
        if current != analysis or owned_fixture_review_required(self, current):
            raise ValueError("WORKABLE_FORM_REQUIRES_HUMAN_REVIEW")
        fields = current.get("fields")
        if not isinstance(approved_values, dict) or not approved_values:
            raise ValueError("WORKABLE_REVIEWED_VALUES_INVALID")
        allowed = {}
        for field in fields:
            if field.get("tag") == "input" and field.get("input_type") == "file":
                continue
            field_id = field.get("id")
            if (field.get("tag") != "input" or field.get("input_type") not in {"text", "email", "tel"}
                    or not isinstance(field_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", field_id)
                    or field_id in allowed):
                raise ValueError("WORKABLE_REVIEWED_CONTROL_UNSUPPORTED")
            allowed[field_id] = field
        if set(approved_values) != set(allowed) or any(
                not isinstance(value, str) or not value or len(value) > 2000
                for value in approved_values.values()):
            raise ValueError("WORKABLE_REVIEWED_VALUES_INVALID")
        for field_id in sorted(allowed):
            if check is not None:
                check()
            control = page.locator(f'form input[id="{field_id}"]')
            if count_page_selector(page, f'input[id="{field_id}"]', check=check, scope_selector="form") != 1:
                raise ValueError("WORKABLE_REVIEW_STALE")
            value = approved_values[field_id]
            call_bounded_browser_operation(page, control, "fill", value, check=check)
            if call_bounded_browser_operation(page, control, "input_value", check=check) != value:
                raise ValueError("WORKABLE_ANSWER_READBACK_MISMATCH")
        if self.validate_page(page, current, check=check).get("status") != "PASS":
            raise ValueError("WORKABLE_REQUIRED_FIELDS_INVALID")
        return {"status": "FILLED", "field_count": len(allowed)}

    def detect_mock_fixture_confirmation(self, page, *, check=None):
        """Read a marked receipt from the owned Workable fixture only."""
        if check is not None:
            check()
        _require_owned_fixture(page)
        if not fixture_receipt_path(page):
            return {"status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_NOT_RECEIPT_PATH"}
        selector = '[data-workable-fixture-confirmation="true"]'
        if count_page_selector(page, selector, check=check) != 1:
            return {"status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_UNAVAILABLE"}
        marker = page.locator(selector)
        visible = call_bounded_browser_operation(page, marker, "is_visible", check=check)
        reference = call_bounded_browser_operation(
            page, marker, "get_attribute", "data-confirmation-reference", check=check,
        )
        if visible is not True or not isinstance(reference, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", reference):
            return {"status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_INVALID"}
        return {"status": "CONFIRMED_FIXTURE", "reference": reference}

    def _review_required_for_page(self, page, analysis) -> bool:
        """Strict public gate; owned Workable fixtures alone accept document fields."""
        try:
            _require_owned_fixture(page)
        except ValueError:
            return self.requires_human_review(analysis)
        return owned_fixture_review_required(self, analysis)

    def upload_mock_fixture_documents(self, page, analysis, snapshots, *, check=None):
        """Attach verified synthetic documents to an owned Workable fixture."""
        if check is not None:
            check()
        _require_owned_fixture(page)
        try:
            return GreenhouseApplicationAdapter.upload_mock_fixture_documents(
                self, page, analysis, snapshots, check=check,
            )
        except ValueError as error:
            message = str(error)
            if message.startswith("GREENHOUSE_"):
                raise ValueError("WORKABLE_" + message[len("GREENHOUSE_"):]) from None
            raise

    @staticmethod
    def requires_human_review(analysis) -> bool:
        """Require review for uncertainty, sensitive data, challenges, or custom prompts."""
        if (not isinstance(analysis, Mapping) or analysis.get("status") != "PASS"
                or not isinstance(analysis.get("fields"), list)
                or not analysis["fields"]):
            return True
        for field in analysis["fields"]:
            if (not isinstance(field, Mapping)
                    or field.get("ambiguous") is not False
                    or field.get("sensitivity") != "STANDARD"
                    or field.get("visible") is not True
                    or field.get("editable") is not True
                    or field.get("interactive") is not True
                    or not _known_contact_field(field)):
                return True
            tag = field.get("tag")
            input_type = field.get("input_type")
            if tag == "input":
                if not isinstance(input_type, str) or input_type.casefold() not in _INTERACTIVE_INPUT_TYPES:
                    return True
            elif tag not in {"select", "textarea"} or input_type is not None:
                return True
            metadata = " ".join(
                value for key, value in field.items()
                if key in {"name", "id", "placeholder", "aria_label", "label"}
                and isinstance(value, str)
            )
            labels = field.get("labels")
            if isinstance(labels, list):
                metadata += " " + " ".join(value for value in labels if isinstance(value, str))
            normalized_metadata = re.sub(r"[^a-z0-9]+", " ", metadata.casefold())
            if _CHALLENGE_MARKERS.search(normalized_metadata):
                return True
        return False
