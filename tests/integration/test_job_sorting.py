"""Connected API acceptance for the persisted Newest job sort."""
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, insert, select, update
from sqlalchemy.exc import PendingRollbackError

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, _CloseNewestCursor, _postgres_newest_source, identity
from services.discovery.pipeline import discover
from tests.integration.test_database_indexes_sustain_165 import _disposable_postgres_url
from tests.integration.test_spine import PROFILE


@pytest.fixture(params=["sqlite", "postgresql"])
def newest_store(request):
    url = "sqlite://"
    postgres = request.param != "sqlite"
    autocommit = request.param == "postgresql-autocommit"
    if postgres:
        postgres_url = os.environ.get("MJOBS_TEST_POSTGRES_URL")
        if not postgres_url:
            pytest.skip("Requires isolated disposable PostgreSQL")
        url = _disposable_postgres_url(postgres_url)
    store = Store(url)
    try:
        with store.engine.connect() as connection:
            if autocommit:
                connection = connection.execution_options(isolation_level="AUTOCOMMIT")
            elif request.param == "postgresql-repeatable-read":
                connection = connection.execution_options(isolation_level="REPEATABLE READ")
            if autocommit:
                schema = "newest_" + uuid4().hex
                connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
                connection.exec_driver_sql(f'SET search_path TO "{schema}"')
                m.metadata.create_all(connection)
                try:
                    yield store, connection
                finally:
                    connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
                return
            with connection.begin() as transaction:
                if postgres:
                    schema = "newest_" + uuid4().hex
                    connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
                    connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
                m.metadata.create_all(connection)
                yield store, connection
                transaction.rollback()
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(("first", "second", "newest"), [
    pytest.param({"reported_posted_at": None, "reported_posted_at_raw": "invalid",
                  "first_seen_at": "2026-10-08T00:00:00Z"},
                 {"reported_posted_at": "2026-10-05T00:00:00Z"}, "b", id="invalid-raw"),
    pytest.param({"reported_posted_at": "2026-10-05T00:00:00Z"},
                 {"reported_posted_at": "2 days ago", "reported_posted_at_reference_at": "2026-10-08",
                  "first_seen_at": "2026-10-01"}, "b", id="relative"),
    pytest.param({"reported_posted_at": "2026-10-05T00:00:00Z"},
                 {"reported_posted_at": "2026-10-06"}, "b", id="date-only"),
    pytest.param({"reported_posted_at": "2026-10-05T00:00:00.123456Z"},
                 {"reported_posted_at": "2026-10-05T00:00:00.123457Z"}, "b", id="microseconds"),
    pytest.param({"reported_posted_at": "2026-10-08T24:00:00Z"},
                 {"reported_posted_at": "2026-10-05T00:00:00Z"}, "b", id="invalid-midnight"),
    pytest.param({"reported_posted_at": "2026-10-05T07:00:00-05:00"},
                 {"reported_posted_at": "2026-10-05T12:00:00Z"}, "a", id="equal-utc-instant"),
    pytest.param({"reported_posted_at": "invalid", "first_seen_at": "2026-10-08T00:00:00Z"},
                 {"first_seen_at": "2026-10-05"}, "b", id="first-seen-without-claim"),
    pytest.param({"reported_posted_at": "2026-10-05T00:00:00.1234569Z"},
                 {"reported_posted_at": "2026-10-05T00:00:00.123456Z"}, "a", id="fraction-truncates"),
    pytest.param({"reported_posted_at": "2026-10-05T00:00:00Z"},
                 {"reported_posted_at": "Tue, 06 Oct 2026 00:00:00 GMT"}, "b", id="rss"),
    pytest.param({"reported_posted_at": "2026-10-05T00:00:00Z"},
                 {"reported_posted_at": "2 days ago", "first_seen_at": "2026-10-08"},
                 "b", id="relative-first-seen-reference"),
    pytest.param({"reported_posted_at": "invalid"},
                 {"reported_posted_at_raw": "invalid"}, "a", id="unknown-tie"),
    pytest.param({"reported_posted_at": "2026-10-05T00:00:00Z"},
                 {"reported_posted_at": "2026-10-06T00:00:00Z",
                  "unrelated": {"note": "before\x00after"}}, "b", id="escaped-nul-in-unrelated-field"),
])
def test_newest_pages_preserve_effective_timestamp(newest_store, first, second, newest):
    store, connection = newest_store
    _insert_newest_jobs(connection, [("b", second), ("a", first)])
    oldest = "a" if newest == "b" else "b"
    for offset, expected in enumerate([newest, oldest]):
        page = store.jobs(sort="newest", limit=1, offset=offset, connection=connection)
        assert [job["id"] for job in page] == [expected]
    filtered = store.jobs(sort="newest", limit=1, connection=connection,
                          row_filter=lambda rows: (row for row in rows if row["id"] != newest))
    assert [job["id"] for job in filtered] == [oldest]


