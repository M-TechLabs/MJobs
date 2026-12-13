"""Offline safety regression for the registered Greenhouse fixture upload boundary."""
from __future__ import annotations

import pytest

from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter


class _PublicGreenhousePage:
    def __init__(self):
        self.url = "https://boards.greenhouse.io/example/jobs/1234"

    def locator(self, _selector):
        raise AssertionError("public ATS page must not be inspected")

    def _sync(self, _coroutine):
        raise AssertionError("public ATS page must not be evaluated")


@pytest.mark.parametrize(
    "url",
    (
        "https://boards.greenhouse.io/example/jobs/1234",
        "https://job-boards.greenhouse.io/example/jobs/1234",
    ),
)
def test_public_greenhouse_upload_rejects_before_fixture_or_dom_inspection(url):
    adapter = GreenhouseApplicationAdapter()
    page = _PublicGreenhousePage()
    page.url = url

    with pytest.raises(ValueError, match=r"^GREENHOUSE_FIXTURE_ORIGIN_REQUIRED$"):
        adapter.upload_mock_fixture_documents(
            page,
            {"status": "PASS", "fields": []},
            [],
            check=lambda: None,
        )
