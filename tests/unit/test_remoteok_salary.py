"""Remote OK optional salary fields must not crash or invent compensation."""
import unittest

from services.discovery.sources.remoteok import RemoteOK


def raw_job(**changes):
    return {
        "id": 9901,
        "position": "Synthetic Engineer",
        "company": "Synthetic Employer",
        "description": "Build and maintain synthetic systems.",
        **changes,
    }


class RemoteOKSalaryTests(unittest.TestCase):
    def test_invalid_optional_amounts_remain_unknown(self):
        invalid = (
            None, True, False, 0, -1, "not-a-number", "", [], {},
            float("inf"), float("-inf"), float("nan"),
            "Infinity", "-Infinity", "NaN", "1e309", 10 ** 400,
        )
        for field in ("salary_min", "salary_max"):
            for value in invalid:
                with self.subTest(field=field, value=repr(value)[:30]):
                    result = RemoteOK().normalize(raw_job(**{field: value}))
                    self.assertEqual(result["title"], "Synthetic Engineer")
                    self.assertEqual(result["requisition"], "9901")
                    self.assertIsNone(result["attributes"]["salary_min"])
                    self.assertIsNone(result["attributes"]["salary_max"])
                    self.assertEqual(result["attributes"]["salary_source"], "UNKNOWN")

    def test_valid_opposite_bound_is_preserved(self):
        for invalid in ("Infinity", "1e309", True, 10 ** 400):
            for field in ("salary_min", "salary_max"):
                with self.subTest(field=field, value=repr(invalid)[:30]):
                    other = "salary_max" if field == "salary_min" else "salary_min"
                    attributes = RemoteOK().normalize(
                        raw_job(**{field: invalid, other: "120000"}))["attributes"]
                    self.assertIsNone(attributes[field])
                    self.assertEqual(attributes[other], 120000.0)
                    self.assertEqual(attributes["salary_period"], "YEAR")
                    self.assertEqual(attributes["salary_source"], "SOURCE_PROVIDED")

    def test_invalid_amounts_keep_description_fallback_and_raw_evidence(self):
        raw = raw_job(salary_min="Infinity", salary_max=True,
                      description="Salary: $95,000 - $115,000 / year.")
        before = dict(raw)
        attributes = RemoteOK().normalize(raw)["attributes"]
        self.assertEqual(attributes["salary_min"], 95000.0)
        self.assertEqual(attributes["salary_max"], 115000.0)
        self.assertEqual(attributes["salary_period"], "YEAR")
        self.assertEqual(raw, before)

    def test_reversed_structured_bounds_fall_back_to_description_salary(self):
        raw = raw_job(
            salary_min=150000,
            salary_max=120000,
            description="Salary: $95,000 - $115,000 / year.",
        )
        before = dict(raw)
        attributes = RemoteOK().normalize(raw)["attributes"]
        self.assertEqual(attributes["salary_min"], 95000.0)
        self.assertEqual(attributes["salary_max"], 115000.0)
        self.assertEqual(attributes["salary_period"], "YEAR")
        self.assertEqual(attributes["salary_source"], "SOURCE_PROVIDED")
        self.assertEqual(raw, before)

    def test_reversed_structured_bounds_without_description_evidence_are_unknown(self):
        attributes = RemoteOK().normalize(raw_job(
            salary_min=150000, salary_max=120000,
        ))["attributes"]
        self.assertIsNone(attributes["salary_min"])
        self.assertIsNone(attributes["salary_max"])
        self.assertEqual(attributes["salary_source"], "UNKNOWN")

    def test_equal_structured_bounds_are_preserved(self):
        attributes = RemoteOK().normalize(raw_job(
            salary_min=120000, salary_max=120000,
        ))["attributes"]
        self.assertEqual(attributes["salary_min"], 120000.0)
        self.assertEqual(attributes["salary_max"], 120000.0)
        self.assertEqual(attributes["salary_source"], "SOURCE_PROVIDED")

    def test_reversed_structured_bounds_in_string_or_fractional_form_are_unusable(self):
        for low, high in ((150000, 120000), ("150000", "120000"), (150000.5, 150000)):
            with self.subTest(salary_min=low, salary_max=high):
                raw = raw_job(salary_min=low, salary_max=high)
                before = dict(raw)
                attributes = RemoteOK().normalize(raw)["attributes"]
                self.assertIsNone(attributes["salary_min"])
                self.assertIsNone(attributes["salary_max"])
                self.assertEqual(attributes["salary_source"], "UNKNOWN")
                self.assertEqual(raw, before)

    def test_equal_structured_bounds_accept_mixed_numeric_types(self):
        attributes = RemoteOK().normalize(raw_job(
            salary_min=130000, salary_max="130000",
        ))["attributes"]
        self.assertEqual(attributes["salary_min"], 130000.0)
        self.assertEqual(attributes["salary_max"], 130000.0)
        self.assertEqual(attributes["salary_period"], "YEAR")
        self.assertEqual(attributes["salary_source"], "SOURCE_PROVIDED")

    def test_lone_valid_bound_with_absent_or_invalid_peer_is_preserved(self):
        for field in ("salary_min", "salary_max"):
            other = "salary_max" if field == "salary_min" else "salary_min"
            for peer in (None, 0, -5, "NaN"):
                with self.subTest(field=field, peer=peer):
                    changes = {field: 140000}
                    if peer is not None:
                        changes[other] = peer
                    attributes = RemoteOK().normalize(raw_job(**changes))["attributes"]
                    self.assertEqual(attributes[field], 140000.0)
                    self.assertIsNone(attributes[other])
                    self.assertEqual(attributes["salary_source"], "SOURCE_PROVIDED")

    def test_finite_integer_float_and_numeric_string_amounts_still_work(self):
        for value in (120000, 120000.0, "120000", " 120000 ", "1.2e5"):
            with self.subTest(value=value):
                attributes = RemoteOK().normalize(
                    raw_job(salary_min=value, salary_max=150000))["attributes"]
                self.assertEqual(attributes["salary_min"], 120000.0)
                self.assertEqual(attributes["salary_max"], 150000.0)
                self.assertEqual(attributes["salary_period"], "YEAR")
