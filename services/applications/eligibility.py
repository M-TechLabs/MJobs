"""Pure salary-minimum eligibility rule for application admission.

Deterministic and side-effect free: no I/O, persistence, provider or browser
access. A missing salary passes; a known salary at or above the minimum passes;
a known salary below the minimum is refused. Malformed known values fail closed.
"""

import math

SALARY_BELOW_MINIMUM = "SALARY_BELOW_MINIMUM"
SALARY_MALFORMED = "SALARY_MALFORMED"


def _is_finite_real(value):
    if not (isinstance(value, (int, float)) and not isinstance(value, bool)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def evaluate_salary_minimum(salary, minimum):
    """Return ``(allowed, reason)`` for one salary against a configured minimum.

    ``salary`` of ``None`` means unknown and passes with reason ``None``.
    A non-finite, negative, boolean or non-numeric known salary returns
    ``(False, SALARY_MALFORMED)``. A known salary strictly below ``minimum``
    returns ``(False, SALARY_BELOW_MINIMUM)``. An invalid minimum raises
    ``ValueError`` because configuration errors must not be silently accepted.
    """
    if not _is_finite_real(minimum) or minimum < 0:
        raise ValueError("minimum salary must be a finite non-negative number")
    if salary is None:
        return True, None
    if not _is_finite_real(salary) or salary < 0:
        return False, SALARY_MALFORMED
    if salary < minimum:
        return False, SALARY_BELOW_MINIMUM
    return True, None
