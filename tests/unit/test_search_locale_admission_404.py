"""Saved-search locale admission stays explicit and evidence-bound (MJ-REF-034)."""
import unittest

from services.discovery.search_locale_admission import (
    SearchLocaleAdmissionError, validate_search_locale_filters,
)
from services.discovery.sources.contract import LocaleCapabilityState
from services.discovery.sources.locale import (
    PROVIDER_LOCALE_METADATA, declared_locale_metadata,
)


class SearchLocaleAdmissionTests(unittest.TestCase):
    def test_only_declared_providers_participate(self):
        self.assertEqual(set(PROVIDER_LOCALE_METADATA), {
            "arbeitnow", "remoteok", "wwr", "testedrecruits",
        })
        self.assertIsNone(declared_locale_metadata("remotive"))
        self.assertIsNone(declared_locale_metadata(None))
        self.assertIsNone(declared_locale_metadata(7))
        # TestedRecruits truthfully declares that it cannot supply the facts;
        # Remote OK only projects explicit recognized evidence.
        self.assertIs(
            PROVIDER_LOCALE_METADATA["testedrecruits"].country,
            LocaleCapabilityState.UNSUPPORTED)
        self.assertIs(
            PROVIDER_LOCALE_METADATA["remoteok"].country,
            LocaleCapabilityState.PARTIAL)

    def test_country_and_remote_region_filters_are_rejected_per_provider(self):
        sources = [
            {"provider": "testedrecruits"},
            {"provider": "testedrecruits"},
            {"provider": "arbeitnow"},
        ]
        with self.assertRaisesRegex(
                SearchLocaleAdmissionError,
                r"^Unsupported saved-search locale filter: provider testedrecruits "
                r"cannot supply country metadata for CA, GB$"):
            validate_search_locale_filters({"countries": ["GB", "CA", "ca"]}, sources)
        with self.assertRaisesRegex(
                SearchLocaleAdmissionError,
                r"provider testedrecruits cannot supply remote-region metadata for CA"):
            validate_search_locale_filters({"remote_regions": ["CA"]}, sources)

    def test_supported_or_undeclared_providers_do_not_raise(self):
        validate_search_locale_filters({"countries": ["GB"]}, [
            {"provider": "arbeitnow"}, {"provider": "remotive"},
        ])
        validate_search_locale_filters({"remote_regions": ["CA"]}, [
            {"provider": "remoteok"},
        ])
        # No locale filter means no admission decision to make.
        validate_search_locale_filters({}, [{"provider": "testedrecruits"}])
        validate_search_locale_filters(
            {"countries": [], "remote_regions": []},
            [{"provider": "testedrecruits"}])

    def test_malformed_criteria_values_are_ignored_not_inferred(self):
        validate_search_locale_filters(
            {"countries": "CA", "remote_regions": [None, 7, "  "]},
            [{"provider": "testedrecruits"}])


if __name__ == "__main__":
    unittest.main()
