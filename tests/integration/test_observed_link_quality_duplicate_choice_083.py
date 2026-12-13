"""Recorded candidate-bound link outcomes break equal-authority/time ties."""
from datetime import datetime, timedelta
import hashlib
import json
import unittest
from types import SimpleNamespace

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.company_discovery.quality import source_quality
from services.company_discovery.sources import upsert_company_job_source
from services.dedupe.source_values import resolve_job_values
from services.discovery.company_feed import import_company_feed_jobs
from tests.integration import test_company_feed_quality as feed_tests


class ObservedLinkQualityDuplicateChoiceTests(unittest.TestCase):
    setUp = feed_tests.CompanyFeedQualityTests.setUp
    tearDown = feed_tests.CompanyFeedQualityTests.tearDown
    _item = feed_tests.CompanyFeedQualityTests._item

    def report(self, item, endpoint, **changes):
        url = endpoint.split("/jobs.json", 1)[0] + item["url"]
        values = dict(external_key=item["id"],
            raw_sha256=hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False,
                separators=(",", ":"), allow_nan=False).encode()).hexdigest(),
            requested_url=url, endpoint=endpoint, observed_at=now(), final_url=url,
            result="ACCURATE", reason="DECLARED_JOB_IDENTITY_MATCH", response_status=200,
            response_sha256="a" * 64, identity_evidence=("DECLARED_IDENTITY_ONLY",))
        return SimpleNamespace(**(values | changes))

    def _source_and_item(self, name, title):
        endpoint = f"https://{name}.example/jobs.json"
        source = upsert_company_job_source(
            self.store, company_id="company", provider="rss", tenant_identifier="tenant",
            public_api_url=endpoint, collection_strategy="PUBLIC_JSON")
        item = dict(self._item(title=title), id="shared-role")
        return source, endpoint, item

    def _ingest_source(self, source, endpoint, item, report):
        return import_company_feed_jobs(
            self.store, company_id="company", source_id=source["id"], provider="rss",
            tenant="tenant", endpoint=endpoint, strategy="PUBLIC_JSON", items=[item],
            fetch_available=True, link_reports=[report])

    def test_observed_link_accuracy_breaks_equal_authority_equal_time_tie(self):
        timestamp = now()
        rich, rich_endpoint, rich_item = self._source_and_item("accurate", "Accurate listing")
        poor, poor_endpoint, poor_item = self._source_and_item("inaccurate", "Broken listing")
        rich_url = "https://accurate.example" + rich_item["url"]
        poor_url = "https://inaccurate.example" + poor_item["url"]
        rich_report = self.report(rich_item, endpoint=rich_endpoint, observed_at=timestamp,
                                  requested_url=rich_url, final_url=rich_url)
        poor_report = self.report(poor_item, endpoint=poor_endpoint, observed_at=timestamp,
                                  result="INACCURATE", reason="OBSERVED_HTTP_NOT_FOUND",
                                  response_status=404, requested_url=poor_url, final_url=poor_url)
        self._ingest_source(rich, rich_endpoint, rich_item, rich_report)
        self._ingest_source(poor, poor_endpoint, poor_item, poor_report)
        job_id = identity("company", "rss", "tenant", "shared-role")

        with self.store.engine.begin() as connection:
            # Keep source authority and candidate freshness exactly tied.
            connection.execute(update(m.source_quality_observations).values(observed_at=timestamp))
            connection.execute(update(m.posting_value_candidates).values(observed_at=timestamp))
            at = (datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                  + timedelta(minutes=1)).isoformat()
            resolution = resolve_job_values(connection, job_id,
                at=at,
                seen_at=timestamp)["attributes"]["source_resolution"]
        self.assertEqual({row["authority"] for row in resolution["candidates"]}, {"UNKNOWN"})
        self.assertEqual({row["observed_at"] for row in resolution["candidates"]}, {timestamp})
        with self.store.engine.connect() as connection:
            qualities = [source_quality(connection, company_source_id=source["id"],
                endpoint=endpoint, at=at) for source, endpoint in
                ((rich, rich_endpoint), (poor, poor_endpoint))]
        self.assertEqual(qualities[0]["coverage"], qualities[1]["coverage"])
        for first, second in zip(qualities[0]["components"].items(), qualities[1]["components"].items()):
            if first[0] != "application_link_accuracy":
                self.assertEqual(first, second)
        self.assertEqual(sorted(q["components"]["application_link_accuracy"] for q in qualities), [0.0, 100.0])
        with self.store.engine.connect() as connection:
            evidence = connection.execute(select(m.source_application_link_observations.c.result,
                m.posting_value_candidates.c.company_source_id)
                .select_from(m.source_application_link_observations.join(m.posting_value_candidates))).all()
        self.assertEqual({row[0] for row in evidence}, {"ACCURATE", "INACCURATE"})
        self.assertEqual({row[1] for row in evidence}, {rich["id"], poor["id"]})
        self.assertEqual(self.store.job(job_id)["title"], "Accurate listing")
        self.assertEqual(resolution["effective_quality"], max(
            row["quality"]["score"] * row["quality"]["coverage"] / 100
            for row in resolution["candidates"]))

    def test_unknown_link_reports_leave_accuracy_component_unknown(self):
        source, endpoint, item = self._source_and_item("unknown", "Unknown listing")
        link_url = "https://unknown.example" + item["url"]
        report = self.report(item, endpoint=endpoint, requested_url=link_url, final_url=link_url,
                             result="UNKNOWN",
                             reason="JOB_IDENTITY_UNPROVEN")
        self._ingest_source(source, endpoint, item, report)
        with self.store.engine.connect() as connection:
            quality = connection.execute(select(m.source_quality_observations.c.id)
                .where(m.source_quality_observations.c.company_source_id == source["id"])).scalar_one()
            link = source_quality(connection, company_source_id=source["id"], endpoint=endpoint)
        self.assertIsNotNone(quality)
        self.assertIsNone(link["components"]["application_link_accuracy"])
