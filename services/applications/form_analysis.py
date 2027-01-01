"""Bounded read-only extraction of application form control metadata."""
from __future__ import annotations

import math

from services.applications.semantic_fields import (
    map_semantic_field,
    metadata_contains_sensitive_taxonomy_alias,
    semantic_context_sensitivity,
    semantic_contract_version,
)
from workers.operations import (
    OperationCancelled,
    OperationControlUnavailable,
    OperationTimedOut,
)

MAX_CONTROLS = 100
MAX_OPTIONS = 100
MAX_METADATA_LENGTH = 500
DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE = 80.0


def is_valid_confidence_score(value: object) -> bool:
    """Return True iff value is a finite real score in [0, 100] (not a bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        numeric = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(numeric) and 0.0 <= numeric <= 100.0


def field_metadata_confidence(field: object) -> float:
    """Compute deterministic 0-100 confidence from safe metadata only.

    Callers must establish an explicit classification basis (for example a
    semantic taxonomy match or a reviewed ordinary-mock contract mapping)
    before using this score. Context-only matches stay below the default 80
    threshold and ambiguous or malformed fields fail closed at 0.
    """
    if not isinstance(field, dict) or field.get("ambiguous") is True:
        return 0.0
    score = 60.0
    if field.get("labels"):
        score += 25.0
    if field.get("aria_label"):
        score += 25.0
    if field.get("name"):
        score += 25.0
    if field.get("id"):
        score += 20.0
    if field.get("placeholder"):
        score += 5.0
    if field.get("input_type"):
        score += 5.0
    has_direct_identity = any((
        field.get("labels"),
        field.get("aria_label"),
        field.get("name"),
        field.get("id"),
    ))
    if not has_direct_identity and any((
        field.get("nearby_text"),
        field.get("section_heading"),
        field.get("fieldset_legend"),
    )):
        # Context-only matches stay below the default 80.0 admission gate.
        score = min(score, 70.0)
    return round(min(100.0, max(0.0, score)), 2)


def field_classification_confidence(field: object) -> float:
    """Compute deterministic 0-100 classification confidence from safe metadata."""
    if not isinstance(field, dict) or field.get("ambiguous") is True:
        return 0.0
    if not field.get("semantic_field_id"):
        return 0.0
    return field_metadata_confidence(field)


def analyze_field_confidences(analysis: object) -> dict[str, float] | None:
    """Project an analyze_controls result into {identity: confidence_score}."""
    if (not isinstance(analysis, dict)
            or analysis.get("status") != "PASS"
            or not isinstance(analysis.get("fields"), list)
            or not analysis["fields"]):
        return None
    scores: dict[str, float] = {}
    for field in analysis["fields"]:
        if not isinstance(field, dict) or field.get("ambiguous") is True:
            return None
        identity_key = field.get("id") or field.get("name")
        if not isinstance(identity_key, str) or not identity_key or identity_key in scores:
            return None
        scores[identity_key] = field_classification_confidence(field)
    return scores


def evaluate_field_classification_confidence(
    analysis: object,
    *,
    minimum_confidence: float = DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE,
) -> dict:
    """Fail-closed numeric gate over per-field classification confidence scores."""
    if not is_valid_confidence_score(minimum_confidence):
        return {
            "passed": False,
            "minimum_confidence": None,
            "min_observed_confidence": None,
            "failing_fields": [],
            "reason": "INVALID_MINIMUM_CONFIDENCE",
        }
    threshold = float(minimum_confidence)
    if (not isinstance(analysis, dict)
            or analysis.get("status") != "PASS"
            or not isinstance(analysis.get("fields"), list)
            or not analysis["fields"]):
        return {
            "passed": False,
            "minimum_confidence": threshold,
            "min_observed_confidence": None,
            "failing_fields": [],
            "reason": "INVALID_FORM_ANALYSIS",
        }
    failing_fields = []
    min_observed: float | None = None
    for index, field in enumerate(analysis["fields"]):
        if not isinstance(field, dict):
            return {
                "passed": False,
                "minimum_confidence": threshold,
                "min_observed_confidence": None,
                "failing_fields": [],
                "reason": "INVALID_FORM_ANALYSIS",
            }
        if field.get("ambiguous") is True:
            score: float | None = 0.0
            reason = "AMBIGUOUS_CONTROL_IDENTITY"
        elif "classification_confidence" in field:
            raw_score = field["classification_confidence"]
            if not is_valid_confidence_score(raw_score):
                score = None
                reason = "MISSING_OR_INVALID_CONFIDENCE"
            else:
                score = float(raw_score)
                reason = "BELOW_THRESHOLD"
        else:
            score = field_classification_confidence(field)
            reason = "BELOW_THRESHOLD"
        if score is not None:
            min_observed = score if min_observed is None else min(min_observed, score)
        if score is None or score < threshold:
            failing_fields.append({
                "index": field.get("index", index),
                "identity": field.get("id") or field.get("name"),
                "classification_confidence": score,
                "reason": reason,
            })
    return {
        "passed": not failing_fields,
        "minimum_confidence": threshold,
        "min_observed_confidence": min_observed,
        "failing_fields": failing_fields,
        "reason": "FIELD_CLASSIFICATION_CONFIDENCE_BELOW_THRESHOLD" if failing_fields else None,
    }

def call_bounded_browser_operation(page, locator, method: str, *args, check=None):
    """Run a Playwright locator operation with cancellation at the worker deadline."""
    if check is not None:
        check()
    remaining = getattr(check, "remaining_seconds", None) if check is not None else None
    operation = getattr(locator, method)
    if not callable(remaining):
        return operation(*args)

    timeout = max(1, min(10000, int(remaining() * 1000)))
    sync = getattr(page, "_sync", None)
    implementation = getattr(locator, "_impl_obj", None)
    async_operation = getattr(implementation, method, None)
    if not callable(sync) or not callable(async_operation):
        raise OperationControlUnavailable()

    import asyncio

    async def run_with_deadline():
        try:
            if method == "evaluate":
                if len(args) == 1:
                    operation_result = async_operation(args[0], None, timeout)
                elif len(args) == 2:
                    operation_result = async_operation(args[0], args[1], timeout)
                else:
                    operation_result = async_operation(*args, timeout=timeout)
            else:
                operation_result = async_operation(*args)
            return await asyncio.wait_for(operation_result, timeout=timeout / 1000)
        except OperationTimedOut:
            # OperationTimedOut subclasses TimeoutError; preserve the durable
            # worker-control exception instead of treating it as wait_for's timer.
            raise
        except asyncio.TimeoutError:
            if check is not None:
                check()
                if timeout < 10000:
                    remaining_after_timeout = getattr(check, "remaining_seconds", None)
                    if callable(remaining_after_timeout):
                        wait_seconds = remaining_after_timeout()
                        if wait_seconds > 0:
                            await asyncio.sleep(wait_seconds)
                        check()
            raise OperationTimedOut("browser selector deadline expired") from None

    return sync(run_with_deadline())


def count_page_selector(
    page, selector: str, *, check=None, scope_selector=None, base_locator=None,
) -> int:
    """Count CSS matches with Playwright's native selector semantics and worker budget."""
    if base_locator is not None:
        locator = base_locator.locator(selector)
    elif scope_selector:
        locator = page.locator(scope_selector).locator(selector)
    else:
        locator = page.locator(selector)
    count = call_bounded_browser_operation(page, locator, "count", check=check)
    if check is not None:
        check()
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError("BROWSER_SELECTOR_COUNT_INVALID")
    return count

