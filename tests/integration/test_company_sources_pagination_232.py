"""Pagination tests for GET /company-sources registry endpoint (Refs #232)."""
import base64
import json
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.sources import list_company_job_sources, list_company_job_sources_page


def _seed_sources(store: Store, count: int, *, company_id: str | None = None) -> list[str]:
    companies = {}
    rows = []
    for index in range(count):
        cid = company_id or f"company-{index // 3:03d}"
        if cid not in companies:
            companies[cid] = {"id": cid, "name": f"Company {cid}", "domain": f"{cid}.example.invalid"}
        source_id = f"src-{cid}-{index:04d}"
        endpoint = f"https://{cid}.example.invalid/{index}/jobs.xml"
        rows.append({
            "id": source_id,
            "company_id": cid,
            "provider": "rss",
            "tenant": f"tenant-{index:04d}",
            "endpoint": endpoint,
            "feed_url": endpoint,
            "career_url": f"https://{cid}.example.invalid/{index}",
            "collection_strategy": "RSS",
            "discovered_automatically": True,
            "confidence": 0.85,
        })
    with store.engine.begin() as connection:
        existing_companies = set(
            connection.execute(
                m.companies.select().with_only_columns(m.companies.c.id).where(
                    m.companies.c.id.in_(companies.keys())
                )
            ).scalars()
        )
        new_companies = [row for cid, row in companies.items() if cid not in existing_companies]
        if new_companies:
            connection.execute(m.companies.insert(), new_companies)
        connection.execute(m.company_sources.insert(), rows)
    return [row["id"] for row in rows]


class CompanySourcesRegistryPaginationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-company-sources-paging-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'sources.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.client = TestClient(
            create_app(self.store, "http://127.0.0.1:8090", self.root, operation_mode="FIXTURE")
        )

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_legacy_response_under_cap_preserves_original_shape(self):
        _seed_sources(self.store, 3)
        response = self.client.get("/company-sources")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(set(body), {"company_sources"})
        self.assertEqual(len(body["company_sources"]), 3)

    def test_legacy_request_over_cap_returns_bounded_page_with_cursor(self):
        _seed_sources(self.store, 105)
        expected_ids = [row["id"] for row in list_company_job_sources(self.store)]

        first = self.client.get("/company-sources")
        self.assertEqual(first.status_code, 200, first.text)
        body = first.json()
        self.assertEqual(
            set(body),
            {"company_sources", "total_count", "limit", "next_cursor", "has_more"},
        )
        self.assertEqual(body["total_count"], 105)
        self.assertEqual(body["limit"], 100)
        self.assertTrue(body["has_more"])
        self.assertIsInstance(body["next_cursor"], str)
        self.assertEqual(len(body["company_sources"]), 100)

        second = self.client.get("/company-sources", params={"cursor": body["next_cursor"]})
        self.assertEqual(second.status_code, 200, second.text)
        second_body = second.json()
        self.assertEqual(second_body["total_count"], 105)
        self.assertEqual(second_body["limit"], 40)
        self.assertFalse(second_body["has_more"])
        self.assertIsNone(second_body["next_cursor"])
        self.assertEqual(len(second_body["company_sources"]), 5)

        seen_ids = [row["id"] for row in body["company_sources"]] + [
            row["id"] for row in second_body["company_sources"]
        ]
        self.assertEqual(seen_ids, expected_ids)

    def test_cursor_pagination_walks_all_rows_and_scopes_by_company_id(self):
        _seed_sources(self.store, 10, company_id="company-a")
        _seed_sources(self.store, 5, company_id="company-b")
        expected_a = [row["id"] for row in list_company_job_sources(self.store, "company-a")]

        collected = []
        cursor = None
        while True:
            params = {"company_id": "company-a", "limit": 4}
            if cursor is not None:
                params["cursor"] = cursor
            response = self.client.get("/company-sources", params=params)
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["total_count"], 10)
            self.assertEqual(body["limit"], 4)
            collected.extend(row["id"] for row in body["company_sources"])
            if not body["has_more"]:
                self.assertIsNone(body["next_cursor"])
                break
            cursor = body["next_cursor"]
        self.assertEqual(collected, expected_a)

        first_a = self.client.get("/company-sources", params={"company_id": "company-a", "limit": 4}).json()
        cross_scope = self.client.get(
            "/company-sources", params={"company_id": "company-b", "cursor": first_a["next_cursor"]}
        )
        self.assertEqual(cross_scope.status_code, 422)

    def test_invalid_limits_and_cursors_fail_closed(self):
        _seed_sources(self.store, 5)
        self.assertEqual(self.client.get("/company-sources", params={"limit": 0}).status_code, 422)
        self.assertEqual(self.client.get("/company-sources", params={"limit": 101}).status_code, 422)
        self.assertEqual(self.client.get("/company-sources", params={"cursor": "not-a-cursor"}).status_code, 422)

        first = self.client.get("/company-sources", params={"limit": 2}).json()
        # Decode the real scope and build a cursor pointing past total_count.
        raw_payload = json.loads(base64.b64decode(first["next_cursor"].encode("ascii"), altchars=b"-_"))
        raw_payload["offset"] = 50
        stale_cursor = base64.urlsafe_b64encode(
            json.dumps(raw_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        ).decode("ascii")
        self.assertEqual(self.client.get("/company-sources", params={"cursor": stale_cursor}).status_code, 409)

        with self.assertRaisesRegex(ValueError, "COMPANY_SOURCE_PAGE_LIMIT_INVALID"):
            list_company_job_sources_page(self.store, limit=0)
        with self.assertRaisesRegex(ValueError, "COMPANY_SOURCE_PAGE_LIMIT_INVALID"):
            list_company_job_sources_page(self.store, limit=101)
        with self.assertRaisesRegex(ValueError, "COMPANY_SOURCE_PAGE_LIMIT_INVALID"):
            list_company_job_sources_page(self.store, limit=True)
        with self.assertRaisesRegex(ValueError, "COMPANY_SOURCE_PAGE_OFFSET_INVALID"):
            list_company_job_sources_page(self.store, offset=-1)
        with self.assertRaisesRegex(ValueError, "COMPANY_SOURCE_PAGE_OFFSET_INVALID"):
            list_company_job_sources_page(self.store, offset=True)


if __name__ == "__main__":
    unittest.main()
