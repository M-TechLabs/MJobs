"""Durable control propagation for budgeted, inspection-only browser work."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from services.applications.adapters.breezy import BreezyApplicationAdapter
from services.applications.adapters.teamtailor import TeamtailorApplicationAdapter
from services.applications.form_analysis import analyze_controls, call_bounded_browser_operation
from workers.operations import OperationCancelled, OperationControlUnavailable, OperationTimedOut


class _Budget:
    def __call__(self):
        pass

    def remaining_seconds(self):
        return 1


def _control_failures():
    return (OperationCancelled("cancelled"), OperationTimedOut("expired"),
            OperationControlUnavailable())


def _adapters():
    return (("breezy", BreezyApplicationAdapter()),
            ("teamtailor", TeamtailorApplicationAdapter()))


def _analysis():
    return analyze_controls([{"tag": "input", "input_type": "email",
                              "name": "email", "aria_label": "Email address"}])


class _NativePage:
    """Counts succeed; evaluation can lack support or emit a durable stop."""
    def __init__(self, *, failure=None, evaluation_supported=True):
        self.failure = failure
        self.evaluation_supported = evaluation_supported
        self.evaluations = 0
        self._sync = asyncio.run

    def locator(self, selector):
        return _NativeLocator(self, selector)


class _NativeLocator:
    def __init__(self, page, selector):
        self.page, self.selector = page, selector
        self._impl_obj = SimpleNamespace(count=self._count)
        if page.evaluation_supported:
            self._impl_obj.evaluate = self._evaluate

    @property
    def first(self):
        return self

    def locator(self, selector):
        return _NativeLocator(self.page, selector)

    def count(self):
        raise AssertionError("A budgeted read must not use public count")

    def evaluate(self, *args):
        raise AssertionError("A budgeted read must not use public evaluate")

    async def _count(self):
        return int(self.selector in {"form", "input, select, textarea"})

    async def _evaluate(self, expression, arg=None, timeout=None):
        self.page.evaluations += 1
        if self.page.failure is not None:
            raise self.page.failure
        return []


class ApplicationBrowserControlTests(unittest.TestCase):
    def test_missing_bridge_is_a_durable_error_without_public_fallback(self):
        async def native(*args):
            self.fail("Unavailable control must not start native work")

        for method in ("count", "evaluate"):
            for missing in ("sync", "implementation", "operation"):
                with self.subTest(method=method, missing=missing):
                    public = Mock(side_effect=AssertionError("Unbounded fallback"))
                    bridge = Mock(side_effect=asyncio.run)
                    implementation = SimpleNamespace(**{method: native})
                    locator = SimpleNamespace(**{method: public}, _impl_obj=implementation)
                    page = SimpleNamespace(_sync=bridge)
                    if missing == "sync":
                        page._sync = None
                    elif missing == "implementation":
                        locator._impl_obj = None
                    else:
                        setattr(implementation, method, None)
                    with self.assertRaisesRegex(OperationControlUnavailable,
                                                "^OPERATION_CONTROL_UNAVAILABLE$"):
                        call_bounded_browser_operation(page, locator, method, check=_Budget())
                    public.assert_not_called()
                    bridge.assert_not_called()

    def test_adapters_propagate_unavailable_initial_control(self):
        for name, adapter in _adapters():
            with self.subTest(adapter=name):
                public_count = Mock(side_effect=AssertionError("Unbounded fallback"))
                page = SimpleNamespace(locator=Mock(return_value=SimpleNamespace(count=public_count)))
                with self.assertRaises(OperationControlUnavailable):
                    adapter.analyze_page(page, check=_Budget())
                public_count.assert_not_called()

    def test_adapters_propagate_unavailable_state_evaluation(self):
        for name, adapter in _adapters():
            page = _NativePage(evaluation_supported=False)
            with self.subTest(adapter=name), patch(
                    f"services.applications.adapters.{name}.analyze_form_page",
                    return_value=_analysis()):
                with self.assertRaises(OperationControlUnavailable):
                    adapter.analyze_page(page, check=_Budget())
                self.assertEqual(page.evaluations, 0)

    def test_breezy_label_reanalysis_propagates_unavailable_control(self):
        page = _NativePage(evaluation_supported=False)
        with self.assertRaises(OperationControlUnavailable):
            BreezyApplicationAdapter._reanalyze_recognized_labels(page, check=_Budget())
        self.assertEqual(page.evaluations, 0)

    def test_async_locator_durable_stops_keep_their_identity_through_adapters(self):
        for name, adapter in _adapters():
            for failure in _control_failures():
                page = _NativePage(failure=failure)
                with self.subTest(adapter=name, failure=type(failure).__name__), patch(
                        f"services.applications.adapters.{name}.analyze_form_page",
                        return_value=_analysis()):
                    with self.assertRaises(type(failure)) as raised:
                        adapter.analyze_page(page, check=_Budget())
                    self.assertIs(raised.exception, failure)
                    self.assertEqual(page.evaluations, 1)

    def test_breezy_label_reanalysis_preserves_async_durable_stops(self):
        for failure in _control_failures():
            page = _NativePage(failure=failure)
            with self.subTest(failure=type(failure).__name__):
                with self.assertRaises(type(failure)) as raised:
                    BreezyApplicationAdapter._reanalyze_recognized_labels(page, check=_Budget())
                self.assertIs(raised.exception, failure)
                self.assertEqual(page.evaluations, 1)

    def test_checkpoint_stop_starts_no_browser_operation(self):
        for failure in _control_failures():
            with self.subTest(failure=type(failure).__name__):
                public = Mock(side_effect=AssertionError("Unbounded fallback"))
                bridge = Mock(side_effect=asyncio.run)
                check = Mock(side_effect=failure)
                check.remaining_seconds = Mock(return_value=1)
                with self.assertRaises(type(failure)) as raised:
                    call_bounded_browser_operation(SimpleNamespace(_sync=bridge),
                                                   SimpleNamespace(count=public), "count", check=check)
                self.assertIs(raised.exception, failure)
                public.assert_not_called()
                bridge.assert_not_called()
                check.remaining_seconds.assert_not_called()

    def test_expired_async_wait_cancels_once_without_replay(self):
        started, cancelled = [], []

        async def count():
            started.append(True)
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(True)

        public = Mock(side_effect=AssertionError("Unbounded fallback"))
        page = SimpleNamespace(_sync=asyncio.run)
        locator = SimpleNamespace(count=public, _impl_obj=SimpleNamespace(count=count))
        check = _Budget()
        check.remaining_seconds = lambda: .01
        with self.assertRaises(OperationTimedOut):
            call_bounded_browser_operation(page, locator, "count", check=check)
        self.assertEqual(started, [True])
        self.assertEqual(cancelled, [True])
        public.assert_not_called()

    def test_available_budgeted_control_returns_native_result(self):
        page = _NativePage()
        self.assertEqual(call_bounded_browser_operation(
            page, page.locator("form"), "count", check=_Budget()), 1)

    def test_budgeted_evaluate_receives_native_timeout_but_count_does_not(self):
        class Locator:
            def __init__(self):
                self._impl_obj = self
                self.seen = []

            async def count(self):
                self.seen.append(("count", None))
                return 1

            async def evaluate(self, expression, arg, timeout):
                self.seen.append(("evaluate", expression, arg, timeout))
                return []

        locator = Locator()
        page = SimpleNamespace(_sync=asyncio.run)
        check = _Budget()
        self.assertEqual(call_bounded_browser_operation(page, locator, "count", check=check), 1)
        self.assertEqual(call_bounded_browser_operation(
            page, locator, "evaluate", "() => []", check=check), [])
        self.assertEqual(call_bounded_browser_operation(
            page, locator, "evaluate", "(form, labels) => labels", ["Email"], check=check), [])
        self.assertEqual(locator.seen, [
            ("count", None),
            ("evaluate", "() => []", None, 1000),
            ("evaluate", "(form, labels) => labels", ["Email"], 1000),
        ])
