"""Bounded cursor pagination for GET /company-sources/view and GET /company-sources callers.

When a caller supplies ``limit`` (or ``cursor``), the API returns the paginated
envelope: ``company_sources``, ``total_count``, ``limit``, ``has_more`` and
``next_cursor``. Callers that need the complete source list must stop only
when ``has_more`` is false and fail closed on malformed, changing, truncated or
over-budget pages instead of silently treating page one as the whole dataset.
"""

COMPANY_SOURCE_PAGE_LIMIT = 100
DEFAULT_MAX_SOURCE_ROWS = 10_000
ENVELOPE_FIELDS = frozenset({
    "company_sources", "total_count", "limit", "has_more", "next_cursor",
})


def _read_paged_company_sources(fetch, base_params, *, fail, error_code,
                                max_rows=DEFAULT_MAX_SOURCE_ROWS,
                                page_limit=COMPANY_SOURCE_PAGE_LIMIT):
    if (type(max_rows) is not int or max_rows < 1
            or type(page_limit) is not int or not 1 <= page_limit <= 100):
        raise ValueError("invalid company source page bounds")
    rows = []
    seen_ids = set()
    seen_cursors = set()
    cursor = None
    total_count = None
    max_pages = (max_rows + page_limit - 1) // page_limit + 1
    for _ in range(max_pages):
        params = {**base_params, "limit": page_limit}
        if cursor is not None:
            params["cursor"] = cursor
        page = fetch(params)
        if (not isinstance(page, dict) or set(page) != ENVELOPE_FIELDS
                or not isinstance(page["company_sources"], list)
                or type(page["total_count"]) is not int or page["total_count"] < 0
                or type(page["limit"]) is not int or page["limit"] != page_limit
                or type(page["has_more"]) is not bool
                or not (page["next_cursor"] is None
                        or (isinstance(page["next_cursor"], str)
                            and 1 <= len(page["next_cursor"]) <= 512))
                or page["total_count"] > max_rows):
            fail(error_code)
        if total_count is None:
            total_count = page["total_count"]
        if page["total_count"] != total_count:
            fail(error_code)
        page_rows = page["company_sources"]
        if len(page_rows) > page_limit or (page["has_more"] and not page_rows):
            fail(error_code)
        for row in page_rows:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                    or not row["id"] or row["id"] in seen_ids):
                fail(error_code)
            seen_ids.add(row["id"])
        rows.extend(page_rows)
        if len(rows) > max_rows:
            fail(error_code)
        if page["has_more"]:
            next_cursor = page["next_cursor"]
            if (not isinstance(next_cursor, str) or not next_cursor
                    or next_cursor in seen_cursors or next_cursor == cursor):
                fail(error_code)
            seen_cursors.add(next_cursor)
            cursor = next_cursor
            continue
        if page["next_cursor"] is not None:
            fail(error_code)
        if len(rows) != total_count:
            fail(error_code)
        return rows
    fail(error_code)
    raise RuntimeError("fail callback did not raise")


def read_company_source_pages(fetch, profile_id, *, fail, error_code,
                              max_rows=DEFAULT_MAX_SOURCE_ROWS,
                              page_limit=COMPANY_SOURCE_PAGE_LIMIT):
    """Fetch every page for one profile from GET /company-sources/view.

    ``fetch(params)`` performs ``GET /company-sources/view`` with the supplied
    query parameters and returns the decoded JSON body. ``fail(error_code)``
    is called on any invalid, incomplete or changing response and must raise.
    """
    if not isinstance(profile_id, str) or not profile_id:
        fail(error_code)
    return _read_paged_company_sources(
        fetch, {"profile_id": profile_id},
        fail=fail, error_code=error_code, max_rows=max_rows, page_limit=page_limit,
    )


def read_company_source_registry_pages(fetch, *, company_id=None, fail, error_code,
                                       max_rows=DEFAULT_MAX_SOURCE_ROWS,
                                       page_limit=COMPANY_SOURCE_PAGE_LIMIT):
    """Fetch every page from GET /company-sources, optionally scoped by company_id.

    ``fetch(params)`` performs ``GET /company-sources`` with the supplied query
    parameters and returns the decoded JSON body. ``fail(error_code)`` is called
    on any invalid, incomplete or changing response and must raise.
    """
    base_params = {}
    if company_id is not None:
        if not isinstance(company_id, str) or not company_id:
            fail(error_code)
        base_params["company_id"] = company_id
    return _read_paged_company_sources(
        fetch, base_params,
        fail=fail, error_code=error_code, max_rows=max_rows, page_limit=page_limit,
    )
