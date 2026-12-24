"""Keep pytest-xdist report serialization working for unittest subtests.

pytest 9 serializes unittest ``subTest()`` keyword arguments verbatim, but
pytest-xdist sends every subtest report to the controller through execnet,
which only transports basic values and cannot encode lone surrogates. Tests
that label subtests with enums, callables, paths, datetimes or exception
objects then fail in the worker before the outcome is sent. Only the display
context is affected; transport a safe representation of its values.
"""
from __future__ import annotations

import pytest


def _text(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return value.encode("utf-8", "backslashreplace").decode("ascii")
    return value


def _safe(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, str):
        return _text(str(value))
    if isinstance(value, bytes):
        return _text(bytes(value).decode("utf-8", "backslashreplace"))
    if isinstance(value, dict):
        return {str(_safe(key)): _safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_safe(item) for item in value]
    from _pytest._io.saferepr import saferepr

    return _text(saferepr(value))


@pytest.hookimpl(tryfirst=True)
def pytest_report_to_serializable(report):
    from _pytest.subtests import SubtestReport

    if not isinstance(report, SubtestReport):
        return None
    # Serialize as a plain TestReport first: SubtestReport._to_json() deep-copies
    # subtest arguments (via dataclasses.asdict), which fails for objects such as
    # bound methods as well as for non-transportable ones.
    from _pytest.reports import TestReport

    data = TestReport._to_json(report)
    data.pop("context", None)
    context = report.context
    data["_report_type"] = "SubTestReport"
    data["_subtest.context"] = {
        "msg": None if context.msg is None else _text(str(context.msg)),
        "kwargs": {
            str(_safe(key)): _safe(value)
            for key, value in dict(context.kwargs).items()
        },
    }
    return data
