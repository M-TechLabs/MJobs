"""Review-first route and form metadata support for Breezy career pages.

Only public tenant job routes are recognized. Form inspection uses the shared
value-free analyzer. Fixture fill, upload and receipt checks are restricted to
owned loopback pages; public interaction and submission remain unsupported.
"""
from __future__ import annotations

import ipaddress
import math
import re
from collections.abc import Mapping
from urllib.parse import urlsplit

from services.applications.adapters.greenhouse import (
    GreenhouseApplicationAdapter, fixture_receipt_path, owned_fixture_review_required,
)
from services.applications.form_analysis import (
    analyze_controls, analyze_form_page, call_bounded_browser_operation,
    count_page_selector,
)
from services.applications.semantic_fields import map_semantic_field, semantic_contract_version
from workers.operations import (
    OperationCancelled, OperationControlUnavailable, OperationTimedOut,
)


_TENANT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z", re.I)
_POSITION = re.compile(
    r"(?P<id>[0-9a-f]{12}|"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})-"
    r"(?P<slug>[a-z0-9]+(?:-[a-z0-9]+)*)\Z", re.I | re.ASCII,
)
_CONTACT_PROMPTS = {
    "address", "city", "country", "email", "email address", "first name",
    "full name", "last name", "location", "mobile", "name", "phone",
    "phone number", "postal code", "state", "website", "zip code",
}
_OWNED_FIXTURE_PATH = re.compile(r"/ats/native/breezy/[A-Za-z0-9_-]{1,80}(?:/confirmation)?\Z")


def _require_owned_fixture(page):
    """Reject fixture actions unless the page is a credential-free loopback URL."""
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
            or parsed.query or parsed.fragment
            or not _OWNED_FIXTURE_PATH.fullmatch(parsed.path)):
        raise ValueError("BREEZY_OWNED_FIXTURE_REQUIRED")