def _insert_newest_jobs(connection, jobs):
    connection.execute(insert(m.companies).values(id="newest-co", name="Newest", domain=""))
    for job_id, attributes in jobs:
        connection.execute(insert(m.jobs).values(
            id=job_id, company_id="newest-co", requisition=job_id, title="Newest fixture",
            description="Synthetic timestamp ordering row", skills=[], location="Remote",
            remote_type="REMOTE", attributes=attributes,
        ))
        connection.execute(insert(m.routes).values(
            id=f"route-{job_id}", job_id=job_id, company_id="newest-co", provider="fixture",
            tenant="newest", requisition=job_id, url="https://example.invalid/apply",
        ))


@pytest.mark.parametrize("newest_store", ["postgresql", "postgresql-repeatable-read", "postgresql-autocommit"],
                         indirect=True)
def test_postgres_newest_spills_only_sort_keys_and_reloads_applicant_fields(newest_store, monkeypatch):
    store, connection = newest_store
    legacy_jobs = [(f"legacy-{index:03d}", {"reported_posted_at": "2026-10-06"}) for index in range(101)]
    _insert_newest_jobs(connection, [*legacy_jobs, ("normalized", {"reported_posted_at": "2026-10-06T00:00:00Z"})])
    job_id = "legacy-100"
    connection.execute(insert(m.profiles).values(id="fixture", name="Fixture", email="", version="v1"))
    connection.execute(insert(m.profile_versions).values(
        id=identity("fixture", "v1"), profile_id="fixture", version="v1", contact={}, answers={},
    ))
    connection.execute(insert(m.matches).values(
        id="match-fixture", profile_id="fixture", profile_version="v1", job_id=job_id,
        score=75, components={"synthetic-skill": 10}, missing=["synthetic-qualification"],
    ))
    connection.execute(insert(m.applications).values(
        id="application-fixture", job_id=job_id, route_id=f"route-{job_id}",
        profile_id="fixture", profile_version="v1", state="REVIEW_REQUIRED",
        target="FIXTURE", fact_ids=[], trace={}, created_at="2026-10-06T00:00:00Z",
    ))
    scratch = sqlite3.connect(":memory:")
    spill = Mock(wraps=scratch)
    spilled = []

    def capture_insert(query, parameters):
        rows = list(parameters)
        spilled.extend(rows)
        return scratch.executemany(query, rows)

    spill.executemany.side_effect = capture_insert
    monkeypatch.setattr(sqlite3, "connect", lambda *_: spill)

    def visible(rows):
        for row in rows:
            if row["id"] == "legacy-099":
                # A fresh payload SELECT would see this later write, either as
                # a new statement snapshot or as the transaction's own write.
                connection.execute(update(m.matches).where(m.matches.c.job_id == job_id)
                                   .values(components={"later-write": 20}))
            if row["id"] != "legacy-000":
                yield row

    # The last legacy row needs a second hydration batch. The normalized tail
    # must resume from the original cursor position after that batch.
    page = store.jobs(profile_id="fixture", sort="newest", limit=2, offset=99, connection=connection,
                      row_filter=visible)

    assert [row["id"] for row in page] == [job_id, "normalized"]
    assert page[0]["match_components"] == {"synthetic-skill": 10}
    assert page[0]["missing"] == ["synthetic-qualification"]
    assert page[0]["application_id"] == "application-fixture"
    assert page[0]["application_state"] == "REVIEW_REQUIRED"
    assert len(spilled) == len(legacy_jobs)
    assert all(isinstance(timestamp, int) and key == expected
               for (timestamp, key), (expected, _) in zip(spilled, legacy_jobs))


@pytest.mark.parametrize("newest_store", ["postgresql-autocommit"], indirect=True)
def test_postgres_newest_lists_with_autocommit_connection(newest_store):
    store, connection = newest_store
    _insert_newest_jobs(connection, [
        ("older", {"reported_posted_at": "2026-10-05"}),
        ("newer", {"reported_posted_at": "2026-10-06T00:00:00Z"}),
    ])

    page = store.jobs(sort="newest", limit=1, offset=1, connection=connection)

    assert [row["id"] for row in page] == ["older"]


