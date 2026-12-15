"""Pure OCR source-precedence decision for one attested form observation.

This module deliberately does not inspect a page or authorize an OCR action.
Callers must supply three source-specific attestations from the same complete,
current form/control observation. The result is only a fixed precedence code.
"""

OCR_FALLBACK_ELIGIBLE = "OCR_FALLBACK_ELIGIBLE"
SOURCE_DATA_AVAILABLE = "SOURCE_DATA_AVAILABLE"
MANUAL_REVIEW_REQUIRED = "MANUAL_REVIEW_REQUIRED"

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