_CONTACT_IDENTIFIER_ALIASES = {
    "address": "address", "street address": "address",
    "city": "city", "country": "country", "email": "email",
    "email address": "email", "emailaddress": "email",
    "first name": "first name", "firstname": "first name",
    "given name": "first name", "givenname": "first name",
    "full name": "full name", "fullname": "full name", "name": "name",
    "last name": "last name", "lastname": "last name",
    "family name": "last name", "familyname": "last name",
    "surname": "last name", "location": "location", "mobile": "mobile",
    "phone": "phone", "phone number": "phone", "phonenumber": "phone",
    "postal code": "postal code", "postalcode": "postal code",
    "zip code": "zip code", "zipcode": "zip code", "state": "state",
    "website": "website",
}
_SUPPORTED_INPUT_TYPES = {"text", "email", "tel", "file"}
_REVIEWABLE_INPUT_TYPES = {"text", "email", "tel"}
_SAFE_CONTROL_TAGS = {"input", "select", "textarea"}
_FORM_ANALYSIS_FIELD_KEYS = {
    "index", "tag", "labels", "name", "id", "placeholder", "aria_label",
    "input_type", "nearby_text", "section_heading", "fieldset_legend", "options",
    "ambiguous", "sensitivity", "user_visible", "user_editable",
    "unrecognized_metadata", "semantic_contract_version", "semantic_field_id",
    "semantic_classification", "offline_eligible",
}
_FORM_ANALYSIS_KEYS = {"status", "reason", "fields"}
_SAFE_ANALYSIS_REASONS = {
    "AMBIGUOUS_CONTROL_IDENTITY", "INVALID_CONTROL_LIST", "NO_FORM_CONTROLS",
    "CONTROL_LIMIT_EXCEEDED", "FORBIDDEN_VALUE_METADATA", "INVALID_CONTROL_METADATA",
    "INVALID_TEXT_METADATA", "INVALID_LABEL_METADATA", "INVALID_OPTION_METADATA",
    "UNIDENTIFIABLE_CONTROL", "INVALID_QUESTIONNAIRE_METADATA",
    "QUESTION_LIMIT_EXCEEDED", "NO_QUESTION_METADATA", "INVALID_QUESTION_METADATA",
    "NO_FORM", "AMBIGUOUS_FORM", "DOM_ANALYSIS_FAILED", "UNSAFE_TEXT_CONTEXT",
    "INVALID_FIELD_METADATA", "UNRECOGNIZED_RENDERED_LABEL",
    "NO_VISIBLE_ASSOCIATED_LABEL", "INVALID_FORM_ANALYSIS",
    "UNSUPPORTED_ANALYSIS_METADATA", "INVALID_ANALYSIS_STATUS",
    "UNSAFE_ANALYSIS_REASON",
}
_SAFE_LABEL_METADATA_SCRIPT = r"""(form, approvedLabels) => {
  const approved = new Set(approvedLabels);
  const hasRenderedText = node => Boolean(node && String(node.textContent || '').trim());
  const hasVisibleColor = value => {
    const color = String(value || '').trim().toLowerCase();
    if (!color || color === 'transparent') return false;
    const alphaMatch = color.match(/(?:rgba|hsla)\([^)]*,\s*([\d.]+%?)\s*\)$/) ||
      color.match(/\/\s*([\d.]+%?)\s*\)$/);
    if (!alphaMatch) return true;
    const alphaText = alphaMatch[1];
    const alpha = alphaText.endsWith('%')
      ? Number(alphaText.slice(0, -1)) / 100 : Number(alphaText);
    return Number.isFinite(alpha) && alpha >= 0.1;
  };
  const labelIsVisible = label => {
    const ancestors = [];
    for (let node = label; node && node.nodeType === 1; node = node.parentElement) {
      ancestors.push(node);
    }
    const styles = ancestors.map(node => window.getComputedStyle(node));
    let visible = label.getClientRects().length > 0;
    let opacity = 1;
    const rect = label.getBoundingClientRect();
    const visibleBounds = {left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom};
    let transformedClip = false;
    for (let index = 0; index < ancestors.length; index += 1) {
      const node = ancestors[index];
      const style = styles[index];
      opacity *= Number(style.opacity);
      if (!hasVisibleColor(style.color) ||
          !hasVisibleColor(style.webkitTextFillColor || style.color)) visible = false;
      if (node.hidden || node.inert || node.getAttribute('aria-hidden') === 'true' ||
          style.display === 'none' || style.visibility === 'hidden' ||
          style.visibility === 'collapse' || style.contentVisibility === 'hidden' ||
          Number(style.opacity) < 0.1 || style.clipPath !== 'none' || style.clip !== 'auto' ||
          ['paint', 'content', 'strict'].some(value => style.contain.split(/\s+/).includes(value))) {
        visible = false;
      }
      const clipsX = ['hidden', 'clip', 'scroll', 'auto'].includes(style.overflowX);
      const clipsY = ['hidden', 'clip', 'scroll', 'auto'].includes(style.overflowY);
      if (index > 0 && (clipsX || clipsY)) {
        const ancestorRect = node.getBoundingClientRect();
        for (let transformIndex = index; transformIndex < styles.length; transformIndex += 1) {
          const candidate = styles[transformIndex];
          if (candidate.transform !== 'none' ||
              !['none', '1'].includes(candidate.scale) ||
              !['none', '0deg'].includes(candidate.rotate) ||
              !['none', '0px'].includes(candidate.translate) ||
              !['1', 'normal'].includes(candidate.zoom)) transformedClip = true;
        }
        const left = ancestorRect.left + node.clientLeft;
        const top = ancestorRect.top + node.clientTop;
        if (clipsX) {
          visibleBounds.left = Math.max(visibleBounds.left, left);
          visibleBounds.right = Math.min(visibleBounds.right, left + node.clientWidth);
        }
        if (clipsY) {
          visibleBounds.top = Math.max(visibleBounds.top, top);
          visibleBounds.bottom = Math.min(visibleBounds.bottom, top + node.clientHeight);
        }
      }
    }
    const centerX = (visibleBounds.left + visibleBounds.right) / 2;
    const centerY = (visibleBounds.top + visibleBounds.bottom) / 2;
    const nodes = document.querySelectorAll('*');
    // An incomplete bounded scan is not evidence that the label is visible.
    if (nodes.length > 5000) return false;
    const pointerNoneOverlap = Array.from(nodes).some(node => {
      if (node === label || node.contains(label) || label.contains(node)) return false;
      const style = window.getComputedStyle(node);
      if (style.pointerEvents !== 'none' || node.hidden || style.display === 'none' ||
          style.visibility === 'hidden' || style.visibility === 'collapse' ||
          Number(style.opacity) < 0.1) return false;
      const box = node.getBoundingClientRect();
      return box.left <= centerX && box.right >= centerX &&
        box.top <= centerY && box.bottom >= centerY;
    });
    const possibleTextOccluders = Array.from(nodes).flatMap(node => {
      if (node === label || node.contains(label)) return [];
      const style = window.getComputedStyle(node);
      if (node.hidden || style.display === 'none' || style.visibility === 'hidden' ||
          style.visibility === 'collapse' || Number(style.opacity) < 0.1) return [];
      const box = node.getBoundingClientRect();
      if (box.width <= 1 || box.height <= 1) return [];
      return [{node, left: box.left, top: box.top, right: box.right, bottom: box.bottom}];
    });
    const hitTarget = document.elementFromPoint(centerX, centerY);
    const hitVisible = hitTarget === label || label.contains(hitTarget);
    const baseVisible = visible && !transformedClip && !pointerNoneOverlap && opacity >= 0.1 &&
      hitVisible &&
      visibleBounds.right - visibleBounds.left > 1 &&
      visibleBounds.bottom - visibleBounds.top > 1 &&
      visibleBounds.right > 0 && visibleBounds.bottom > 0 &&
      visibleBounds.left < window.innerWidth && visibleBounds.top < window.innerHeight;
    if (!baseVisible) return false;

    if (label.querySelectorAll('*').length > 100) return false;
    const textWalker = document.createTreeWalker(label, NodeFilter.SHOW_TEXT);
    let inspectedTextNodes = 0;
    let inspectedTextRects = 0;
    while (textWalker.nextNode()) {
      const textNode = textWalker.currentNode;
      if (!String(textNode.nodeValue || '').trim()) continue;
      inspectedTextNodes += 1;
      if (inspectedTextNodes > 100) return false;
      let textOpacity = 1;
      let node = textNode.parentElement;
      while (node) {
        const style = window.getComputedStyle(node);
        textOpacity *= Number(style.opacity);
        if (!hasVisibleColor(style.color) ||
            !hasVisibleColor(style.webkitTextFillColor || style.color) ||
            node.hidden || node.inert || node.getAttribute('aria-hidden') === 'true' ||
            style.display === 'none' || style.visibility === 'hidden' ||
            style.visibility === 'collapse' || style.contentVisibility === 'hidden' ||
            Number(style.opacity) < 0.1 || style.clipPath !== 'none' || style.clip !== 'auto' ||
            ['paint', 'content', 'strict'].some(value => style.contain.split(/\s+/).includes(value)) ||
            ['hidden', 'clip', 'scroll', 'auto'].includes(style.overflowX) ||
            ['hidden', 'clip', 'scroll', 'auto'].includes(style.overflowY)) return false;
        if (node === label) break;
        node = node.parentElement;
      }
      if (node !== label || textOpacity < 0.1) return false;
      const range = document.createRange();
      range.selectNode(textNode);
      const textRects = Array.from(range.getClientRects());
      if (!textRects.length || textRects.some(rect =>
          rect.width <= 1 || rect.height <= 1 || rect.right <= 0 || rect.bottom <= 0 ||
          rect.left >= window.innerWidth || rect.top >= window.innerHeight ||
          rect.right <= visibleBounds.left || rect.left >= visibleBounds.right ||
          rect.bottom <= visibleBounds.top || rect.top >= visibleBounds.bottom)) return false;
      const textAncestors = new Set();
      for (let ancestor = textNode.parentElement; ancestor; ancestor = ancestor.parentElement) {
        textAncestors.add(ancestor);
        if (ancestor === label) break;
      }
      if (!textAncestors.has(label)) return false;
      for (const textRect of textRects) {
        inspectedTextRects += 1;
        if (inspectedTextRects > 100) return false;
        const possibleOverlay = possibleTextOccluders.some(candidate =>
          !textAncestors.has(candidate.node) &&
          candidate.left < textRect.right && candidate.right > textRect.left &&
          candidate.top < textRect.bottom && candidate.bottom > textRect.top);
        if (possibleOverlay) return false;
        const textTarget = document.elementFromPoint(
          textRect.left + textRect.width / 2,
          textRect.top + textRect.height / 2
        );
        if (!textAncestors.has(textTarget)) return false;
      }
    }
    return true;
  };
  const controls = Array.from(form.querySelectorAll('input, select, textarea')).slice(0, 101);
  return controls.map(element => {
    const tag = element.tagName.toLowerCase();
    const fieldset = element.closest('fieldset');
    let section = element.parentElement;
    let heading = null;
    while (section && section !== form.parentElement) {
      if (section.matches('section,article,main,form')) {
        heading = section.querySelector('h1,h2,h3,h4,h5,h6');
        if (heading) break;
      }
      section = section.parentElement;
    }
    const legend = fieldset && fieldset.querySelector('legend');
    return {
      tag,
      rendered_labels: Array.from(element.labels || []).slice(0, 21).map(label => {
        const visible = labelIsVisible(label);
        const text = visible ? String(label.textContent || '') : '';
        const hasText = Boolean(text.trim());
        let canonicalLabel = null;
        if (hasText && visible && /^[\x00-\x7F]*$/.test(text)) {
          const normalized = text.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
          if (approved.has(normalized)) canonicalLabel = normalized;
        }
        return {
          canonical_label: canonicalLabel,
          has_text: hasText,
          visible
        };
      }),
      name: element.getAttribute('name'),
      id: element.getAttribute('id'),
      placeholder: element.getAttribute('placeholder'),
      aria_label: element.getAttribute('aria-label'),
      input_type: tag === 'input' ? (element.getAttribute('type') || 'text') : null,
      nearby_text: null,
      section_heading: null,
      fieldset_legend: null,
      unsafe_text_context: hasRenderedText(heading) || hasRenderedText(legend),
      options: []
    };
  });
}"""
_CONTROL_STATE_SCRIPT = r"""controls => controls.map(element => {
  const ancestors = [];
  for (let node = element; node && node.nodeType === 1; node = node.parentElement) {
    ancestors.push(node);
  }
  const styles = ancestors.map(node => window.getComputedStyle(node));
  const rect = element.getBoundingClientRect();
  const paintStyles = ancestors.map((node, index) => ({
    clip_path: styles[index].clipPath,
    clip: styles[index].clip,
    contain: styles[index].contain,
    opacity: styles[index].opacity
  }));
  const overflowClipRegions = [];
  let clipGeometryTransformed = false;
  for (let index = 1; index < ancestors.length; index += 1) {
    const current = ancestors[index];
    const style = styles[index];
    const clipsHorizontally = ['hidden', 'clip', 'scroll', 'auto']
      .includes(style.overflowX);
    const clipsVertically = ['hidden', 'clip', 'scroll', 'auto']
      .includes(style.overflowY);
    if (!clipsHorizontally && !clipsVertically) continue;

    const ancestorRect = current.getBoundingClientRect();
    for (let transformIndex = index; transformIndex < styles.length;
         transformIndex += 1) {
      const transformStyle = styles[transformIndex];
      if (transformStyle.transform !== 'none' ||
          !['none', '1'].includes(transformStyle.scale) ||
          !['none', '0deg'].includes(transformStyle.rotate) ||
          !['none', '0px'].includes(transformStyle.translate) ||
          !['1', 'normal'].includes(transformStyle.zoom)) {
        clipGeometryTransformed = true;
      }
    }
    const clipLeft = ancestorRect.left + current.clientLeft;
    const clipTop = ancestorRect.top + current.clientTop;
    overflowClipRegions.push({
      clips_horizontally: clipsHorizontally,
      clips_vertically: clipsVertically,
      left: clipLeft,
      top: clipTop,
      right: clipLeft + current.clientWidth,
      bottom: clipTop + current.clientHeight
    });
  }
  const hidden = ancestors.some((node, index) => {
    const style = styles[index];
    return node.hidden || node.inert || node.getAttribute('aria-hidden') === 'true' ||
      style.display === 'none' || style.visibility === 'hidden' ||
      style.visibility === 'collapse' || Number(style.opacity) < 0.1 ||
      style.contentVisibility === 'hidden' || style.pointerEvents === 'none';
  });
  const visible = !hidden && element.getClientRects().length > 0 &&
    rect.width > 1 && rect.height > 1 && rect.right > 0 && rect.bottom > 0 &&
    rect.left < window.innerWidth && rect.top < window.innerHeight;
  const hitTarget = document.elementFromPoint(
    rect.left + rect.width / 2, rect.top + rect.height / 2
  );
  const hitX = rect.left + rect.width / 2;
  const hitY = rect.top + rect.height / 2;
  const allNodes = document.querySelectorAll('*');
  const pointerNoneOverlap = allNodes.length > 5000 || Array.from(allNodes).some(node => {
    if (node === element || node.contains(element) || element.contains(node)) return false;
    const style = window.getComputedStyle(node);
    if (style.pointerEvents !== 'none' || node.hidden || style.display === 'none' ||
        style.visibility === 'hidden' || style.visibility === 'collapse' ||
        Number(style.opacity) < 0.1) return false;
    const box = node.getBoundingClientRect();
    return box.left <= hitX && box.right >= hitX && box.top <= hitY && box.bottom >= hitY;
  });
  const hitTestVisible = (hitTarget === element || element.contains(hitTarget)) &&
    !pointerNoneOverlap;
  const disabled = element.matches(':disabled') || element.readOnly === true ||
    Boolean(element.closest('[aria-disabled="true"], [aria-readonly="true"]'));
  const inputType = element.tagName.toLowerCase() === 'input'
    ? (element.getAttribute('type') || 'text').toLowerCase() : null;
  return {
    user_visible: visible,
    hit_test_visible: hitTestVisible,
    user_editable: visible && hitTestVisible && !disabled && inputType !== 'hidden',
    paint_styles: paintStyles,
    control_rect: {
      left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom
    },
    overflow_clip_regions: overflowClipRegions,
    clip_geometry_transformed: clipGeometryTransformed
  };
})"""


