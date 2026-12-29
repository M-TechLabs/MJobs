"""MJ-REQ-231: acceptance CLI/fixture callers must paginate company sources."""
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

from cli.company_source_pages import read_company_source_pages
from services.company_discovery.monitoring import source_version


class Boom(Exception):
    pass


def _fail(code):
    raise Boom(code)


def _paged_fetch(rows, *, defect=None):
    calls = []

    def fetch(params):
        calls.append(dict(params))
        limit = int(params["limit"])
        cursor = params.get("cursor")
        if cursor is None or (defect == "cursor_cycle" and cursor == "cursor-loop"):
            offset = 0
        else:
            offset = int(cursor.rsplit("-", 1)[1])
        page_rows = rows[offset:offset + limit]
        has_more = offset + limit < len(rows)
        page = {
            "company_sources": page_rows,
            "total_count": len(rows),
            "limit": limit,
            "has_more": has_more,
            "next_cursor": f"cursor-{offset + limit}" if has_more else None,
        }
        if defect == "legacy":
            return {"company_sources": page_rows}
        if defect == "missing_next_cursor":
            page["has_more"] = True
            page["next_cursor"] = None
        elif defect == "wrong_limit":
            page["limit"] = limit - 1
        elif defect == "changed_total":
            page["total_count"] = len(rows) + 1 if cursor is None else len(rows) + 2
        elif defect == "duplicate_id":
            if cursor is not None and page_rows:
                page["company_sources"] = [dict(page_rows[0])] + page_rows
        elif defect == "cursor_cycle":
            page["has_more"] = True
            page["next_cursor"] = "cursor-loop"
            if cursor == "cursor-loop":
                page["company_sources"] = [rows[0]]
        elif defect == "short_total":
            page["has_more"] = False
            page["next_cursor"] = None
            page["total_count"] = len(rows) + 1
        elif defect == "unexpected_cursor":
            if not has_more:
                page["next_cursor"] = "cursor-extra"
        elif defect == "over_budget":
            page["total_count"] = 10_001
        return page

    return fetch, calls


def _query(path):
    parsed = urlsplit(path)
    return parsed.path, {key: values[0] for key, values in parse_qs(parsed.query).items()}


def test_shared_helper_reads_every_page_and_bounds_requests():
    rows = [{"id": f"source-{index:04d}"} for index in range(205)]
    fetch, calls = _paged_fetch(rows)

    result = read_company_source_pages(
        fetch, "fixture", fail=_fail, error_code="TEST_VIEW_INVALID")

    assert [row["id"] for row in result] == [row["id"] for row in rows]
    assert calls == [
        {"profile_id": "fixture", "limit": 100},
        {"profile_id": "fixture", "limit": 100, "cursor": "cursor-100"},
        {"profile_id": "fixture", "limit": 100, "cursor": "cursor-200"},
    ]


@pytest.mark.parametrize("defect", [
    "legacy", "missing_next_cursor", "wrong_limit", "changed_total", "duplicate_id",
    "cursor_cycle", "short_total", "unexpected_cursor", "over_budget",
])
def test_shared_helper_fails_closed_on_truncated_or_inconsistent_pages(defect):
    rows = [{"id": f"source-{index:04d}"} for index in range(205)]
    fetch, _calls = _paged_fetch(rows, defect=defect)

    with pytest.raises(Boom, match="TEST_VIEW_INVALID"):
        read_company_source_pages(
            fetch, "fixture", fail=_fail, error_code="TEST_VIEW_INVALID")


def test_shared_helper_rejects_over_budget_even_when_pages_are_valid():
    row = {"id": "source-one"}

    def fetch(params):
        return {"company_sources": [row], "total_count": 2, "limit": params["limit"],
                "has_more": False, "next_cursor": None}

    with pytest.raises(Boom, match="TEST_VIEW_INVALID"):
        read_company_source_pages(
            fetch, "fixture", fail=_fail, error_code="TEST_VIEW_INVALID", max_rows=1)