_CONTROL_TAGS = {"input", "select", "textarea"}
_CONTROL_KEYS = {
    "tag", "label", "labels", "name", "id", "placeholder", "aria_label",
    "input_type", "nearby_text", "section_heading", "fieldset_legend", "options",
    "unsafe_text_context",
}
_FORBIDDEN_KEYS = {
    "value", "current_value", "selected_value", "checked", "secret", "cookie",
    "credential", "password", "token", "answer",
}

_DOM_METADATA_SCRIPT = r"""form => {
  // Rendered semantic text can be static copy or a current answer. Detect only
  // whether it exists; never return its content.
  const hasRenderedText = node => Boolean(node && String(node.textContent || '').trim());
  const doc = form.ownerDocument || document;
  const formId = form.getAttribute('id') || '';
  const idOccurrences = formId
    ? Array.from(doc.querySelectorAll('[id]'))
      .filter(node => node.getAttribute('id') === formId).length
    : 1;
  const ambiguousForm = Boolean(formId && idOccurrences !== 1);
  const ambiguousFormOwner = Array.from(
    doc.querySelectorAll('input[form],select[form],textarea[form]')
  ).some(element => element.form !== form);
  const controls = Array.from(doc.querySelectorAll('input,select,textarea'))
    .filter(element => element.form === form
      && !element.matches(':disabled'))
    .slice(0, 101);
  return {
    ambiguous_form: ambiguousForm,
    ambiguous_form_owner: ambiguousFormOwner,
    controls: controls.map(element => {
    const tag = element.tagName.toLowerCase();
    const labelNodes = Array.from(element.labels || []);
    let section = element.parentElement;
    let unsafeHeading = false;
    while (section && section !== form.parentElement) {
      if (section.matches('section,article,main,form')) {
        const headings = Array.from(section.querySelectorAll('h1,h2,h3,h4,h5,h6'));
        if (headings.some(hasRenderedText)) {
          unsafeHeading = true;
          break;
        }
      }
      section = section.parentElement;
    }
    let unsafeLegend = false;
    let fieldset = element.closest('fieldset');
    while (fieldset) {
      const legends = Array.from(fieldset.querySelectorAll('legend'))
        .filter(legend => legend.closest('fieldset') === fieldset);
      if (legends.length > 1 || legends.some(hasRenderedText)) {
        unsafeLegend = true;
        break;
      }
      const parent = fieldset.parentElement;
      fieldset = parent ? parent.closest('fieldset') : null;
    }
    const unsafeText = labelNodes.some(hasRenderedText) || unsafeHeading || unsafeLegend;
    return {
      tag,
      labels: [],
      name: element.getAttribute('name'),
      id: element.getAttribute('id'),
      placeholder: element.getAttribute('placeholder'),
      aria_label: element.getAttribute('aria-label'),
      input_type: tag === 'input' ? (element.getAttribute('type') || 'text') : null,
      nearby_text: null,
      section_heading: null,
      fieldset_legend: null,
      unsafe_text_context: unsafeText,
      options: tag === 'select'
        ? Array.from(element.options).slice(0, 101).map(option => option.label)
        : []
    };
    })
  };
}"""


