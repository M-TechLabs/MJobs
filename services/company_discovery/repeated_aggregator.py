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
MAX_CLUSTER_COMPANIES = 64
MAX_CLUSTER_HOPS = 8


def _cutoff(timestamp):
    return (datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            - timedelta(days=WINDOW_DAYS)).isoformat()


def employer_cluster(connection, company_id):
    """The company id plus ids provably the same employer (verified alias/domain).

    Verified alias and domain links are followed transitively so an employer
    whose per-aggregator company rows are connected through a chain of verified
    evidence still forms one cluster. Expansion is bounded to
    MAX_CLUSTER_COMPANIES deterministic ids and MAX_CLUSTER_HOPS hops. If a
    larger verified cluster exists, the bounded result is a deterministic
    subset: it can only undercount evidence, never include unverified members
    or overstate identity. Unverified rows never bridge.
    """
    cluster = {company_id}
    frontier = [company_id]
    aliases, domains = m.company_aliases, m.company_domains
    hops = 0
    while (frontier and len(cluster) < MAX_CLUSTER_COMPANIES
           and hops < MAX_CLUSTER_HOPS):
        hops += 1
        shared_aliases = select(aliases.c.normalized_alias).where(
            aliases.c.company_id.in_(frontier), aliases.c.verified.is_(True))
        shared_domains = select(domains.c.domain).where(
            domains.c.company_id.in_(frontier), domains.c.verified.is_(True))
        # Each query is ordered and limited, so a heavily shared alias or
        # domain cannot materialize more than the cluster can still accept.
        remaining = MAX_CLUSTER_COMPANIES - len(cluster)
        alias_neighbors = connection.execute(select(aliases.c.company_id).distinct().where(
            aliases.c.verified.is_(True),
            aliases.c.normalized_alias.in_(shared_aliases),
            ~aliases.c.company_id.in_(sorted(cluster))
        ).order_by(aliases.c.company_id).limit(remaining)).scalars().all()
        domain_neighbors = connection.execute(select(domains.c.company_id).distinct().where(
            domains.c.verified.is_(True),
            domains.c.domain.in_(shared_domains),
            ~domains.c.company_id.in_(sorted(cluster))
        ).order_by(domains.c.company_id).limit(remaining)).scalars().all()
        next_frontier = sorted(set(alias_neighbors) | set(domain_neighbors))[:remaining]
        if not next_frontier:
            break
        cluster.update(next_frontier)
        frontier = next_frontier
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
