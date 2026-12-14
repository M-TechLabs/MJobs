from services.sheets_row_matching import (
    MATCH_AMBIGUOUS,
    MATCH_NONE,
    MATCH_UNIQUE,
    match_row_by_canonical_url,
)


def test_tracking_only_variant_matches_unique_row():
    rows = [{"url": "https://jobs.example.com/a/1"}, {"url": "https://jobs.example.com/b/2"}]
    result = match_row_by_canonical_url(rows, "https://JOBS.example.com/a/1/?utm_source=x&ref=y")
    assert result["status"] == MATCH_UNIQUE
    assert result["row"] is rows[0]
    assert result["candidates"] == [0]


def test_different_path_does_not_match():
    rows = [{"url": "https://jobs.example.com/a/1"}]
    result = match_row_by_canonical_url(rows, "https://jobs.example.com/a/2")
    assert result["status"] == MATCH_NONE
    assert result["row"] is None


def test_duplicate_canonical_rows_are_ambiguous_not_arbitrary():
    rows = [
        {"url": "https://jobs.example.com/a/1?utm_campaign=one"},
        {"url": "https://jobs.example.com/a/1/"},
    ]
    result = match_row_by_canonical_url(rows, "https://jobs.example.com/a/1?trk=z")
    assert result["status"] == MATCH_AMBIGUOUS
    assert result["row"] is None
    assert result["candidates"] == [0, 1]


def test_invalid_or_empty_query_url_is_no_match():
    rows = [{"url": "https://jobs.example.com/a/1"}]
    assert match_row_by_canonical_url(rows, "")["status"] == MATCH_NONE
    assert match_row_by_canonical_url(rows, "ftp://jobs.example.com/a/1")["status"] == MATCH_NONE


def test_rows_without_url_are_ignored():
    rows = [{"title": "no url"}, "not-a-row", {"url": "https://jobs.example.com/a/1"}]
    result = match_row_by_canonical_url(rows, "https://jobs.example.com/a/1")
    assert result["status"] == MATCH_UNIQUE
    assert result["candidates"] == [2]


class _UrlLike:
    def __str__(self):
        return "https://jobs.example.com/a/1"


def test_non_string_url_values_never_match():
    rows = [
        {"url": None},
        {"url": 0},
        {"url": b"https://jobs.example.com/a/1"},
        {"url": ["https://jobs.example.com/a/1"]},
        {"url": _UrlLike()},
        {"url": "https://jobs.example.com/a/1"},
    ]
    result = match_row_by_canonical_url(rows, "https://jobs.example.com/a/1")
    assert result["status"] == MATCH_UNIQUE
    assert result["candidates"] == [5]


def test_non_string_query_url_is_no_match():
    rows = [{"url": "https://jobs.example.com/a/1"}]
    for value in (None, 5, b"https://jobs.example.com/a/1", _UrlLike()):
        assert match_row_by_canonical_url(rows, value)["status"] == MATCH_NONE


def test_non_dict_row_objects_are_skipped():
    rows = [None, "https://jobs.example.com/a/1", ("https://jobs.example.com/a/1",)]
    assert match_row_by_canonical_url(rows, "https://jobs.example.com/a/1")["status"] == MATCH_NONE


def test_generator_rows_are_materialized_with_stable_positions():
    def gen():
        yield {"url": "https://jobs.example.com/x"}
        yield {"url": "https://jobs.example.com/y"}
        yield {"url": "https://jobs.example.com/y/?utm_source=z"}

    result = match_row_by_canonical_url(gen(), "https://jobs.example.com/y")
    assert result["status"] == MATCH_AMBIGUOUS
    assert result["candidates"] == [1, 2]
    assert result["row"] is None


def test_tuple_rows_unique_match_returns_row_object():
    row = {"url": "https://jobs.example.com/x"}
    result = match_row_by_canonical_url((row,), "https://jobs.example.com/x")
    assert result["status"] == MATCH_UNIQUE
    assert result["row"] is row


def test_none_rows_is_empty_no_match():
    assert match_row_by_canonical_url(None, "https://jobs.example.com/x")["status"] == MATCH_NONE


def test_string_bytes_and_mapping_rows_are_rejected():
    import pytest

    for bad in ("https://jobs.example.com/x", b"abc", {"url": "https://jobs.example.com/x"}):
        with pytest.raises(TypeError):
            match_row_by_canonical_url(bad, "https://jobs.example.com/x")
