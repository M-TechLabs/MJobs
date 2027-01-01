"""Wire the ordered form-matching resolver into extraction and filling (MJ-REQ-130).

This module turns bounded, value-free control metadata into per-tier candidate
evidence and resolves one logical field to one control through
``resolve_form_match``. It is deliberately review-first and fail-closed:
ambiguous, malformed, duplicate, or absent evidence yields
``REVIEW_REQUIRED`` rather than a guessed control.

The visual/OCR tier belongs to issue #132 (OCR) and is intentionally not wired
here. Every resolver call attests ``trusted_visual_ocr_capability=False``, so
an observation with no earlier evidence fails closed to manual review. Per the
2026-12-25 owner decision on #131, ``nearby_text`` contains only text the page
explicitly associates with the control (``aria-labelledby`` or
``aria-describedby``; wrapping and ``for`` labels are extracted into
``labels``). ``section_heading`` and ``fieldset_legend`` are retained only as
bounded context metadata and are not used as ``SURROUNDING_TEXT`` or
``CONTROLLED_FUZZY`` matching evidence. Loose or unlinked surrounding text is
intentionally not extracted and is deferred (issue #2154). No answer, control
value, or page text is retained in a result or audit payload.
"""
from __future__ import annotations

import re
import unicodedata

from services.applications.form_analysis import (
    MAX_OPTIONS,
    analyze_controls,
    call_bounded_browser_operation,
    count_page_selector,
)
from services.applications.form_matching_order import (
    MAX_CONTROL_ID_LENGTH,
    MINIMUM_FUZZY_SCORE,
    FormMatchDecision,
    normalize_aria_role,
    resolve_form_match,
)
from services.applications.semantic_fields import map_semantic_field
from workers.operations import (
    OperationCancelled,
    OperationControlUnavailable,
    OperationTimedOut,
)

MAX_MATCH_CONTROLS = 100
MAX_MATCH_METADATA_LENGTH = 200
MAX_MATCH_LABELS = 20
MAX_MATCH_SELECTORS = 50
MAX_FIELD_ID_LENGTH = 80
MAX_FIELD_SPECS = 100
MAX_FUZZY_LENGTH = 200

_CONTROL_TAGS = {"input", "select", "textarea"}
_CONTROL_KEYS = {
    "control_id", "control_index", "tag", "input_type", "name", "id",
    "placeholder", "aria_label", "role", "labels", "nearby_text",
    "section_heading", "fieldset_legend", "adapter_fields", "options", "description",
}
_TEXT_KEYS = (
    "input_type", "name", "id", "placeholder", "aria_label", "role",
    "nearby_text", "section_heading", "fieldset_legend", "description",
)
_FIELD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:\-]{0,79}\Z")
_SAFE_ATTRIBUTE_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:\-]{0,79}\Z")


class FormMatchEvidenceError(ValueError):
    """Value-free marker for malformed or unavailable matching evidence."""


def _valid_control_id(value):
    return (
        type(value) is str
        and 0 < len(value) <= MAX_CONTROL_ID_LENGTH
        and value.strip() == value
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
    )


def _valid_field_id(value):
    return type(value) is str and _FIELD_ID.fullmatch(value) is not None


def _valid_text(value):
    return (
        type(value) is str
        and len(value) <= MAX_MATCH_METADATA_LENGTH
        and not any((ord(char) < 32 and char not in "\t\n\r") or ord(char) == 127
                    for char in value)
    )


def _normalize(value):
    if type(value) is not str:
        return ""
    decomposed = unicodedata.normalize("NFKD", value)
    stripped = "".join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", stripped.lower()).strip()


def validate_selector_contract(contract):
    """Validate one adapter-bound selector contract before page evaluation."""
    if contract is None:
        return {}
    if type(contract) is not dict or len(contract) > MAX_MATCH_SELECTORS:
        raise FormMatchEvidenceError("INVALID_SELECTOR_CONTRACT")
    normalized = {}
    for field_id, selector in contract.items():
        if (not _valid_field_id(field_id)
                or type(selector) is not str
                or not selector
                or len(selector) > MAX_MATCH_METADATA_LENGTH
                or selector.strip() != selector):
            raise FormMatchEvidenceError("INVALID_SELECTOR_CONTRACT")
        normalized[field_id] = selector
    return normalized


