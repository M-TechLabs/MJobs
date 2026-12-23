"""Pure salary-minimum eligibility rule for application admission (MJ-150 slice)."""
import unittest

from services.applications.eligibility import (
    SALARY_BELOW_MINIMUM,
    SALARY_MALFORMED,
    evaluate_salary_minimum,
)


class SalaryMinimumEligibilityTests(unittest.TestCase):
    def test_missing_salary_passes(self):
        self.assertEqual(evaluate_salary_minimum(None, 80000), (True, None))

    def test_exact_boundary_passes(self):
        self.assertEqual(evaluate_salary_minimum(80000, 80000), (True, None))
        self.assertEqual(evaluate_salary_minimum(80000.0, 80000), (True, None))

    def test_above_minimum_passes(self):
        self.assertEqual(evaluate_salary_minimum(80000.01, 80000), (True, None))
        self.assertEqual(evaluate_salary_minimum(250000, 80000), (True, None))

    def test_below_minimum_refuses_with_stable_reason(self):
        self.assertEqual(
            evaluate_salary_minimum(79999.99, 80000),
            (False, SALARY_BELOW_MINIMUM),
        )
        self.assertEqual(evaluate_salary_minimum(0, 1), (False, SALARY_BELOW_MINIMUM))

    def test_malformed_known_values_fail_closed(self):
        malformed = (
            True, False, "80000", "", [], {}, float("nan"),
            float("inf"), float("-inf"), -1, -0.5, 10 ** 400,
        )
        for value in malformed:
            with self.subTest(value=repr(value)[:30]):
                self.assertEqual(
                    evaluate_salary_minimum(value, 80000),
                    (False, SALARY_MALFORMED),
                )

    def test_invalid_minimum_is_rejected(self):
        for minimum in (None, True, "80000", float("nan"), -1):
            with self.subTest(minimum=repr(minimum)[:30]):
                with self.assertRaises(ValueError):
                    evaluate_salary_minimum(80000, minimum)


if __name__ == "__main__":
    unittest.main()
