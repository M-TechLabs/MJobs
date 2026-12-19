"""Deterministic REPEATED_AGGREGATOR_APPEARANCE evidence (MJ-REQ-056).

Read-only: never fetches, never mutates application state. The rule is a pure
function of already-persisted collection lineage for one canonical company.

"Same canonical employer" is deliberately strict: the company itself plus companies
that share a *verified* alias or *verified* non-aggregator domain with it. Aggregator
adapters mint a distinct company id per aggregator, and a bare name match is never
treated as identity, so unverified look-alikes never count.

Rule (documented in one place, tested at the boundary):
  within the last WINDOW_DAYS, count observations of the company's postings that
  were collected through a supported aggregator source (a company source whose
  provider is in AGGREGATOR_PROVIDERS), and fire when either
    * at least MIN_DISTINCT_AGGREGATORS distinct aggregator providers observed it, or
    * at least MIN_DISTINCT_POSTINGS distinct postings were observed.
A single posting seen again by the same aggregator never counts twice.
"""
from datetime import datetime, timedelta

from sqlalchemy import func, select

from packages.persistence import models as m

AGGREGATOR_PROVIDERS = frozenset({"wwr", "remoteok", "remotive", "arbeitnow", "usajobs", "yubhub"})
WINDOW_DAYS = 30
MIN_DISTINCT_AGGREGATORS = 2
MIN_DISTINCT_POSTINGS = 3


def _cutoff(timestamp):
    return (datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            - timedelta(days=WINDOW_DAYS)).isoformat()


def employer_cluster(connection, company_id):
    """The company id plus ids provably the same employer (verified alias/domain)."""
    cluster = {company_id}
    aliases, domains = m.company_aliases, m.company_domains
    own = select(aliases.c.normalized_alias).where(
        aliases.c.company_id == company_id, aliases.c.verified.is_(True))
    cluster.update(connection.execute(select(aliases.c.company_id).where(
        aliases.c.verified.is_(True), aliases.c.normalized_alias.in_(own))).scalars())
    own_domains = select(domains.c.domain).where(
        domains.c.company_id == company_id, domains.c.verified.is_(True))
    cluster.update(connection.execute(select(domains.c.company_id).where(
        domains.c.verified.is_(True), domains.c.domain.in_(own_domains))).scalars())
    return sorted(cluster)


def is_aggregator_provider(provider):
    return provider in AGGREGATOR_PROVIDERS


def repeated_aggregator_evidence(connection, company_id, timestamp):
    """Return bounded evidence for the trigger, or None when the threshold is unmet."""
    if not company_id:
        return None
    cluster = employer_cluster(connection, company_id)
    candidates, sources, postings = m.posting_value_candidates, m.company_sources, m.postings
    row = connection.execute(
        select(func.count(func.distinct(sources.c.provider)),
               func.count(func.distinct(candidates.c.posting_id)))
        .select_from(candidates
                     .join(sources, sources.c.id == candidates.c.company_source_id)
                     .join(postings, postings.c.id == candidates.c.posting_id)
                     .join(m.jobs, m.jobs.c.id == postings.c.job_id))
        .where(m.jobs.c.company_id.in_(cluster),
               sources.c.company_id.in_(cluster),
               sources.c.provider.in_(sorted(AGGREGATOR_PROVIDERS)),
               candidates.c.observed_at >= _cutoff(timestamp))).one()
    aggregators, distinct_postings = int(row[0]), int(row[1])
    if aggregators < MIN_DISTINCT_AGGREGATORS and distinct_postings < MIN_DISTINCT_POSTINGS:
        return None
    return {"distinct_aggregators": aggregators, "distinct_postings": distinct_postings,
            "window_days": WINDOW_DAYS}