def validate_controls(controls, *, allowed_adapter_fields=None):
    """Validate extracted control metadata and return a bounded private copy."""
    if type(controls) is not list or not 1 <= len(controls) <= MAX_MATCH_CONTROLS:
        raise FormMatchEvidenceError("INVALID_MATCH_EVIDENCE")
    validated = []
    seen = set()
    for control in controls:
        if type(control) is not dict or not set(control).issubset(_CONTROL_KEYS):
            raise FormMatchEvidenceError("INVALID_MATCH_EVIDENCE")
        if "control_id" not in control or "tag" not in control:
            raise FormMatchEvidenceError("INVALID_MATCH_EVIDENCE")
        control_id = control["control_id"]
        if not _valid_control_id(control_id) or control_id in seen:
            raise FormMatchEvidenceError("INVALID_MATCH_EVIDENCE")
        seen.add(control_id)
        tag = control["tag"]
        if type(tag) is not str or tag.casefold() not in _CONTROL_TAGS:
            raise FormMatchEvidenceError("INVALID_MATCH_EVIDENCE")
        normalized = {"control_id": control_id, "tag": tag.casefold()}
        index = control.get("control_index")
        if index is not None:
            if type(index) is not int or not 0 <= index <= MAX_MATCH_CONTROLS:
                raise FormMatchEvidenceError("INVALID_MATCH_EVIDENCE")
            normalized["control_index"] = index
        for key in _TEXT_KEYS:
            value = control.get(key)
            if value is not None and not _valid_text(value):
                raise FormMatchEvidenceError("INVALID_MATCH_EVIDENCE")
            normalized[key] = value
        labels = control.get("labels", [])
        if type(labels) is not list or len(labels) > MAX_MATCH_LABELS:
            raise FormMatchEvidenceError("INVALID_MATCH_EVIDENCE")
        for label in labels:
            if not _valid_text(label):
                raise FormMatchEvidenceError("INVALID_MATCH_EVIDENCE")
        normalized["labels"] = list(labels)
        if "options" in control:
            options = control["options"]
            if (type(options) is not list or len(options) > MAX_OPTIONS
                    or not all(_valid_text(item) for item in options)):
                raise FormMatchEvidenceError("INVALID_MATCH_EVIDENCE")
            normalized["options"] = list(options)
        adapter_fields = control.get("adapter_fields", [])
        if type(adapter_fields) is not list or len(adapter_fields) > MAX_MATCH_SELECTORS:
            raise FormMatchEvidenceError("INVALID_MATCH_EVIDENCE")
        for field_id in adapter_fields:
            if (not _valid_field_id(field_id)
                    or (allowed_adapter_fields is not None
                        and field_id not in allowed_adapter_fields)):
                raise FormMatchEvidenceError("INVALID_MATCH_EVIDENCE")
        normalized["adapter_fields"] = list(adapter_fields)
        validated.append(normalized)
    return validated


def _validate_field_specs(field_specs):
    if type(field_specs) is not list or not 1 <= len(field_specs) <= MAX_FIELD_SPECS:
        raise FormMatchEvidenceError("INVALID_FIELD_SPEC")
    validated = []
    seen = set()
    for spec in field_specs:
        if type(spec) is not dict:
            raise FormMatchEvidenceError("INVALID_FIELD_SPEC")
        field_id = spec.get("field_id")
        label = spec.get("label")
        if (not _valid_field_id(field_id) or field_id in seen
                or not isinstance(label, str) or not label.strip()
                or not _valid_text(label) or not _normalize(label)):
            raise FormMatchEvidenceError("INVALID_FIELD_SPEC")
        field_id_semantic = _semantic_field_id({"id": field_id})
        label_semantic = _semantic_field_id({"label": label})
        if (field_id_semantic is not None and label_semantic is not None
                and field_id_semantic != label_semantic):
            raise FormMatchEvidenceError("INVALID_FIELD_SPEC")
        seen.add(field_id)
        required = spec.get("required", True)
        if type(required) is not bool:
            raise FormMatchEvidenceError("INVALID_FIELD_SPEC")
        validated.append({
            "field_id": field_id,
            "label": label,
            "label_norm": _normalize(label),
            "field_id_norm": _normalize(field_id),
            "semantic_id": _semantic_field_id({"id": field_id, "label": label}),
            "required": required,
        })
    return validated


