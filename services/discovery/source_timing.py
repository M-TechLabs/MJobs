"""Monotonic elapsed-duration validation shared by source collectors."""
import math


MAX_COLLECTION_DURATION_MS = 2_147_483_647


def valid_duration_ms(value):
    """Return a valid nonnegative 32-bit signed millisecond int, or None."""
    if type(value) is int and 0 <= value <= MAX_COLLECTION_DURATION_MS:
        return value
    return None


def monotonic_elapsed_ms(started, finished):
    """Return finite nonnegative elapsed milliseconds, or None if invalid."""
    if (isinstance(started, bool) or isinstance(finished, bool)
            or not isinstance(started, (int, float))
            or not isinstance(finished, (int, float))):
        return None
    if not (math.isfinite(started) and math.isfinite(finished)):
        return None
    elapsed_seconds = finished - started
    if not math.isfinite(elapsed_seconds) or elapsed_seconds < 0:
        return None
    scaled = elapsed_seconds * 1000.0
    if not math.isfinite(scaled):
        return None
    return valid_duration_ms(int(round(scaled)))