def _unknown(reason: str) -> dict:
    return {"status": "UNKNOWN", "reason": reason, "fields": []}


def _normalize_text(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > MAX_METADATA_LENGTH:
        raise ValueError("INVALID_TEXT_METADATA")
    normalized = " ".join(value.split())
    return normalized or None


def _option_labels(values):
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > MAX_OPTIONS:
        raise ValueError("INVALID_OPTION_METADATA")
    labels = []
    for value in values:
        if isinstance(value, str):
            label = value
        elif isinstance(value, dict):
            # Option values are deliberately ignored; only their visible labels are metadata.
            label = value.get("label")
        else:
            raise ValueError("INVALID_OPTION_METADATA")
        normalized = _normalize_text(label)
        if normalized and normalized not in labels:
            labels.append(normalized)
    return labels


def _sensitivity(field: dict) -> str:
    return semantic_context_sensitivity(field)


_CONTEXT_SENSITIVITY_KEYS = ("nearby_text", "section_heading", "fieldset_legend")


def _legacy_sensitivity(field: dict):
    sensitivity = _sensitivity(field)
    semantic = map_semantic_field(field)
    if (sensitivity == "STANDARD" and semantic
            and semantic["classification"] == "sensitive"):
        sensitivity = "SENSITIVE"
    return sensitivity, semantic


def _combine_sensitivity(*values: str) -> str:
    if "UNKNOWN" in values:
        return "UNKNOWN"
    if "CREDENTIAL" in values:
        return "CREDENTIAL"
    if "SENSITIVE" in values:
        return "SENSITIVE"
    return "STANDARD"


def _merged_sensitivity(field: dict, semantic):
    """Keep sensitivity monotonic when static context metadata is merged."""
    sensitivity = _sensitivity(field)
    if (sensitivity == "STANDARD" and semantic
            and semantic["classification"] == "sensitive"):
        sensitivity = "SENSITIVE"
    base = {key: value for key, value in field.items()
            if key not in _CONTEXT_SENSITIVITY_KEYS}
    base_sensitivity, _base_semantic = _legacy_sensitivity(base)
    if metadata_contains_sensitive_taxonomy_alias(base):
        # Camel/acronym identifier spellings (for example "authorizedToWork" or
        # "desiredSalary") can match a sensitive taxonomy alias without matching
        # the bounded context regex. Keep the classification monotonic.
        base_sensitivity = _combine_sensitivity(base_sensitivity, "SENSITIVE")
    context = {"input_type": field.get("input_type")}
    context.update({key: field.get(key) for key in _CONTEXT_SENSITIVITY_KEYS
                    if field.get(key) is not None})
    context_sensitivity, _context_semantic = _legacy_sensitivity(context)
    if metadata_contains_sensitive_taxonomy_alias(context):
        context_sensitivity = _combine_sensitivity(
            context_sensitivity, "SENSITIVE",
        )
    return _combine_sensitivity(
        sensitivity, base_sensitivity, context_sensitivity,
    )


def analyze_controls(controls) -> dict:
    """Return safe metadata only; malformed or ambiguous inputs fail closed."""
    if not isinstance(controls, list):
        return _unknown("INVALID_CONTROL_LIST")
    if not controls:
        return _unknown("NO_FORM_CONTROLS")
    if len(controls) > MAX_CONTROLS:
        return _unknown("CONTROL_LIMIT_EXCEEDED")

    fields = []
    try:
        for index, control in enumerate(controls):
            if not isinstance(control, dict):
                raise ValueError("INVALID_CONTROL_METADATA")
            keys = {str(key).casefold() for key in control}
            if keys & _FORBIDDEN_KEYS:
                return _unknown("FORBIDDEN_VALUE_METADATA")
            if not keys.issubset(_CONTROL_KEYS):
                raise ValueError("INVALID_CONTROL_METADATA")
            if control.get("unsafe_text_context") is True:
                return _unknown("UNSAFE_TEXT_CONTEXT")
            tag = control.get("tag")
            if not isinstance(tag, str) or tag.casefold() not in _CONTROL_TAGS:
                raise ValueError("INVALID_CONTROL_METADATA")
            labels = control.get("labels")
            if labels is None:
                labels = []
            elif isinstance(labels, str):
                labels = [labels]
            if not isinstance(labels, list) or len(labels) > 20:
                raise ValueError("INVALID_LABEL_METADATA")
            normalized_labels = []
            for label in labels:
                normalized = _normalize_text(label)
                if normalized and normalized not in normalized_labels:
                    normalized_labels.append(normalized)
            singular_label = _normalize_text(control.get("label"))
            if singular_label and singular_label not in normalized_labels:
                normalized_labels.append(singular_label)
            options = _option_labels(control.get("options"))
            field = {
                "index": index,
                "tag": tag.casefold(),
                "labels": normalized_labels,
                "name": _normalize_text(control.get("name")),
                "id": _normalize_text(control.get("id")),
                "placeholder": _normalize_text(control.get("placeholder")),
                "aria_label": _normalize_text(control.get("aria_label")),
                "input_type": _normalize_text(control.get("input_type")),
                "nearby_text": _normalize_text(control.get("nearby_text")),
                "section_heading": _normalize_text(control.get("section_heading")),
                "fieldset_legend": _normalize_text(control.get("fieldset_legend")),
                "options": options,
                "ambiguous": False,
            }
            if not any((field["labels"], field["name"], field["id"], field["placeholder"],
                        field["aria_label"], field["nearby_text"], field["section_heading"],
                        field["fieldset_legend"], field["options"])):
                raise ValueError("UNIDENTIFIABLE_CONTROL")
            semantic = map_semantic_field(field)
            field["sensitivity"] = _merged_sensitivity(field, semantic)
            field["semantic_contract_version"] = semantic_contract_version()
            field["semantic_field_id"] = semantic["id"] if semantic else None
            field["semantic_classification"] = semantic["classification"] if semantic else None
            field["offline_eligible"] = bool(
                semantic and semantic["offline_allowed"]
                and semantic["classification"] == "standard"
                and field["sensitivity"] == "STANDARD"
            )
            fields.append(field)
    except ValueError as error:
        return _unknown(str(error) or "INVALID_CONTROL_METADATA")

    ids = {}
    names = {}
    bare_labels = {}
    for field in fields:
        if field["id"]:
            ids.setdefault(field["id"].casefold(), []).append(field)
        if field["name"]:
            names.setdefault(field["name"].casefold(), []).append(field)
        if not field["id"] and not field["name"] and len(field["labels"]) == 1:
            bare_labels.setdefault(field["labels"][0].casefold(), []).append(field)
    ambiguous = False
    for groups in (ids, bare_labels):
        for rows in groups.values():
            if len(rows) > 1:
                ambiguous = True
                for field in rows:
                    field["ambiguous"] = True
    for rows in names.values():
        if len(rows) <= 1:
            continue
        # HTML input types are ASCII case-insensitive. Only a homogeneous
        # radio or checkbox group may legitimately repeat a field name;
        # duplicate names across differing input types remain ambiguous.
        input_types = {(field["input_type"] or "").casefold() for field in rows}
        if len(input_types) == 1 and input_types <= {"radio", "checkbox"}:
            continue
        ambiguous = True
        for field in rows:
            field["ambiguous"] = True
    for field in fields:
        if field["ambiguous"]:
            field["offline_eligible"] = False
    return {
        "status": "UNKNOWN" if ambiguous else "PASS",
        "reason": "AMBIGUOUS_CONTROL_IDENTITY" if ambiguous else None,
        "fields": fields,
    }


def analyze_questionnaire(questionnaire) -> dict:
    """Project mock-question metadata through the same safe control analyzer."""
    if not isinstance(questionnaire, dict) or not isinstance(questionnaire.get("questions"), list):
        return _unknown("INVALID_QUESTIONNAIRE_METADATA")
    questions = questionnaire["questions"]
    if not questions or len(questions) > MAX_CONTROLS:
        return _unknown("QUESTION_LIMIT_EXCEEDED" if len(questions) > MAX_CONTROLS
                        else "NO_QUESTION_METADATA")
    controls = []
    for question in questions:
        if not isinstance(question, dict):
            return _unknown("INVALID_QUESTION_METADATA")
        raw_tag = question.get("tag")
        raw_type = question.get("input_type", question.get("type"))
        tag = raw_tag if isinstance(raw_tag, str) else "input"
        if tag.casefold() not in _CONTROL_TAGS:
            tag = raw_type.casefold() if isinstance(raw_type, str) and raw_type.casefold() in _CONTROL_TAGS else "input"
        options = question.get("options")
        if isinstance(options, list):
            options = [option.get("label") if isinstance(option, dict) else option
                       for option in options]
        controls.append({
            "tag": tag,
            "label": question.get("label"),
            "labels": question.get("labels"),
            "name": question.get("name"),
            "id": question.get("id"),
            "placeholder": question.get("placeholder"),
            "aria_label": question.get("aria_label", question.get("aria-label")),
            "input_type": raw_type,
            "nearby_text": question.get("nearby_text"),
            "section_heading": question.get("section_heading"),
            "fieldset_legend": question.get("fieldset_legend"),
            "options": options,
        })
    return analyze_controls(controls)


def analyze_form_page(page, *, check=None) -> dict:
    """Extract metadata from one already-loaded DOM form without interacting with controls."""
    if check is not None:
        check()
    try:
        form_count = count_page_selector(page, "form", check=check)
        if check is not None:
            check()
        if form_count != 1:
            return _unknown("NO_FORM" if form_count == 0 else "AMBIGUOUS_FORM")
        forms = page.locator("form")
        result = call_bounded_browser_operation(
            page, forms.first, "evaluate", _DOM_METADATA_SCRIPT, check=check
        )
        if check is not None:
            check()
        if isinstance(result, dict):
            if result.get("ambiguous_form") is True:
                return _unknown("AMBIGUOUS_FORM")
            controls = result.get("controls")
            ambiguous_form_owner = result.get("ambiguous_form_owner") is True
        else:
            controls = result
            ambiguous_form_owner = False
        analysis = analyze_controls(controls)
        if (ambiguous_form_owner and isinstance(analysis, dict)
                and analysis.get("fields")):
            for field in analysis["fields"]:
                if isinstance(field, dict):
                    field["ambiguous"] = True
                    field["offline_eligible"] = False
            if analysis.get("status") == "PASS":
                analysis = {
                    **analysis,
                    "status": "UNKNOWN",
                    "reason": "AMBIGUOUS_CONTROL_IDENTITY",
                }
        return analysis
    except (OperationCancelled, OperationTimedOut, OperationControlUnavailable):
        # Preserve durable stop/control failures instead of returning form metadata.
        raise
    except Exception:
        if check is not None:
            check()
        # Do not persist exception text: browser errors can contain page data.
        return _unknown("DOM_ANALYSIS_FAILED")