def test_public_employer_sources_paginate_more_than_one_hundred_rows():
    from cli.acceptance_public_employer import _sources
    from cli.acceptance_public_source import ObservationError

    rows = [{"id": f"source-{index:04d}", "company_id": f"company-{index:04d}"}
            for index in range(205)]
    fetch, calls = _paged_fetch(rows)

    def read(method, path, params=None):
        assert method == "GET" and path == "/company-sources/view"
        return fetch(params)

    assert [row["id"] for row in _sources(read, "fixture")] == [row["id"] for row in rows]
    assert [call.get("cursor") for call in calls] == [None, "cursor-100", "cursor-200"]
    assert all(call["limit"] == 100 for call in calls)

    legacy, _ = _paged_fetch(rows, defect="legacy")
    with pytest.raises(ObservationError, match="EMPLOYER_SOURCE_VIEW_INVALID"):
        _sources(lambda method, path, params=None: legacy(params), "fixture")


def test_employer_observation_sources_paginate_more_than_one_hundred_rows():
    from cli.acceptance_employer import begin_employer_observation

    rows = [{"id": f"source-{index:04d}", "company_id": f"company-{index:04d}"}
            for index in range(105)]
    fetch, fetch_calls = _paged_fetch(rows)
    requested = []

    def request(path):
        requested.append(path)
        if path.startswith("/company-sources/view?"):
            path_only, params = _query(path)
            assert path_only == "/company-sources/view"
            return fetch(params)
        if path == "/settings":
            return {"operation_mode": "FIXTURE", "external_submission_enabled": False}
        if path.startswith("/profiles/"):
            return {"id": "fixture", "version": "v1"}
        if path.startswith("/jobs?"):
            return {"jobs": []}
        raise AssertionError(path)

    class Label:
        def __init__(self):
            self.values = []

        def to_have_value(self, value):
            self.values.append(value)

    label = Label()

    class Page:
        url = "http://127.0.0.1:18700/"

        def get_by_label(self, name, exact=True):
            assert name == "Active profile" and exact is True
            return label

    with patch("cli.acceptance_employer.expect", lambda target: target):
        initial = begin_employer_observation(Page(), request, "fixture")

    assert label.values == ["fixture"]
    assert initial["source_ids"] == sorted(row["id"] for row in rows)
    assert len(initial["source_ids"]) == 105
    assert [call.get("cursor") for call in fetch_calls] == [None, "cursor-100"]

    legacy, _ = _paged_fetch(rows, defect="legacy")
    def legacy_request(path):
        if path.startswith("/company-sources/view?"):
            _path_only, params = _query(path)
            return legacy(params)
        if path == "/settings":
            return {"operation_mode": "FIXTURE", "external_submission_enabled": False}
        if path.startswith("/profiles/"):
            return {"id": "fixture", "version": "v1"}
        raise AssertionError(path)

    with patch("cli.acceptance_employer.expect", lambda target: target):
        with pytest.raises(ValueError, match="EMPLOYER_SOURCE_VIEW_INVALID"):
            begin_employer_observation(Page(), legacy_request, "fixture")


def test_containment_company_source_view_paginates_more_than_one_hundred_rows():
    from cli.acceptance_containment import ContainmentError, _read_company_source_view

    rows = [{"id": f"source-{index:04d}", "company_id": f"company-{index:04d}"}
            for index in range(105)]
    fetch, calls = _paged_fetch(rows)

    def request(method, path, params=None):
        assert method == "GET" and path == "/company-sources/view"
        return fetch(params)

    result = _read_company_source_view(request, "fixture")
    assert [row["id"] for row in result] == [row["id"] for row in rows]
    assert [call.get("cursor") for call in calls] == [None, "cursor-100"]

    legacy, _ = _paged_fetch(rows, defect="legacy")
    with pytest.raises(ContainmentError, match="COMPANY_SOURCE_VIEW_INVALID"):
        _read_company_source_view(
            lambda method, path, params=None: legacy(params), "fixture")


def _monitoring_source(index):
    return {
        "id": f"source-{index:04d}", "company_id": f"company-{index:04d}",
        "provider": "mock-ats", "tenant": f"tenant-{index:04d}",
        "collection_strategy": "FIXTURE",
        "career_url": "http://mock:8090/ats/example",
        "endpoint": f"http://mock:8090/ats/tenant-{index:04d}/jobs",
        "collector_source_id": None, "enabled": True,
        "last_success": "2026-01-01T00:00:00+00:00",
    }