def _semantic_field_id(metadata):
    mapped = map_semantic_field(metadata)
    if isinstance(mapped, dict) and type(mapped.get("id")) is str:
        return mapped["id"]
    return None


def _control_semantic_id(control):
    return _semantic_field_id({
        "name": control.get("name"),
        "id": control.get("id"),
    })


def _control_text_values(control):
    values = []
    labels = control.get("labels", [])
    values.extend(labels)
    for key in ("aria_label", "placeholder", "nearby_text", "name", "id"):
        value = control.get(key)
        if isinstance(value, str):
            values.append(value)
    return values


def _edit_distance(left, right):
    previous = list(range(len(right) + 1))
    for row, left_char in enumerate(left, start=1):
        current = [row]
        for column, right_char in enumerate(right, start=1):
            current.append(min(
                current[-1] + 1,
                previous[column] + 1,
                previous[column - 1] + (left_char != right_char),
            ))
        previous = current
    return previous[-1]


def _fuzzy_score(left, right):
    if not left or not right or len(left) > MAX_FUZZY_LENGTH or len(right) > MAX_FUZZY_LENGTH:
        return 0.0
    if left == right:
        return 1.0
    distance = _edit_distance(left, right)
    return round(1.0 - distance / max(len(left), len(right)), 3)


def _field_evidence(spec, controls):
    field_id = spec["field_id"]
    label_norm = spec["label_norm"]
    field_id_norm = spec["field_id_norm"]
    semantic_id = spec["semantic_id"]

    adapter_selectors = [
        control["control_id"] for control in controls
        if field_id in control.get("adapter_fields", [])
    ]
    labels = [
        control["control_id"] for control in controls
        if any(_normalize(label) in {label_norm, field_id_norm}
               and _normalize(label)
               for label in control.get("labels", []))
    ]
    aria_roles = []
    for control in controls:
        if normalize_aria_role(control.get("role")) is None:
            continue
        aria_label_norm = _normalize(control.get("aria_label"))
        if aria_label_norm and aria_label_norm in {label_norm, field_id_norm}:
            aria_roles.append(control["control_id"])
    semantic_dom = []
    for control in controls:
        name_norm = _normalize(control.get("name"))
        id_norm = _normalize(control.get("id"))
        if (name_norm in {label_norm, field_id_norm} and name_norm
                or id_norm in {label_norm, field_id_norm} and id_norm
                or (semantic_id is not None
                    and _control_semantic_id(control) == semantic_id)):
            semantic_dom.append(control["control_id"])
    surrounding_text = [
        control["control_id"] for control in controls
        if any(
            _normalize(control.get(key)) in {label_norm, field_id_norm}
            and _normalize(control.get(key))
            for key in ("placeholder", "nearby_text")
        )
    ]
    fuzzy_candidates = []
    for control in controls:
        score = max(
            (_fuzzy_score(label_norm, _normalize(value))
             for value in _control_text_values(control)),
            default=0.0,
        )
        if score >= MINIMUM_FUZZY_SCORE:
            fuzzy_candidates.append({"control_id": control["control_id"], "score": score})
    return {
        "adapter_selectors": adapter_selectors,
        "labels": labels,
        "aria_roles": aria_roles,
        "semantic_dom": semantic_dom,
        "surrounding_text": surrounding_text,
        "fuzzy_candidates": fuzzy_candidates,
        # Issue #132 owns OCR. Never attest a trusted visual capability here.
        "trusted_visual_ocr_capability": False,
    }


def _resolve_field(spec, controls):
    """Resolve one logical field through the resolver; return a value-free row."""
    try:
        evidence = _field_evidence(spec, controls)
        decision = resolve_form_match(**evidence)
    except Exception:
        decision = FormMatchDecision(
            "MANUAL_REVIEW_REQUIRED", None, None, "INVALID_MATCH_EVIDENCE",
        )
    return {
        "field_id": spec["field_id"],
        "required": spec["required"],
        "status": decision.status,
        "tier": decision.tier,
        "control_id": decision.control_id,
        "reason": decision.reason,
    }


