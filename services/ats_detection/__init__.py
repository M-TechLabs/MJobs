"""Evidence-based ATS detection, separate from ATS application support."""

from services.ats_detection.detector import (
    ATSDetectionCandidate,
    ATSDetectionResult,
    DETECTION_SIGNALS,
    detect_ats,
)

__all__ = [
    "ATSDetectionCandidate",
    "ATSDetectionResult",
    "DETECTION_SIGNALS",
    "detect_ats",
]