def test_monitoring_source_selection_paginates_more_than_one_hundred_rows():
    from cli import acceptance_monitoring as acceptance

    sources = [_monitoring_source(index) for index in range(105)]
    target = sources[-1]
    view_rows = []
    for index, source in enumerate(sources):
        view_rows.append({
            **source, "profile_id": "profile1",
            "profile_company_associated": index == 104,
            "source_version": source_version(source), "monitoring": None,
        })
    fetch, view_calls = _paged_fetch(view_rows)

    class Session:
        baseline = {
            "profile_id": "profile1",
            "discovery_search_proofs": [{
                "profile_id": "profile1", "result": "PASS",
                "filtered_titles": ["Data Engineer"], "search_profile_id": "search1",
            }],
        }

        def get(self, path):
            if path.startswith("/company-sources/view?"):
                path_only, params = _query(path)
                assert path_only == "/company-sources/view"
                return fetch(params)
            if path.startswith("/search-profiles?"):
                return {"search_profiles": [{
                    "id": "search1", "profile_id": "profile1", "enabled": True,
                    "source_ids": [],
                }]}
            if path == "/company-sources" or path.startswith("/company-sources?"):
                return {
                    "company_sources": [target],
                    "total_count": 1,
                    "limit": 100,
                    "has_more": False,
                    "next_cursor": None,
                }
            if path == "/profiles/profile1":
                return {"id": "profile1", "version": "v1"}
            raise AssertionError(path)

    selected = acceptance._select(Session(), None, None)
    assert selected["source_id"] == target["id"]
    assert [call.get("cursor") for call in view_calls] == [None, "cursor-100"]

    legacy, _ = _paged_fetch(view_rows, defect="legacy")

    class LegacySession(Session):
        def get(self, path):
            if path.startswith("/company-sources/view?"):
                _path_only, params = _query(path)
                return legacy(params)
            return super().get(path)

    with pytest.raises(acceptance.MonitoringAcceptanceError, match="MONITOR_SOURCE_VIEW_INVALID"):
        acceptance._select(LegacySession(), None, None)


def test_monitoring_stack_source_view_paginates_more_than_one_hundred_rows():
    from fixtures.company_monitoring_stack import FixtureError, fetch_company_source_view

    rows = [{"id": f"source-{index:04d}", "company_id": f"company-{index:04d}"}
            for index in range(105)]
    fetch, calls = _paged_fetch(rows)

    def request(method, path, params=None):
        assert method == "GET" and path == "/company-sources/view"
        return fetch(params)

    result = fetch_company_source_view(request, "fixture")
    assert [row["id"] for row in result] == [row["id"] for row in rows]
    assert [call.get("cursor") for call in calls] == [None, "cursor-100"]

    legacy, _ = _paged_fetch(rows, defect="legacy")
    with pytest.raises(FixtureError, match="STK01_SOURCE_VIEW_INVALID"):
        fetch_company_source_view(
            lambda method, path, params=None: legacy(params), "fixture")


def test_registry_pages_helper_paginates_more_than_one_hundred_rows_and_fails_closed():
    from cli.company_source_pages import read_company_source_registry_pages

    rows = [{"id": f"src-{index:04d}", "company_id": "comp-1"} for index in range(105)]
    fetch, calls = _paged_fetch(rows)

    def fail(code):
        raise RuntimeError(code)

    result = read_company_source_registry_pages(
        fetch, company_id="comp-1", fail=fail, error_code="REGISTRY_INVALID",
    )
    assert [row["id"] for row in result] == [row["id"] for row in rows]
    assert [call.get("cursor") for call in calls] == [None, "cursor-100"]
    assert all(call.get("company_id") == "comp-1" and call.get("limit") == 100 for call in calls)

    for defect in (
        "legacy", "missing_next_cursor", "duplicate_id",
        "changed_total", "cursor_cycle", "short_total", "wrong_limit",
    ):
        bad_fetch, _ = _paged_fetch(rows, defect=defect)
        with pytest.raises(RuntimeError, match="REGISTRY_INVALID"):
            read_company_source_registry_pages(
                bad_fetch, fail=fail, error_code="REGISTRY_INVALID",
            )