def match_form_fields(field_specs, controls):
    """Extract tier evidence for logical fields and resolve each one fail-closed.

    Returns a reviewable, value-free result. ``controls`` is an internal
    descriptor map used by the caller to bind the matched identifier to the
    current observation; ``form_matching_audit_payload`` strips it.
    """
    try:
        specs = _validate_field_specs(field_specs)
        allowed_fields = {spec["field_id"] for spec in specs}
        validated_controls = validate_controls(
            controls, allowed_adapter_fields=allowed_fields)
    except FormMatchEvidenceError:
        return {
            "status": "REVIEW_REQUIRED",
            "reason": "INVALID_MATCH_EVIDENCE",
            "fields": [],
            "controls": {},
        }
    rows = [_resolve_field(spec, validated_controls) for spec in specs]
    controls_by_id = {control["control_id"]: control for control in validated_controls}
    matched = {}
    for row in rows:
        if row["status"] != "MATCHED":
            continue
        if row.get("control_id") not in controls_by_id:
            row.update({"status": "MANUAL_REVIEW_REQUIRED", "control_id": None,
                        "reason": "INVALID_MATCH_EVIDENCE"})
            continue
        matched.setdefault(row["control_id"], []).append(row)
    duplicate = False
    for rows_for_control in matched.values():
        if len(rows_for_control) > 1:
            duplicate = True
            for row in rows_for_control:
                row.update({"status": "MANUAL_REVIEW_REQUIRED", "control_id": None,
                            "reason": "DUPLICATE_CONTROL_MATCH"})
    required_rows = [row for row in rows if row["required"]]
    if any(row["status"] != "MATCHED" for row in required_rows):
        status = "REVIEW_REQUIRED"
        reason = "DUPLICATE_CONTROL_MATCH" if duplicate else next(
            (row["reason"] for row in required_rows
             if row["status"] != "MATCHED" and row["reason"]),
            "MANUAL_REVIEW_REQUIRED",
        )
    else:
        status = "PASS"
        reason = None
    public_rows = [
        {key: row[key] for key in (
            "field_id", "status", "tier", "control_id", "reason")}
        for row in rows
    ]
    return {
        "status": status,
        "reason": reason,
        "fields": public_rows,
        "controls": controls_by_id,
    }


def form_matching_audit_payload(page_name, result):
    """Return the bounded, value-free audit projection for one form page."""
    allowed_statuses = {"PASS", "REVIEW_REQUIRED"}
    allowed_tiers = {
        None, "STABLE_ADAPTER_SELECTORS", "LABELS", "ARIA_ROLES", "SEMANTIC_DOM",
        "SURROUNDING_TEXT", "CONTROLLED_FUZZY", "VISUAL_OCR_FALLBACK",
    }
    fields = []
    raw_fields = result.get("fields") if isinstance(result, dict) else None
    if isinstance(raw_fields, list):
        for row in raw_fields[:MAX_FIELD_SPECS]:
            if not isinstance(row, dict):
                continue
            field_id = row.get("field_id")
            if not _valid_field_id(field_id):
                continue
            status = row.get("status")
            if status not in {"MATCHED", "MANUAL_REVIEW_REQUIRED", "OCR_FALLBACK_ELIGIBLE"}:
                continue
            tier = row.get("tier") if row.get("tier") in allowed_tiers else None
            control_id = row.get("control_id")
            if control_id is not None and not _valid_control_id(control_id):
                control_id = None
            reason = row.get("reason")
            if reason is not None and (type(reason) is not str or len(reason) > 80):
                reason = "INVALID_MATCH_EVIDENCE"
            fields.append({
                "field_id": field_id,
                "status": status,
                "tier": tier,
                "control_id": control_id,
                "reason": reason,
            })
    status = result.get("status") if isinstance(result, dict) else None
    reason = result.get("reason") if isinstance(result, dict) else None
    if status not in allowed_statuses:
        status = "REVIEW_REQUIRED"
    if reason is not None and (type(reason) is not str or len(reason) > 80):
        reason = "INVALID_MATCH_EVIDENCE"
    return {
        "page": page_name if type(page_name) is str and len(page_name) <= 40 else "unknown",
        "status": status,
        "reason": reason,
        "fields": fields,
    }


