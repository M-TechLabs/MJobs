"""Pure OCR source-precedence decision for one attested form observation.

This module deliberately does not inspect a page or authorize an OCR action.
Callers must supply three source-specific attestations from the same complete,
current form/control observation. The result is only a fixed precedence code.
"""
import re

OCR_FALLBACK_ELIGIBLE = "OCR_FALLBACK_ELIGIBLE"
SOURCE_DATA_AVAILABLE = "SOURCE_DATA_AVAILABLE"
MANUAL_REVIEW_REQUIRED = "MANUAL_REVIEW_REQUIRED"

_SAFE_REASON = re.compile(r"[A-Z][A-Z0-9_]{0,79}\Z")
_MAX_FIELDS = 100
_ANALYSIS_KEYS = {"status", "reason", "fields"}
_FIELD_KEYS = {"id", "name", "type", "required", "review_reason"}

_ATTESTATION_KEYS = {
    "source",
    "availability",
    "provider_id",
    "form_id",
    "form_revision",
    "control_id",
    "control_revision",
    "observation_id",
    "complete",
    "current",
}


def _attestation_identity(attestation, expected_source):
    """Validate a source assertion and return its private comparison identity."""
    if type(attestation) is not dict or set(attestation) != _ATTESTATION_KEYS:
        return None
    source = attestation["source"]
    if type(source) is not str or source != expected_source:
        return None
    availability = attestation["availability"]
    if type(availability) is not str or availability not in ("USABLE", "ABSENT"):
        return None
    if attestation["complete"] is not True or attestation["current"] is not True:
        return None

    identity_text = (
        attestation["provider_id"],
        attestation["form_id"],
        attestation["control_id"],
        attestation["observation_id"],
    )
    if any(type(value) is not str or not value or value.strip() != value
           for value in identity_text):
        return None

    form_revision = attestation["form_revision"]
    control_revision = attestation["control_revision"]
    if (type(form_revision) is not int or form_revision < 1
            or type(control_revision) is not int or control_revision < 1):
        return None
    return (*identity_text, form_revision, control_revision)


def decide_form_source_precedence(
    *,
    dom_attestation=None,
    accessibility_attestation=None,
    provider_metadata_attestation=None,
    trusted_server_ocr_capability=None,
):
    """Return one fixed source-precedence code, without retaining evidence.

    Each attestation has exactly these fields: ``source`` (``dom``,
    ``accessibility``, or ``provider_metadata``), ``availability`` (``USABLE``
    or ``ABSENT``), ``provider_id``, ``form_id``, positive integer
    ``form_revision``, ``control_id``, positive integer ``control_revision``,
    ``observation_id``, and literal-true ``complete`` and ``current`` flags.
    The identity and both revisions must match across all three attestations.

    ``trusted_server_ocr_capability`` must be the literal boolean ``True`` for
    an all-absent observation to be OCR-fallback eligible. This result reports
    precedence only; it does not authorize, invoke, or configure OCR.
    """
    if (trusted_server_ocr_capability is not True
            and trusted_server_ocr_capability is not False):
        return MANUAL_REVIEW_REQUIRED

    attestations = (
        (dom_attestation, "dom"),
        (accessibility_attestation, "accessibility"),
        (provider_metadata_attestation, "provider_metadata"),
    )
    identities = []
    availabilities = []
    for attestation, source in attestations:
        identity = _attestation_identity(attestation, source)
        if identity is None:
            return MANUAL_REVIEW_REQUIRED
        identities.append(identity)
        availabilities.append(attestation["availability"])

    if identities[0] != identities[1] or identities[0] != identities[2]:
        return MANUAL_REVIEW_REQUIRED
    if "USABLE" in availabilities:
        return SOURCE_DATA_AVAILABLE
    if (availabilities == ["ABSENT", "ABSENT", "ABSENT"]
            and trusted_server_ocr_capability is True):
        return OCR_FALLBACK_ELIGIBLE
    return MANUAL_REVIEW_REQUIRED