def test_monitoring_source_lookup_paginates_past_first_hundred_rows():
    from cli import acceptance_monitoring as acceptance

    sources = [_monitoring_source(index) for index in range(105)]
    target = sources[-1]
    fetch, calls = _paged_fetch(sources)

    class Session:
        def get(self, path):
            path_only, params = _query(path)
            assert path_only == "/company-sources"
            return fetch(params)

    found = acceptance._source(Session(), target["id"])
    assert found["id"] == target["id"]
    assert [call.get("cursor") for call in calls] == [None, "cursor-100"]


def test_source_containment_registry_read_paginates_past_first_hundred_rows():
    from cli.acceptance_source_containment import OwnedPublicSourceContainment

    sources = [{"id": f"cs-{index:04d}", "company_id": "comp-1"} for index in range(105)]
    fetch, calls = _paged_fetch(sources)

    owner = OwnedPublicSourceContainment.__new__(OwnedPublicSourceContainment)
    owner.request = lambda method, path, params=None: fetch(params)
    rows = owner._read_company_source_registry_rows()
    assert [row["id"] for row in rows] == [row["id"] for row in sources]
    assert [call.get("cursor") for call in calls] == [None, "cursor-100"]


def test_local_persistence_collect_paginates_more_than_one_hundred_company_sources(tmp_path):
    import hashlib
    from cli import local_persistence_acceptance as persistence

    (tmp_path / ".env").write_text("SYNTHETIC_KEY=value\n", encoding="utf-8")
    (tmp_path / "compose.yml").write_text("services: {}\n", encoding="utf-8")
    resume_bytes = b"synthetic resume bytes"
    resume_sha = hashlib.sha256(resume_bytes).hexdigest()
    doc_bytes = b"synthetic doc bytes"
    doc_sha = hashlib.sha256(doc_bytes).hexdigest()
    sources = [
        {
            "id": f"src-{index:04d}",
            "company_id": "comp-1",
            "provider": "rss",
            "tenant": f"tenant-{index:04d}",
            "endpoint": f"https://example.invalid/{index}",
            "origin": "AUTO_DISCOVERED",
            "enabled": True,
            "priority": "NORMAL",
            "collection_strategy": "RSS",
        }
        for index in range(105)
    ]
    fetch, calls = _paged_fetch(sources)

    def get_json(path):
        if path.startswith("/company-sources?"):
            path_only, params = _query(path)
            assert path_only == "/company-sources"
            return fetch(params)
        if path == "/profiles/p1":
            return {"id": "p1"}
        if path == "/settings":
            return {
                "mode": "LOCAL_FIRST",
                "operation_mode": "FIXTURE",
                "external_submission_enabled": False,
                "worker_limits": {},
            }
        if path == "/profiles/p1/resumes":
            return {"resumes": [{
                "id": "r1",
                "revision_id": "rev-1",
                "sha256": resume_sha,
                "size_bytes": len(resume_bytes),
            }]}
        if path == "/profiles/p1/applications/a1":
            return {
                "id": "a1",
                "profile_id": "p1",
                "job_id": "j1",
                "state": "CONFIRMED",
                "target": "MOCK",
                "confirmation": {"submission_count": 1},
                "attempts": [{"id": "att-1"}],
            }
        if path == "/profiles/p1/applications/a1/documents":
            return {"documents": [
                {
                    "id": "doc-resume",
                    "kind": "resume",
                    "version": 1,
                    "profile_version": "v1",
                    "sha256": {"txt": doc_sha, "docx": doc_sha, "pdf": doc_sha},
                },
                {
                    "id": "doc-letter",
                    "kind": "cover-letter",
                    "version": 1,
                    "profile_version": "v1",
                    "sha256": {"txt": doc_sha, "docx": doc_sha, "pdf": doc_sha},
                },
            ]}
        raise AssertionError(path)

    def get_bytes(path):
        if path == "/profiles/p1/resumes/r1":
            return resume_bytes
        if path.startswith("/profiles/p1/documents/"):
            return doc_bytes
        raise AssertionError(path)

    result = persistence.collect(
        get_json, get_bytes, "p1", "a1", root=tmp_path,
    )
    assert result["domains"]["company_source_catalog"]["count"] == 105
    assert [call.get("cursor") for call in calls] == [None, "cursor-100"]