_MATCH_CONTROL_SCRIPT = r"""(form, request) => {
  const contract = request && request.contract;
  const maxText = 200;
  const maxControls = 100;
  if (!contract || typeof contract !== 'object' || Array.isArray(contract)) return null;
  const textOf = node => {
    if (!node) return null;
    // Never treat a wrapped textarea's contents or a select's options as label copy.
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    const parts = [];
    while (walker.nextNode()) {
      if (!walker.currentNode.parentElement.closest('textarea,select,script,style,output')) {
        parts.push(walker.currentNode.data);
      }
    }
    const value = parts.join('').replace(/\s+/g, ' ').trim();
    return value ? value : null;
  };
  const implicitRole = element => {
    const tag = element.tagName.toLowerCase();
    const type = (element.getAttribute('type') || 'text').toLowerCase();
    if (tag === 'select') return 'combobox';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'input') {
      if (type === 'checkbox' || type === 'radio') return type;
      if (type === 'file') return 'button';
      return 'textbox';
    }
    return null;
  };
  const doc = form.ownerDocument || document;
  const idCounts = new Map();
  for (const node of doc.querySelectorAll('[id]')) {
    const id = node.getAttribute('id');
    if (!id) continue;
    idCounts.set(id, (idCounts.get(id) || 0) + 1);
  }
  const invalidReference = {invalid: true, value: null};
  const resolveExplicitText = (element, attrName) => {
    const raw = element.getAttribute(attrName);
    if (!raw) return { tooLong: false, value: null };
    const ids = raw.trim().split(/\s+/).filter(Boolean);
    if (!ids.length) return { tooLong: false, value: null };
    const seen = new Set();
    const parts = [];
    for (const id of ids) {
      if (seen.has(id)) continue;
      seen.add(id);
      if (idCounts.get(id) !== 1) return invalidReference;
      const target = doc.getElementById(id);
      const excluded = 'input,select,textarea,button,output,h1,h2,h3,h4,h5,h6,legend';
      if (!target || target === element || target.closest(excluded)
          || target.querySelector(excluded)) return invalidReference;
      const text = textOf(target);
      if (text !== null) parts.push(text);
    }
    if (!parts.length) return { tooLong: false, value: null };
    const joined = parts.join(' ');
    if (joined.length > maxText) return { tooLong: true, value: null };
    return { tooLong: false, value: joined };
  };
  const all = Array.from(form.querySelectorAll('input,select,textarea'));
  if (all.length > maxControls) return null;
  const controls = [];
  for (let index = 0; index < all.length; index += 1) {
    const element = all[index];
    if (element.getClientRects().length === 0
        || getComputedStyle(element).visibility === 'hidden'
        || getComputedStyle(element).display === 'none'
        || element.disabled) continue;
    const tag = element.tagName.toLowerCase();
    const labels = [];
    for (const label of Array.from(element.labels || [])) {
      const text = textOf(label);
      if (text !== null) {
        if (text.length > maxText) return null;
        labels.push(text);
      }
    }
    const labelledBy = resolveExplicitText(element, 'aria-labelledby');
    if (labelledBy.tooLong) return null;
    const describedBy = request.review || labelledBy.value === null
      ? resolveExplicitText(element, 'aria-describedby')
      : { tooLong: false, value: null };
    if (describedBy.tooLong) return null;
    if (request.review && (labelledBy.invalid || describedBy.invalid)) return null;
    const nearbyText = labelledBy.value !== null ? labelledBy.value : describedBy.value;
    let headingText = null;
    let section = element.parentElement;
    while (section && section !== form.parentElement) {
      if (section.matches('section,article,main,form')) {
        const heading = section.querySelector('h1,h2,h3,h4,h5,h6');
        if (heading) {
          headingText = textOf(heading);
          if (headingText !== null && headingText.length > maxText) return null;
          break;
        }
      }
      section = section.parentElement;
    }
    const fieldset = element.closest('fieldset');
    const legendText = fieldset ? textOf(fieldset.querySelector('legend')) : null;
    if (legendText !== null && legendText.length > maxText) return null;
    const attr = name => {
      const value = element.getAttribute(name);
      return value === null ? null : String(value);
    };
    const values = {
      name: attr('name'),
      id: attr('id'),
      placeholder: attr('placeholder'),
      aria_label: attr('aria-label'),
      role: attr('role'),
    };
    for (const value of Object.values(values)) {
      if (value !== null && value.length > maxText) return null;
    }
    const matched = [];
    for (const [fieldId, selector] of Object.entries(contract)) {
      try {
        if (element.matches(selector)) matched.push(fieldId);
      } catch (_error) {
        return null;
      }
    }
    controls.push({
      control_id: 'control-' + index,
      control_index: index,
      tag,
      input_type: tag === 'input'
        ? ((element.getAttribute('type') || 'text').toLowerCase())
        : tag,
      name: values.name,
      id: values.id,
      placeholder: values.placeholder,
      aria_label: values.aria_label,
      role: values.role || implicitRole(element),
      labels,
      nearby_text: nearbyText,
      section_heading: headingText,
      fieldset_legend: legendText,
      adapter_fields: matched,
      ...(request.review ? {
        description: describedBy.value,
        options: tag === 'select'
          ? Array.from({length: Math.min(element.options.length, request.maxOptions + 1)},
              (_, i) => {
                const text = element.options[i].label;
                return text.length > maxText ? null : text;
              })
          : [],
      } : {}),
    });
  }
  return controls;
}"""