def test_postgres_newest_owned_snapshot_hydrates_legacy_rows_in_batches():
    url = os.environ.get("MJOBS_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Requires isolated disposable PostgreSQL")
    store = Store(_disposable_postgres_url(url))
    schema = "newest_" + uuid4().hex

    @event.listens_for(store.engine, "connect")
    def use_schema(dbapi_connection, _):
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{schema}"')
        dbapi_connection.commit()

    statements = []
    event.listen(store.engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    legacy_jobs = [(f"legacy-{index:03d}", {"reported_posted_at": "2026-10-06"}) for index in range(101)]
    try:
        with store.engine.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
            m.metadata.create_all(connection)
            _insert_newest_jobs(connection, legacy_jobs)
        statements.clear()

        def visible(rows):
            for row in rows:
                if row["id"] == "legacy-099":
                    # Committed by another connection: our snapshot must not see it in the next batch.
                    with store.engine.begin() as other:
                        other.execute(update(m.jobs).where(m.jobs.c.id == "legacy-100").values(title="Later write"))
                yield row

        page = store.jobs(sort="newest", limit=2, offset=99, row_filter=visible)

        assert [row["id"] for row in page] == ["legacy-099", "legacy-100"]
        assert page[1]["title"] == "Newest fixture"
        payload_selects = [statement for statement in statements
                           if statement.startswith("SELECT") and "canonical_jobs" in statement]
        assert len(payload_selects) == -(-len(legacy_jobs) // 100)
        assert not [statement for statement in statements if statement.startswith("FETCH ABSOLUTE")]
    finally:
        with store.engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        store.engine.dispose()


@pytest.mark.parametrize("newest_store", ["postgresql", "postgresql-autocommit"], indirect=True)
def test_postgres_newest_closes_cursor_on_every_exit_path(newest_store):
    store, connection = newest_store
    _insert_newest_jobs(connection, [
        ("older", {"reported_posted_at": "2026-10-05T00:00:00Z"}),
        ("newer", {"reported_posted_at": "2026-10-06T00:00:00Z"}),
        ("newest", {"reported_posted_at": "2026-10-07T00:00:00Z"}),
    ])

    def cursor_names():
        return [row[0] for row in connection.exec_driver_sql("SELECT name FROM pg_cursors")]

    page = store.jobs(sort="newest", limit=10, connection=connection)
    assert [row["id"] for row in page] == ["newest", "newer", "older"]
    assert cursor_names() == []

    early = store.jobs(sort="newest", limit=1, connection=connection)
    assert [row["id"] for row in early] == ["newest"]
    assert cursor_names() == []

    def failing(rows):
        raise RuntimeError("synthetic visibility failure")

    with pytest.raises(RuntimeError, match="synthetic visibility failure"):
        store.jobs(sort="newest", limit=10, row_filter=failing, connection=connection)
    assert cursor_names() == []


class _CloseFailingConnection:
    def __init__(self, error):
        self.error = error

    def execute(self, statement):
        if isinstance(statement, _CloseNewestCursor):
            raise self.error


def test_postgres_newest_cursor_close_error_preserves_original_error():
    original = RuntimeError("original failure")
    connection = _CloseFailingConnection(PendingRollbackError("connection invalidated"))
    with pytest.raises(RuntimeError) as raised:
        with _postgres_newest_source(connection, select(m.jobs.c.id), owned_snapshot=True):
            raise original
    assert raised.value is original


def test_postgres_newest_cursor_close_error_surfaces_on_success():
    close_error = PendingRollbackError("connection invalidated")
    connection = _CloseFailingConnection(close_error)
    with pytest.raises(PendingRollbackError) as raised:
        with _postgres_newest_source(connection, select(m.jobs.c.id), owned_snapshot=True):
            pass
    assert raised.value is close_error


class JobSortingApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-job-sorting-api-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'jobs.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        jobs = self.store.jobs(profile_id="fixture")
        self.job_ids = sorted(job["id"] for job in jobs)
        self.by_id = {job["id"]: job for job in jobs}
        self.app = create_app(self.store, "http://127.0.0.1:1", self.root,
                              "redis://127.0.0.1:1/0", operation_mode="FIXTURE")

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def _set_attributes(self, values):
        with self.store.engine.begin() as connection:
            for job_id, changes in values.items():
                attributes = dict(self.by_id[job_id]["attributes"])
                attributes.update(changes)
                connection.execute(update(m.jobs).where(m.jobs.c.id == job_id)
                                   .values(attributes=attributes))

    def _set_company_names(self, values):
        with self.store.engine.begin() as connection:
            for job_id, name in values.items():
                company_id = f"sort-company-{job_id}"
                existing = connection.execute(select(m.companies.c.id).where(
                    m.companies.c.id == company_id
                )).first()
                if existing:
                    connection.execute(update(m.companies).where(m.companies.c.id == company_id)
                                       .values(name=name))
                else:
                    connection.execute(insert(m.companies).values(
                        id=company_id, name=name, domain="", parent_company_id=None, relationship_type=None,
                    ))
                    connection.execute(update(m.jobs).where(m.jobs.c.id == job_id)
                                       .values(company_id=company_id))

    def _salary_rows(self):
        """Add intentionally varied salary metadata without calling a live source."""
        specs = [
            ("range", {"salary_min": 80000, "salary_max": 120000, "salary_period": "YEAR", "salary_currency": "USD"}),
            ("low_endpoint", {"salary_min": 95000, "salary_max": None, "salary_period": "YEAR", "salary_currency": "USD"}),
            ("high_endpoint", {"salary_min": None, "salary_max": 95000, "salary_period": "YEAR", "salary_currency": "USD"}),
            ("missing", {}),
            ("invalid", {"salary_min": "not-a-number", "salary_max": "90000", "salary_period": "YEAR", "salary_currency": "USD"}),
            ("inverted", {"salary_min": 110000, "salary_max": 90000, "salary_period": "YEAR", "salary_currency": "USD"}),
            ("hourly", {"salary_min": 80, "salary_max": 100, "salary_period": "HOUR", "salary_currency": "USD"}),
            ("currency", {"salary_min": 200000, "salary_max": 250000, "salary_period": "YEAR", "salary_currency": "CAD"}),
            ("negative_low", {"salary_min": -1, "salary_max": 90000, "salary_period": "YEAR", "salary_currency": "USD"}),
            ("negative_high", {"salary_min": 80000, "salary_max": -1, "salary_period": "YEAR", "salary_currency": "USD"}),
            ("negative_only", {"salary_min": -1, "salary_max": None, "salary_period": "YEAR", "salary_currency": "USD"}),
        ]
        with self.store.engine.begin() as connection:
            for name, salary in specs:
                company_id = f"salary-company-{name}"
                job_id = f"salary-job-{name}"
                connection.execute(insert(m.companies).values(
                    id=company_id, name="Salary fixture", domain="", parent_company_id=None,
                    relationship_type=None,
                ))
                connection.execute(insert(m.jobs).values(
                    id=job_id, company_id=company_id, requisition=job_id, title=f"Salary {name}",
                    description="Synthetic salary sorting fixture", skills=[], location="Remote",
                    remote_type="REMOTE", attributes=salary,
                ))
                connection.execute(insert(m.routes).values(
                    id=f"salary-route-{name}", job_id=job_id, company_id=company_id,
                    provider="mock-ats", tenant="salary-fixture", requisition=job_id,
                    url="https://example.invalid/apply",
                ))
        return [f"salary-job-{name}" for name, _ in specs]

    def test_salary_sort_uses_highest_disclosed_annual_usd_endpoint_and_keeps_unknown_last(self):
        ids = self._salary_rows()
        (range_id, low_id, high_id, missing_id, invalid_id, inverted_id, hourly_id,
         currency_id, negative_low_id, negative_high_id, negative_only_id) = ids
        with TestClient(self.app) as client:
            high = client.get("/jobs", params={"sort": "salary_high", "title": "Salary"})
            low = client.get("/jobs", params={"sort": "salary_low", "title": "Salary"})
            limited = client.get("/jobs", params={"sort": "salary_high", "title": "Salary", "limit": 1})
            self.assertEqual(high.status_code, 200, high.text)
            self.assertEqual(low.status_code, 200, low.text)
            self.assertEqual([row["id"] for row in high.json()["jobs"][:3]],
                             [range_id, high_id, low_id])
            self.assertEqual([row["id"] for row in low.json()["jobs"][:3]],
                             [high_id, low_id, range_id])
            for response in (high, low):
                ordered = [row["id"] for row in response.json()["jobs"]]
                self.assertEqual(ordered[-8:], sorted([missing_id, invalid_id, inverted_id, hourly_id,
                    currency_id, negative_low_id, negative_high_id, negative_only_id]))
            self.assertEqual([row["id"] for row in limited.json()["jobs"]], [range_id])
            self.assertEqual(client.get("/jobs", params={"sort": "salary"}).status_code, 422)

    def test_salary_unit_availability_and_bounds_are_explicit_before_limit(self):
        ids = self._salary_rows()
        by_name = {name: f"salary-job-{name}" for name in (
            "range", "low_endpoint", "high_endpoint", "missing", "invalid", "inverted",
            "hourly", "currency", "negative_low", "negative_high", "negative_only",
        )}
        self.assertEqual(set(ids), set(by_name.values()))
        params = {"title": "Salary", "sort": "title"}
        with TestClient(self.app) as client:
            # No salary filters still returns every posting, including unknowns.
            self.assertEqual(len(client.get("/jobs", params=params).json()["jobs"]), len(ids))
            annual = client.get("/jobs", params={**params, "salary_min": 90000})
            self.assertEqual(annual.status_code, 200, annual.text)
            self.assertEqual({item["id"] for item in annual.json()["jobs"]},
                             {by_name["range"], by_name["high_endpoint"]})
            hourly = client.get("/jobs", params={
                **params, "salary_period": "HOUR", "salary_min": 85, "limit": 1,
            })
            self.assertEqual(hourly.status_code, 200, hourly.text)
            self.assertEqual([item["id"] for item in hourly.json()["jobs"]], [by_name["hourly"]])
            # Undisclosed salary is opt-in and does not smuggle annual/CAD/invalid data
            # into a requested hourly range, or turn an estimate into a verified offer.
            allowed = client.get("/jobs", params={
                **params, "salary_period": "HOUR", "salary_min": 85,
                "salary_unknown_allowed": "true",
            })
            self.assertEqual({item["id"] for item in allowed.json()["jobs"]},
                             {by_name["hourly"], by_name["missing"]})
            known = client.get("/jobs", params={
                **params, "salary_period": "HOUR", "salary_known_only": "true",
            })
            self.assertEqual([item["id"] for item in known.json()["jobs"]], [by_name["hourly"]])
            self.assertEqual(client.get("/jobs", params={
                **params, "salary_period": "HOUR", "salary_min": 105,
            }).json()["jobs"], [])
            self.assertEqual(client.get("/jobs", params={
                **params, "salary_period": "HOUR", "salary_min": 85,
                "sort": "salary_high",
            }).json()["jobs"][0]["id"], by_name["hourly"])
            for bad in (
                {"salary_period": "MONTH"}, {"salary_min": -1},
                {"salary_min": 100, "salary_max": 99},
                {"salary_known_only": "true", "salary_unknown_allowed": "true"},
            ):
                with self.subTest(bad=bad):
                    self.assertEqual(client.get("/jobs", params={**params, **bad}).status_code, 422)
            # A source-derived estimate is not employer-reported compensation.
            with self.store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.id == by_name["hourly"])
                                   .values(attributes={
                                       "salary_min": 80, "salary_max": 100,
                                       "salary_period": "HOUR", "salary_currency": "USD",
                                       "salary_source": "ESTIMATED",
                                   }))
            after_estimate = client.get("/jobs", params={
                **params, "salary_period": "HOUR", "salary_min": 85,
                "salary_unknown_allowed": "true",
            })
            self.assertEqual([item["id"] for item in after_estimate.json()["jobs"]],
                             [by_name["missing"]])

    def test_saved_salary_unit_and_unknown_policy_reopen_with_validated_types(self):
        payload = {
            "id": "hourly-saved", "profile_id": "fixture", "name": "Hourly roles",
            "enabled": False, "include_titles": [], "remote": "ANY",
            "employment_types": [], "source_ids": [],
            "job_filters": {
                "q": "", "remote_type": "", "provider": "", "sort": "salary_high",
                "salary_min": "85", "salary_max": "", "salary_period": "HOUR",
                "salary_policy": "ALLOW_UNKNOWN",
            },
        }
        with TestClient(self.app) as client:
            self.assertEqual(client.put("/search-profiles", json=payload).status_code, 200)
            for bad_key, bad_value in (
                ("salary_period", "MONTH"), ("salary_period", []),
                ("salary_policy", "ESTIMATE_AS_OFFER"), ("salary_policy", []),
            ):
                with self.subTest(bad_key=bad_key, bad_value=bad_value):
                    bad = {**payload, "id": "invalid-salary",
                           "job_filters": {**payload["job_filters"], bad_key: bad_value}}
                    self.assertEqual(client.put("/search-profiles", json=bad).status_code, 422)
        reopened = Store(f"sqlite:///{(self.root / 'jobs.db').as_posix()}")
        try:
            with TestClient(create_app(reopened, "http://127.0.0.1:1", self.root,
                                       "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
                rows = client.get("/search-profiles", params={"profile_id": "fixture"}).json()["search_profiles"]
                saved = next(row["criteria"]["job_filters"] for row in rows
                             if row["id"] == "hourly-saved")
                self.assertEqual((saved["salary_period"], saved["salary_policy"], saved["salary_min"]),
                                 ("HOUR", "ALLOW_UNKNOWN", "85"))
                self.assertEqual(client.get("/jobs", params={
                    "profile_id": "other", "search_profile_id": "hourly-saved",
                }).status_code, 409)
        finally:
            reopened.engine.dispose()

    def test_salary_sort_is_saved_profile_scoped_and_restored_after_store_reopen(self):
        payload = {"id": "salary-sort", "profile_id": "fixture", "name": "Salary order",
                   "enabled": False, "include_titles": [], "remote": "ANY", "employment_types": [],
                   "source_ids": [], "job_filters": {"q": "", "remote_type": "", "provider": "",
                                                        "sort": "salary_high"}}
        with TestClient(self.app) as client:
            saved = client.put("/search-profiles", json=payload)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(client.get("/search-profiles", params={"profile_id": "other"})
                             .json()["search_profiles"], [])
            invalid = {**payload, "id": "bad-sort", "job_filters": {**payload["job_filters"],
                                                                        "sort": "salary"}}
            self.assertEqual(client.put("/search-profiles", json=invalid).status_code, 422)
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{(self.root / 'jobs.db').as_posix()}")
        reopened = create_app(self.store, "http://127.0.0.1:1", self.root,
                              "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        with TestClient(reopened) as client:
            row = next(item for item in client.get("/search-profiles", params={"profile_id": "fixture"})
                       .json()["search_profiles"] if item["id"] == "salary-sort")
            self.assertEqual(row["criteria"]["job_filters"]["sort"], "salary_high")
            self.assertEqual(client.get("/jobs", params={"profile_id": "fixture",
                                                           "search_profile_id": "salary-sort"}).status_code, 200)

    def test_newest_orders_matching_rows_before_limit_without_changing_existing_sorts(self):
        old_id, new_id = self.job_ids
        self._set_attributes({
            old_id: {"reported_posted_at": "2026-10-01T00:00:00Z"},
            new_id: {"reported_posted_at": "2026-10-07T00:00:00Z"},
        })
        with self.store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(m.jobs.c.id == old_id).values(title="Alpha Old"))
            connection.execute(update(m.jobs).where(m.jobs.c.id == new_id).values(title="Zulu New"))
            before_matches = [dict(row) for row in connection.execute(
                select(m.matches).where(m.matches.c.profile_id == "fixture").order_by(m.matches.c.job_id)
            ).mappings()]

        with TestClient(self.app) as client:
            newest = client.get("/jobs", params={"profile_id": "fixture", "sort": "newest", "limit": 1})
            self.assertEqual(newest.status_code, 200, newest.text)
            self.assertEqual([row["id"] for row in newest.json()["jobs"]], [new_id])
            all_newest = client.get("/jobs", params={"profile_id": "fixture", "sort": "newest"})
            self.assertEqual([row["id"] for row in all_newest.json()["jobs"]], [new_id, old_id])
            by_title = client.get("/jobs", params={"profile_id": "fixture", "sort": "title"})
            self.assertEqual([row["id"] for row in by_title.json()["jobs"]], [old_id, new_id])
            by_score = client.get("/jobs", params={"profile_id": "fixture", "sort": "score"})
            self.assertEqual([row["id"] for row in by_score.json()["jobs"]], [old_id, new_id])

        with self.store.engine.connect() as connection:
            after_matches = [dict(row) for row in connection.execute(
                select(m.matches).where(m.matches.c.profile_id == "fixture").order_by(m.matches.c.job_id)
            ).mappings()]
        self.assertEqual(after_matches, before_matches)

    def test_newest_deep_page_stops_visibility_after_requested_ordered_prefix(self):
        old_id, new_id = self.job_ids
        self._set_attributes({
            old_id: {"reported_posted_at": "2026-10-01T00:00:00Z"},
            new_id: {"reported_posted_at": "2026-10-07T00:00:00Z"},
        })
        checked = []

        def visible(rows):
            for row in rows:
                checked.append(row["id"])
                yield row

        page = self.store.jobs(sort="newest", limit=1, offset=1, row_filter=visible)
        self.assertEqual([row["id"] for row in page], [old_id])
        self.assertEqual(checked, [new_id, old_id])

    def test_newest_large_corpus_does_not_drain_visibility_batches(self):
        with self.store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id="newest-scale-company", name="Newest scale", domain="",
                parent_company_id=None, relationship_type=None,
            ))
            connection.execute(insert(m.jobs), [{
                "id": f"newest-scale-{index:04d}", "company_id": "newest-scale-company",
                "requisition": f"newest-scale-{index:04d}", "title": "Scale fixture",
                "description": "Synthetic pagination scale row", "skills": [], "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {"reported_posted_at": f"2026-10-{(index % 28) + 1:02d}T00:00:00Z"},
            } for index in range(205)])
            connection.execute(insert(m.routes), [{
                "id": f"newest-scale-route-{index:04d}", "job_id": f"newest-scale-{index:04d}",
                "company_id": "newest-scale-company", "provider": "fixture", "tenant": "scale",
                "requisition": f"newest-scale-{index:04d}", "url": "https://example.invalid/apply",
            } for index in range(205)])
        checked = []

        def visible(rows):
            for row in rows:
                checked.append(row["id"])
                yield row

        page = self.store.jobs(sort="newest", limit=40, row_filter=visible)
        self.assertEqual(len(page), 40)
        self.assertEqual(len(checked), 40)
        self.assertEqual(checked, [row["id"] for row in page])

    def test_newest_uses_first_seen_when_no_posted_time_claim_was_supplied(self):
        fallback_id, unknown_id = self.job_ids
        self._set_attributes({
            fallback_id: {"reported_posted_at": None, "reported_posted_at_raw": None,
                          "first_seen_at": "2026-10-05T12:00:00Z"},
            unknown_id: {"reported_posted_at": "also-not-a-date", "first_seen_at": "not-a-date"},
        })
        with TestClient(self.app) as client:
            response = client.get("/jobs", params={"sort": "newest"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([row["id"] for row in response.json()["jobs"]], [fallback_id, unknown_id])

    def test_newest_breaks_equal_effective_timestamp_ties_by_job_id(self):
        first_id, second_id = self.job_ids
        self._set_attributes({
            first_id: {"reported_posted_at": "2026-10-05T12:00:00Z"},
            second_id: {"reported_posted_at": "2026-10-05T07:00:00-05:00"},
        })
        with TestClient(self.app) as client:
            response = client.get("/jobs", params={"sort": "newest"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([row["id"] for row in response.json()["jobs"]], [first_id, second_id])

    def test_company_sort_is_case_insensitive_and_applies_limit_after_ordering(self):
        first_id, second_id = self.job_ids
        self._set_company_names({first_id: "Zulu Systems", second_id: "alpha Systems"})
        with TestClient(self.app) as client:
            response = client.get("/jobs", params={"sort": "company", "limit": 1})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([row["id"] for row in response.json()["jobs"]], [second_id])

    def test_company_sort_places_blank_names_after_named_and_breaks_ties_by_job_id(self):
        first_id, second_id = self.job_ids
        self._set_company_names({first_id: "  ", second_id: "Acme Systems"})
        with TestClient(self.app) as client:
            named_before_blank = client.get("/jobs", params={"sort": "company"})
        self.assertEqual(named_before_blank.status_code, 200, named_before_blank.text)
        self.assertEqual([row["id"] for row in named_before_blank.json()["jobs"]], [second_id, first_id])

        self._set_company_names({first_id: "Acme Systems", second_id: "acme systems"})
        with TestClient(self.app) as client:
            tied = client.get("/jobs", params={"sort": "company"})
        self.assertEqual(tied.status_code, 200, tied.text)
        self.assertEqual([row["id"] for row in tied.json()["jobs"]], self.job_ids)


if __name__ == "__main__":
    unittest.main()