def _valid_safe_analysis(analysis):
    if type(analysis) is not dict:
        return False
    if set(analysis) not in (_ANALYSIS_KEYS, _ANALYSIS_KEYS | {"dynamic_review"}):
        return False
    status = analysis.get("status")
    reason = analysis.get("reason")
    fields = analysis.get("fields")
    if status not in ("ANALYZED", "REVIEW_REQUIRED", "UNKNOWN"):
        return False
    if reason is not None and (
            type(reason) is not str or not _SAFE_REASON.fullmatch(reason)):
        return False
    if type(fields) is not list or len(fields) > _MAX_FIELDS:
        return False
    for field in fields:
        if type(field) is not dict or set(field) != _FIELD_KEYS:
            return False
        for key in ("id", "name"):
            value = field[key]
            if value is not None and type(value) is not str:
                return False
        if type(field["type"]) is not str or type(field["required"]) is not bool:
            return False
        review_reason = field["review_reason"]
        if review_reason is not None and (
                type(review_reason) is not str
                or not _SAFE_REASON.fullmatch(review_reason)):
            return False
    return True


def derive_form_source_precedence(
    analysis,
    *,
    provider_id,
    form_id,
    observation_id,
    dom_available=None,
    accessibility_available=None,
    trusted_server_ocr_capability=None,
):
    """Apply source precedence to one bounded, value-free form review report.

    ``analysis`` is the durable worker's safe report
    (``status``, ``reason``, ``fields`` and optionally ``dynamic_review``).
    Static HTML analysis observes form/provider metadata only; it does not
    observe a rendered DOM or accessibility tree. Those source observations
    therefore default to ``None`` (unobserved), never to ``ABSENT``: an empty
    static markup result cannot establish that a custom-rendered DOM or
    accessibility tree lacks the information.

    A current, complete metadata observation containing fields proves source
    data is available, so OCR is not eligible even when other sources were not
    observed. Otherwise both DOM and accessibility availability must be
    explicitly supplied as ``USABLE`` or ``ABSENT`` and all three attestations
    must pass ``decide_form_source_precedence``. ``OCR_FALLBACK_ELIGIBLE`` is
    still only a precedence code: this function never invokes, configures or
    authorizes OCR execution.
    """
    if (trusted_server_ocr_capability is not True
            and trusted_server_ocr_capability is not False):
        return MANUAL_REVIEW_REQUIRED
    for value in (provider_id, form_id, observation_id):
        if type(value) is not str or not value or value.strip() != value:
            return MANUAL_REVIEW_REQUIRED
    for value in (dom_available, accessibility_available):
        if value is not None and (
                type(value) is not str or value not in ("USABLE", "ABSENT")):
            return MANUAL_REVIEW_REQUIRED
    if not _valid_safe_analysis(analysis):
        return MANUAL_REVIEW_REQUIRED

    status = analysis["status"]
    reason = analysis["reason"]
    fields = analysis["fields"]
    has_metadata = bool(fields)
    if status == "UNKNOWN":
        return MANUAL_REVIEW_REQUIRED
    if reason is not None and not has_metadata:
        return MANUAL_REVIEW_REQUIRED
    if status == "ANALYZED" and reason is not None:
        return MANUAL_REVIEW_REQUIRED
    if status == "REVIEW_REQUIRED" and not has_metadata:
        return MANUAL_REVIEW_REQUIRED

    if dom_available is None or accessibility_available is None:
        return SOURCE_DATA_AVAILABLE if has_metadata else MANUAL_REVIEW_REQUIRED

    metadata_availability = "USABLE" if has_metadata else "ABSENT"
    attestations = {}
    for source, availability in (
        ("dom", dom_available),
        ("accessibility", accessibility_available),
        ("provider_metadata", metadata_availability),
    ):
        attestations[source] = {
            "source": source,
            "availability": availability,
            "provider_id": provider_id,
            "form_id": form_id,
            "form_revision": 1,
            "control_id": "form-controls",
            "control_revision": 1,
            "observation_id": observation_id,
            "complete": True,
            "current": True,
        }
    decision = decide_form_source_precedence(
        dom_attestation=attestations["dom"],
        accessibility_attestation=attestations["accessibility"],
        provider_metadata_attestation=attestations["provider_metadata"],
        trusted_server_ocr_capability=trusted_server_ocr_capability,
    )
    return (decision if decision in {
        MANUAL_REVIEW_REQUIRED, SOURCE_DATA_AVAILABLE, OCR_FALLBACK_ELIGIBLE,
    } else MANUAL_REVIEW_REQUIRED)