def extract_form_match_controls(page, *, selector_contract=None, check=None, review=False):
    """Extract bounded control metadata for ordered matching from one form page."""
    contract = validate_selector_contract(selector_contract)
    if check is not None:
        check()
    try:
        form_count = count_page_selector(page, "form", check=check)
        if check is not None:
            check()
        if form_count != 1:
            raise FormMatchEvidenceError("NO_FORM" if form_count == 0 else "AMBIGUOUS_FORM")
        forms = page.locator("form")
        raw = call_bounded_browser_operation(
            page, forms.first, "evaluate",
            _MATCH_CONTROL_SCRIPT, {"contract": contract, "review": review,
                                    "maxOptions": MAX_OPTIONS}, check=check,
        )
        if check is not None:
            check()
        if raw is None:
            raise FormMatchEvidenceError("INVALID_MATCH_EVIDENCE")
        return validate_controls(raw, allowed_adapter_fields=set(contract))
    except FormMatchEvidenceError:
        raise
    except (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
        raise
    except Exception:
        raise FormMatchEvidenceError("FORM_MATCH_EXTRACTION_FAILED") from None


def classify_match_control(control):
    """Run the shared ten-signal classifier on transient matching metadata."""
    metadata = {key: control.get(key) for key in (
        "tag", "input_type", "name", "id", "aria_label", "placeholder", "labels",
        "nearby_text", "section_heading", "fieldset_legend", "options",
    )}
    # A description may raise sensitivity even when labelledby won the match.
    if control.get("description") and control["description"] != control.get("nearby_text"):
        metadata["labels"] = [*control["labels"], control["description"]]
    analysis = analyze_controls([metadata])
    if analysis["status"] != "PASS":
        return None
    return analysis["fields"][0]


def _locator_descriptor(locator):
    return locator.evaluate("""element => {
      const tag = element.tagName.toLowerCase();
      const inputType = tag === 'input'
        ? (element.getAttribute('type') || 'text').toLowerCase()
        : tag;
      return {
        tag,
        input_type: inputType,
        name: element.getAttribute('name'),
        id: element.getAttribute('id'),
        visible: element.getClientRects().length > 0
          && getComputedStyle(element).visibility !== 'hidden'
          && getComputedStyle(element).display !== 'none'
          && !element.disabled
      };
    }""")


def _descriptor_matches(observed, control):
    return (
        type(observed) is dict
        and observed.get("visible") is True
        and observed.get("tag") == control.get("tag")
        and observed.get("input_type") == control.get("input_type")
        and observed.get("name") == control.get("name")
        and observed.get("id") == control.get("id")
    )


def matched_control_locator(page, control):
    """Return the exact control locator for one reviewed match, or fail closed."""
    validated = validate_controls([control])[0]
    name = validated.get("name")
    if type(name) is str and _SAFE_ATTRIBUTE_VALUE.fullmatch(name):
        locator = page.locator('form [name="' + name + '"]')
        if locator.count() == 1:
            try:
                observed = _locator_descriptor(locator)
            except Exception:
                observed = None
            if _descriptor_matches(observed, validated):
                return locator
    index = validated.get("control_index")
    if type(index) is int:
        locator = page.locator("form").locator("input,select,textarea").nth(index)
        if locator.count() == 1:
            try:
                observed = _locator_descriptor(locator)
            except Exception:
                observed = None
            if _descriptor_matches(observed, validated):
                return locator
    raise FormMatchEvidenceError("MATCHED_CONTROL_UNAVAILABLE")