class BreezyApplicationAdapter:
    """Recognize strict Breezy job links and inspect forms without acting on them."""

    provider = "breezy"

    # Owned-fixture actions this adapter claims; kept out of capabilities() so the
    # frozen seven-key confidence contract (adapter_confidence.py) stays unchanged.
    owned_fixture_actions = frozenset({"field_fill", "confirmation"})

    def capabilities(self) -> dict[str, bool]:
        """Declare the narrow inspection-only boundary implemented here."""
        return {
            "route_normalization": True,
            "form_metadata_extraction": True,
            "human_review_for_uncertainty": True,
            "mock_fixture_upload": True,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        }

    def normalize_route(self, route: Mapping) -> dict | None:
        """Normalize tenant.breezy.hr job routes, rejecting ambiguous shapes."""
        if not isinstance(route, Mapping):
            return None
        provider, url = route.get("provider"), route.get("url")
        if not isinstance(provider, str) or provider.casefold() != self.provider:
            return None
        if not isinstance(url, str) or not url or len(url) > 2048 or "\\" in url:
            return None
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return None
        if (parsed.scheme.casefold() != "https" or port is not None
                or parsed.username is not None or parsed.password is not None
                or parsed.fragment):
            return None
        if not parsed.netloc.isascii():
            return None
        raw_host = parsed.hostname or ""
        if not raw_host.isascii():
            return None
        host = raw_host.lower()
        suffix = ".breezy.hr"
        if not host.endswith(suffix):
            return None
        tenant = host[:-len(suffix)]
        if not _TENANT.fullmatch(tenant):
            return None
        parts = parsed.path.split("/")
        if len(parts) not in (3, 4) or parts[0] != "" or parts[1] != "p":
            return None
        if len(parts) == 4 and parts[3] != "apply":
            return None
        position = _POSITION.fullmatch(parts[2])
        if position is None:
            return None
        requisition = position.group("id").casefold()
        supplied_tenant = route.get("tenant")
        supplied_requisition = route.get("requisition")
        if supplied_tenant is not None and (
                not isinstance(supplied_tenant, str)
                or not supplied_tenant.isascii()
                or not _TENANT.fullmatch(supplied_tenant)
                or supplied_tenant.lower() != tenant):
            return None
        if supplied_requisition is not None and (
                not isinstance(supplied_requisition, str)
                or supplied_requisition.casefold() != requisition):
            return None
        slug = position.group("slug").casefold()
        return {
            "provider": self.provider,
            "tenant": tenant,
            "requisition": requisition,
            "url": f"https://{tenant}.breezy.hr/p/{requisition}-{slug}",
        }

    def analyze_form(self, html, *, route_url) -> dict:
        """Inspect bounded static markup for the durable review worker.

        Static inspection cannot prove rendered visibility. Its value-free
        report always requires manual review and never authorizes interaction.
        """
        from services.applications.breezy_projection import analyze_breezy_form_html

        return analyze_breezy_form_html(html, route_url=route_url)

    def analyze_page(self, page, *, check=None) -> dict:
        """Read form metadata only; no controls are filled, clicked, or submitted."""
        if check is not None:
            analysis = analyze_form_page(page, check=check)
        else:
            analysis = analyze_form_page(page)
        if (isinstance(analysis, dict) and analysis.get("status") == "UNKNOWN"
                and analysis.get("reason") == "UNSAFE_TEXT_CONTEXT"):
            analysis = self._reanalyze_recognized_labels(page, check=check)
        analysis = self._sanitize_analysis_metadata(analysis)
        if (not isinstance(analysis, dict) or analysis.get("status") != "PASS"
                or not isinstance(analysis.get("fields"), list)
                or not analysis["fields"]):
            return analysis
        try:
            if check is not None:
                check()
            if count_page_selector(page, "form", check=check) != 1:
                return analysis
            forms = page.locator("form")
            states = call_bounded_browser_operation(
                page, forms, "evaluate",
                "form => (" + _CONTROL_STATE_SCRIPT + ")("
                "Array.from(form.querySelectorAll('input, select, textarea')))",
                check=check,
            )
            if check is not None:
                check()
            # Playwright locators also count controls inside open shadow roots.
            control_count = count_page_selector(
                page, "input, select, textarea", check=check,
                scope_selector="form", base_locator=forms,
            )
            if check is not None:
                check()
        except (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
            # Preserve durable stop/control failures instead of returning form metadata.
            raise
        except Exception:
            if check is not None:
                check()
            return analysis
        fields = analysis["fields"]
        if (control_count != len(fields) or not isinstance(states, list)
                or len(states) != len(fields)):
            return analysis
        evidence = []
        for index, (field, state) in enumerate(zip(fields, states)):
            if not isinstance(field, dict) or field.get("index") != index:
                return analysis
            state_evidence = self._visible_editable_evidence(state)
            if state_evidence is None:
                return analysis
            evidence.append(state_evidence)
        for field, (user_visible, user_editable) in zip(fields, evidence):
            field["user_visible"] = user_visible
            field["user_editable"] = user_editable
        return analysis

    def validate_page(self, page, analysis=None, *, check=None) -> dict:
        """Validate a reviewed form without reading or returning applicant values."""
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
        """Fill exact reviewed ordinary controls on an owned fixture only."""
        if check is not None:
            check()
        _require_owned_fixture(page)
        current = self.analyze_page(page, check=check)
        if current != analysis or owned_fixture_review_required(self, current):
            raise ValueError("BREEZY_FORM_REQUIRES_HUMAN_REVIEW")
        if not isinstance(approved_values, dict) or not approved_values:
            raise ValueError("BREEZY_REVIEWED_VALUES_INVALID")
        allowed = {}
        for field in current.get("fields", []):
            if field.get("tag") == "input" and field.get("input_type") == "file":
                continue
            field_id = field.get("semantic_field_id")
            prompt = field.get("aria_label")
            if (field.get("tag") != "input"
                    or field.get("input_type") not in {"text", "email", "tel"}
                    or not isinstance(field_id, str) or not field_id
                    or not isinstance(prompt, str) or prompt not in _CONTACT_PROMPTS
                    or field_id in allowed):
                raise ValueError("BREEZY_REVIEWED_CONTROL_UNSUPPORTED")
            allowed[field_id] = (field, prompt)
        if set(approved_values) != set(allowed) or any(
                not isinstance(value, str) or not value or len(value) > 2000
                for value in approved_values.values()):
            raise ValueError("BREEZY_REVIEWED_VALUES_INVALID")
        for field_id in sorted(allowed):
            if check is not None:
                check()
            field, prompt = allowed[field_id]
            selector = f'form input[aria-label="{prompt}" i]'
            control = page.locator(selector)
            if count_page_selector(page, f'input[aria-label="{prompt}" i]', check=check,
                                   scope_selector="form") != 1:
                raise ValueError("BREEZY_REVIEW_STALE")
            value = approved_values[field_id]
            call_bounded_browser_operation(page, control, "fill", value, check=check)
            if call_bounded_browser_operation(page, control, "input_value", check=check) != value:
                raise ValueError("BREEZY_ANSWER_READBACK_MISMATCH")
        if self.validate_page(page, current, check=check).get("status") != "PASS":
            raise ValueError("BREEZY_REQUIRED_FIELDS_INVALID")
        return {"status": "FILLED", "field_count": len(allowed)}

    def _review_required_for_page(self, page, analysis) -> bool:
        """Strict public gate; owned Breezy fixtures alone accept document fields."""
        try:
            _require_owned_fixture(page)
        except ValueError:
            return self.requires_human_review(analysis)
        return owned_fixture_review_required(self, analysis)

    def upload_mock_fixture_documents(self, page, analysis, snapshots, *, check=None):
        """Attach verified synthetic documents to an owned Breezy fixture."""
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
                raise ValueError("BREEZY_" + message[len("GREENHOUSE_"):]) from None
            raise

    def detect_mock_fixture_confirmation(self, page, *, check=None):
        """Read a marked receipt from an owned Breezy fixture only."""
        if check is not None:
            check()
        _require_owned_fixture(page)
        if not fixture_receipt_path(page):
            return {"status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_NOT_RECEIPT_PATH"}
        selector = '[data-breezy-fixture-confirmation="true"]'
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

    @staticmethod
    def _sanitize_analysis_metadata(analysis):
        """Return only canonical field metadata, preserving uncertainty as a flag."""
        if not isinstance(analysis, dict):
            return analysis
        if not isinstance(analysis.get("fields"), list):
            return {"status": "UNKNOWN", "reason": "INVALID_FORM_ANALYSIS", "fields": []}
        if any(key not in _FORM_ANALYSIS_KEYS for key in analysis):
            for key in list(analysis):
                if key not in _FORM_ANALYSIS_KEYS:
                    analysis.pop(key)
            analysis["status"] = "UNKNOWN"
            analysis["reason"] = "UNSUPPORTED_ANALYSIS_METADATA"
            analysis["fields"] = []
            return analysis
        if analysis.get("status") not in {"PASS", "UNKNOWN"}:
            analysis["status"] = "UNKNOWN"
            analysis["reason"] = "INVALID_ANALYSIS_STATUS"
            analysis["fields"] = []
            return analysis
        reason = analysis.get("reason")
        if reason is not None and reason not in _SAFE_ANALYSIS_REASONS:
            analysis["status"] = "UNKNOWN"
            analysis["reason"] = "UNSAFE_ANALYSIS_REASON"
            analysis["fields"] = []
            return analysis
        for field in analysis["fields"]:
            if not isinstance(field, dict):
                return {"status": "UNKNOWN", "reason": "INVALID_FIELD_METADATA", "fields": []}
            prior_uncertainty = field.get("unrecognized_metadata", False)
            has_unrecognized_metadata = (
                any(key not in _FORM_ANALYSIS_FIELD_KEYS for key in field)
                or type(prior_uncertainty) is not bool
                or prior_uncertainty
            )
            for key in list(field):
                if key not in _FORM_ANALYSIS_FIELD_KEYS:
                    field.pop(key)
            index = field.get("index")
            if isinstance(index, bool) or not isinstance(index, int) or index < 0:
                field["index"] = None
                has_unrecognized_metadata = True
            tag = field.get("tag")
            if isinstance(tag, str) and tag.casefold() in _SAFE_CONTROL_TAGS:
                field["tag"] = tag.casefold()
            else:
                field["tag"] = "other"
                has_unrecognized_metadata = True
            input_type = field.get("input_type")
            if isinstance(input_type, str) and input_type.isascii() and (
                    input_type.casefold() in _SUPPORTED_INPUT_TYPES):
                field["input_type"] = input_type.casefold()
            else:
                field["input_type"] = "other"
                has_unrecognized_metadata = True
            if type(field.get("ambiguous")) is not bool:
                field["ambiguous"] = True
                has_unrecognized_metadata = True
            if field.get("sensitivity") not in {"STANDARD", "SENSITIVE", "CREDENTIAL"}:
                field["sensitivity"] = "UNKNOWN"
                has_unrecognized_metadata = True
            semantic = map_semantic_field(field)
            expected_semantic_id = semantic["id"] if semantic else None
            expected_semantic_classification = semantic["classification"] if semantic else None
            expected_offline_eligibility = bool(
                semantic and semantic["offline_allowed"]
                and semantic["classification"] == "standard"
                and field["sensitivity"] == "STANDARD"
            )
            if (type(field.get("semantic_contract_version")) is not int
                    or field["semantic_contract_version"] != semantic_contract_version()
                    or field.get("semantic_field_id") != expected_semantic_id
                    or field.get("semantic_classification") != expected_semantic_classification
                    or type(field.get("offline_eligible")) is not bool
                    or field["offline_eligible"] != expected_offline_eligibility):
                has_unrecognized_metadata = True
            labels = field.get("labels", [])
            if not isinstance(labels, list):
                labels = []
                has_unrecognized_metadata = True
            safe_labels = []
            for label in labels:
                canonical = BreezyApplicationAdapter._canonical_contact_prompt(label)
                if canonical is None:
                    if label is not None and (not isinstance(label, str) or label.strip()):
                        has_unrecognized_metadata = True
                    continue
                if canonical not in safe_labels:
                    safe_labels.append(canonical)
            field["labels"] = safe_labels
            options = field.get("options", [])
            if options:
                has_unrecognized_metadata = True
            elif not isinstance(options, list):
                has_unrecognized_metadata = True
            field["options"] = []
            for key in ("placeholder", "aria_label"):
                value = field.get(key)
                if value is None:
                    continue
                canonical = BreezyApplicationAdapter._canonical_contact_prompt(value)
                if canonical is None:
                    if not isinstance(value, str) or value.strip():
                        has_unrecognized_metadata = True
                    field[key] = None
                else:
                    field[key] = canonical
            for key in ("name", "id"):
                value = field.get(key)
                if value is None:
                    continue
                canonical = BreezyApplicationAdapter._canonical_contact_identifier(value)
                if canonical is None:
                    if not isinstance(value, str) or value.strip():
                        has_unrecognized_metadata = True
                    field[key] = None
                else:
                    field[key] = canonical
            for key in ("nearby_text", "section_heading", "fieldset_legend"):
                value = field.get(key)
                if value is not None and (not isinstance(value, str) or value.strip()):
                    has_unrecognized_metadata = True
                field[key] = None
            for key in ("user_visible", "user_editable"):
                if key in field and type(field[key]) is not bool:
                    field[key] = False
                    has_unrecognized_metadata = True
            if (field.get("tag") == "input" and field.get("input_type") == "file"
                    and field.get("semantic_field_id") in {"resume_upload", "cover_letter_upload"}
                    and field.get("sensitivity") == "SENSITIVE"):
                semantic_id = field["semantic_field_id"]
                # Keep only canonical document semantics for fixture attachment;
                # never retain the raw label, name, or DOM identifier.
                field["id"] = semantic_id
                field["name"] = semantic_id
                field["aria_label"] = (
                    "resume" if semantic_id == "resume_upload" else "cover letter"
                )
            field["unrecognized_metadata"] = has_unrecognized_metadata
        return analysis

    @staticmethod
    def _canonical_contact_prompt(value):
        if not isinstance(value, str) or not value.isascii():
            return None
        normalized = re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
        return normalized if normalized in _CONTACT_PROMPTS else None

    @staticmethod
    def _canonical_contact_identifier(value):
        if not isinstance(value, str) or not value.isascii():
            return None
        normalized = re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
        return _CONTACT_IDENTIFIER_ALIASES.get(normalized)

    @staticmethod
    def _reanalyze_recognized_labels(page, *, check=None) -> dict:
        """Keep only whitelisted associated prompt labels; never read control values."""
        def unknown(reason):
            return {"status": "UNKNOWN", "reason": reason, "fields": []}

        try:
            if check is not None:
                check()
            if count_page_selector(page, "form", check=check) != 1:
                return unknown("AMBIGUOUS_FORM")
            forms = page.locator("form")
            controls = call_bounded_browser_operation(
                page, forms.first, "evaluate",
                _SAFE_LABEL_METADATA_SCRIPT, sorted(_CONTACT_PROMPTS), check=check,
            )
            if check is not None:
                check()
        except (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
            # Preserve durable stop/control failures instead of returning form metadata.
            raise
        except Exception:
            if check is not None:
                check()
            return unknown("DOM_ANALYSIS_FAILED")

        if not isinstance(controls, list):
            return unknown("INVALID_CONTROL_LIST")
        for control in controls:
            if not isinstance(control, dict):
                return unknown("INVALID_CONTROL_METADATA")
            rendered_labels = control.pop("rendered_labels", None)
            if not isinstance(rendered_labels, list) or len(rendered_labels) > 20:
                return unknown("INVALID_LABEL_METADATA")
            safe_labels = []
            for rendered in rendered_labels:
                if (not isinstance(rendered, dict)
                        or type(rendered.get("has_text")) is not bool
                        or type(rendered.get("visible")) is not bool):
                    return unknown("INVALID_LABEL_METADATA")
                normalized = rendered.get("canonical_label")
                if normalized is not None and (
                        not isinstance(normalized, str)
                        or normalized not in _CONTACT_PROMPTS):
                    return unknown("INVALID_LABEL_METADATA")
                if not rendered["has_text"]:
                    continue
                if not rendered["visible"]:
                    return unknown("NO_VISIBLE_ASSOCIATED_LABEL")
                if normalized is None:
                    return unknown("UNRECOGNIZED_RENDERED_LABEL")
                if normalized not in safe_labels:
                    safe_labels.append(normalized)
            if rendered_labels and not safe_labels:
                return unknown("NO_VISIBLE_ASSOCIATED_LABEL")
            control["labels"] = safe_labels
        return analyze_controls(controls)

    @staticmethod
    def _visible_editable_evidence(state):
        """Validate geometry and paint evidence before trusting DOM visibility."""
        if (not isinstance(state, dict)
                or type(state.get("user_visible")) is not bool
                or type(state.get("hit_test_visible")) is not bool
                or type(state.get("user_editable")) is not bool
                or type(state.get("clip_geometry_transformed")) is not bool):
            return None
        paint_styles = state.get("paint_styles")
        if not isinstance(paint_styles, list) or not paint_styles:
            return None
        visible = state["user_visible"] and state["hit_test_visible"]
        effective_opacity = 1.0
        for style in paint_styles:
            if not isinstance(style, dict):
                return None
            clip_path, clip, contain = (
                style.get("clip_path"), style.get("clip"), style.get("contain")
            )
            if (not isinstance(clip_path, str) or not isinstance(clip, str)
                    or not isinstance(contain, str)):
                return None
            if clip_path != "none" or clip != "auto":
                visible = False
            containment = set(contain.casefold().split())
            if containment & {"paint", "content", "strict"}:
                visible = False
            try:
                opacity = float(style.get("opacity"))
            except (OverflowError, TypeError, ValueError):
                return None
            if not math.isfinite(opacity):
                return None
            if opacity < 0 or opacity > 1:
                return None
            effective_opacity *= opacity
        if effective_opacity < 0.1:
            visible = False

        rect = state.get("control_rect")
        regions = state.get("overflow_clip_regions")
        if not isinstance(rect, dict) or not isinstance(regions, list):
            return None

        def finite_number(value):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            try:
                number = float(value)
            except OverflowError:
                return None
            return number if math.isfinite(number) else None

        coordinates = {key: finite_number(rect.get(key))
                       for key in ("left", "top", "right", "bottom")}
        if any(value is None for value in coordinates.values()):
            return None
        visible_bounds = coordinates.copy()
        if state["clip_geometry_transformed"] and regions:
            visible = False
        for region in regions:
            if (not isinstance(region, dict)
                    or type(region.get("clips_horizontally")) is not bool
                    or type(region.get("clips_vertically")) is not bool):
                return None
            bounds = {key: finite_number(region.get(key))
                      for key in ("left", "top", "right", "bottom")}
            if any(value is None for value in bounds.values()):
                return None
            if region["clips_horizontally"]:
                visible_bounds["left"] = max(visible_bounds["left"], bounds["left"])
                visible_bounds["right"] = min(visible_bounds["right"], bounds["right"])
            if region["clips_vertically"]:
                visible_bounds["top"] = max(visible_bounds["top"], bounds["top"])
                visible_bounds["bottom"] = min(visible_bounds["bottom"], bounds["bottom"])
            if (visible_bounds["right"] <= visible_bounds["left"]
                    or visible_bounds["bottom"] <= visible_bounds["top"]):
                visible = False
        return visible, visible and state["user_editable"]

    @staticmethod
    def requires_human_review(analysis) -> bool:
        """Require review for unknown, sensitive, custom, or unsupported fields."""
        if (not isinstance(analysis, Mapping) or analysis.get("status") != "PASS"
                or not isinstance(analysis.get("fields"), list)
                or not analysis["fields"]):
            return True
        for field in analysis["fields"]:
            if not isinstance(field, Mapping):
                return True
            if field.get("tag") != "input":
                return True
            input_type = field.get("input_type") or "text"
            if (field.get("ambiguous") is not False
                    or field.get("sensitivity") != "STANDARD"
                    or field.get("user_visible") is not True
                    or field.get("user_editable") is not True
                    or field.get("unrecognized_metadata") is True
                    or not isinstance(input_type, str)
                    or input_type.casefold() not in _REVIEWABLE_INPUT_TYPES
                    or not BreezyApplicationAdapter._known_contact_prompt(field)):
                return True
        return False

    @staticmethod
    def _known_contact_prompt(field: Mapping) -> bool:
        labels = field.get("labels")
        if not isinstance(labels, list):
            return False

        prompts = []
        if not labels:
            # The shared value-free projection suppresses rendered label text;
            # an explicit accessible label is the only safe fallback.
            aria_label = field.get("aria_label")
            if not isinstance(aria_label, str) or not aria_label.strip():
                return False
            prompts.append(aria_label)
        for label in labels:
            if not isinstance(label, str) or not label.strip():
                return False
            prompts.append(label)
        for key in ("placeholder", "aria_label"):
            value = field.get(key)
            if value is not None:
                if not isinstance(value, str):
                    return False
                if value.strip():
                    prompts.append(value)

        normalized = [re.sub(r"[^a-z0-9]+", " ", prompt.casefold()).strip()
                      for prompt in prompts]
        return bool(normalized) and all(prompt in _CONTACT_PROMPTS for prompt in normalized)
