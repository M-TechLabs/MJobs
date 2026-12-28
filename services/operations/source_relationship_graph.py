"""Read-only, profile-scoped view of company, posting and application links."""

import unicodedata

from sqlalchemy import select, union

from packages.persistence import models as m


COMPANY_EVENTS = ("COMPANY_DISCOVERED", "COMPANY_SOURCE_ENROLLED")
MAX_GRAPH_NODES = 300
MAX_GRAPH_EDGES = 600
_GATHER_LIMIT = MAX_GRAPH_NODES + 1
_EDGE_GATHER_LIMIT = MAX_GRAPH_EDGES + 1


def _safe_text(value, limit=256):
    if not isinstance(value, str):
        return None
    normalized = unicodedata.normalize("NFKC", value)
    printable = "".join(character if character.isprintable() else " "
                        for character in normalized)
    return " ".join(printable.split())[:limit] or None


def _node(node_type, identifier, label, metadata):
    return {
        "id": f"{node_type}:{identifier}",
        "type": node_type,
        "label": label,
        "metadata": metadata,
    }


def _edge(edge_type, source, target):
    return {
        "id": f"{edge_type}:{source}>{target}",
        "source": source,
        "target": target,
        "type": edge_type,
    }


def read_source_relationship_graph(store, profile_id):
    """Return only graph records visible through this profile's durable links.

    Job visibility comes from profile matches or applications. Company-only
    visibility comes from this profile's discovery/enrollment audit events.
    Posting-source links are included only when a persisted value candidate
    links the source and a posting for a visible job.

    Every query is bounded, and the returned graph carries at most the
    frontend's 300-node/600-edge display cap plus one sentinel so the existing
    client can report truncation. The sentinel and ``truncated`` flag expose
    that the graph is a bounded projection, not the complete stored dataset.
    """
    store.profile(profile_id)
    truncated = False
    with store.engine.connect() as connection:
        events = [dict(row) for row in connection.execute(select(
            m.audit.c.action, m.audit.c.payload,
        ).where(
            m.audit.c.entity_id == profile_id,
            m.audit.c.action.in_(COMPANY_EVENTS),
        ).order_by(
            m.audit.c.timestamp.desc(), m.audit.c.id.desc(),
        ).limit(_GATHER_LIMIT)).mappings()]
        truncated = truncated or len(events) >= _GATHER_LIMIT
        visible_jobs_subquery = union(
            select(m.matches.c.job_id).where(m.matches.c.profile_id == profile_id),
            select(m.applications.c.job_id).where(
                m.applications.c.profile_id == profile_id
            ),
        ).subquery()
        visible_job_rows = connection.execute(select(
            visible_jobs_subquery.c.job_id,
        ).order_by(visible_jobs_subquery.c.job_id).limit(_GATHER_LIMIT)).scalars().all()
        truncated = truncated or len(visible_job_rows) >= _GATHER_LIMIT
        visible_job_ids = set(visible_job_rows)
        jobs = ([dict(row) for row in connection.execute(select(
            m.jobs.c.id, m.jobs.c.company_id, m.jobs.c.requisition,
            m.jobs.c.title, m.jobs.c.location, m.jobs.c.remote_type,
        ).where(
            m.jobs.c.id.in_(visible_job_ids),
        ).order_by(m.jobs.c.id).limit(_GATHER_LIMIT)).mappings()]
            if visible_job_ids else [])
        truncated = truncated or len(jobs) >= _GATHER_LIMIT
        visible_job_ids = {row["id"] for row in jobs}
        # Keep application ordering deterministic and bounded before loading
        # anything that depends on the selected rows.
        applications = [dict(row) for row in connection.execute(select(
            m.applications,
        ).where(
            m.applications.c.profile_id == profile_id,
            m.applications.c.job_id.in_(visible_job_ids),
        ).order_by(
            m.applications.c.job_id,
            m.applications.c.created_at.desc(), m.applications.c.id.desc(),
        ).limit(_GATHER_LIMIT)).mappings()] if visible_job_ids else []
        truncated = truncated or len(applications) >= _GATHER_LIMIT

        enrolled_company_ids = set()
        enrolled_source_ids = set()
        for event in events:
            payload = event["payload"] if isinstance(event["payload"], dict) else {}
            company_id = payload.get("company_id")
            source_id = payload.get("company_source_id")
            if isinstance(company_id, str) and company_id:
                enrolled_company_ids.add(company_id)
            if isinstance(source_id, str) and source_id:
                enrolled_source_ids.add(source_id)

        company_ids = enrolled_company_ids | {row["company_id"] for row in jobs}
        companies = ([dict(row) for row in connection.execute(select(
            m.companies.c.id, m.companies.c.name, m.companies.c.domain,
        ).where(
            m.companies.c.id.in_(company_ids),
        ).order_by(m.companies.c.name, m.companies.c.id).limit(
            _GATHER_LIMIT)).mappings()] if company_ids else [])
        truncated = truncated or len(companies) >= _GATHER_LIMIT
        company_by_id = {row["id"]: row for row in companies}
        company_ids = set(company_by_id)

        postings = ([dict(row) for row in connection.execute(select(
            m.postings.c.id, m.postings.c.job_id, m.postings.c.source,
            m.postings.c.source_job_id, m.postings.c.fetched_at,
        ).where(
            m.postings.c.job_id.in_(visible_job_ids),
        ).order_by(m.postings.c.job_id, m.postings.c.id).limit(
            _GATHER_LIMIT)).mappings()] if visible_job_ids else [])
        truncated = truncated or len(postings) >= _GATHER_LIMIT
        posting_ids = {row["id"] for row in postings}
        candidate_source_ids = set()
        if posting_ids:
            candidate_rows = connection.execute(select(
                m.posting_value_candidates.c.company_source_id,
            ).where(
                m.posting_value_candidates.c.posting_id.in_(posting_ids),
            ).order_by(
                m.posting_value_candidates.c.company_source_id,
                m.posting_value_candidates.c.posting_id,
                m.posting_value_candidates.c.id,
            ).limit(_GATHER_LIMIT)).scalars().all()
            truncated = truncated or len(candidate_rows) >= _GATHER_LIMIT
            candidate_source_ids = set(candidate_rows)

        source_ids = enrolled_source_ids | candidate_source_ids
        sources = ([dict(row) for row in connection.execute(select(
            m.company_sources.c.id, m.company_sources.c.company_id,
            m.company_sources.c.provider, m.company_sources.c.tenant,
            m.company_sources.c.origin, m.company_sources.c.collection_strategy,
            m.company_sources.c.enabled,
        ).where(
            m.company_sources.c.id.in_(source_ids),
            m.company_sources.c.company_id.in_(company_ids),
        ).order_by(m.company_sources.c.id).limit(_GATHER_LIMIT)).mappings()]
            if source_ids and company_ids else [])
        truncated = truncated or len(sources) >= _GATHER_LIMIT
        source_by_id = {row["id"]: row for row in sources}
        source_ids = set(source_by_id)

        posting_source_links = set()
        if posting_ids and source_ids:
            link_rows = [row for row in connection.execute(select(
                m.posting_value_candidates.c.company_source_id,
                m.posting_value_candidates.c.posting_id,
            ).where(
                m.posting_value_candidates.c.posting_id.in_(posting_ids),
                m.posting_value_candidates.c.company_source_id.in_(source_ids),
            ).order_by(
                m.posting_value_candidates.c.company_source_id,
                m.posting_value_candidates.c.posting_id,
                m.posting_value_candidates.c.id,
            ).limit(_EDGE_GATHER_LIMIT)).mappings()]
            truncated = truncated or len(link_rows) >= _EDGE_GATHER_LIMIT
            posting_source_links = {
                (row["company_source_id"], row["posting_id"])
                for row in link_rows
            }

        routes = ([dict(row) for row in connection.execute(select(
            m.routes.c.id, m.routes.c.job_id, m.routes.c.provider,
            m.routes.c.tenant, m.routes.c.requisition,
        ).where(
            m.routes.c.job_id.in_(visible_job_ids),
        ).order_by(m.routes.c.job_id, m.routes.c.id).limit(
            _GATHER_LIMIT)).mappings()] if visible_job_ids else [])
        truncated = truncated or len(routes) >= _GATHER_LIMIT

    nodes = []
    edges = []
    node_ids = set()

    def add_node(node):
        if node["id"] not in node_ids:
            node_ids.add(node["id"])
            nodes.append(node)

    for company in companies:
        add_node(_node("company", company["id"], _safe_text(company["name"]) or "Company", {
            "company_id": company["id"],
            "domain": (_safe_text(company["domain"], 253) or "").casefold().rstrip(".") or None,
        }))

    for source in sources:
        company_node = f"company:{source['company_id']}"
        source_node = f"company_job_source:{source['id']}"
        if company_node not in node_ids:
            continue
        provider = _safe_text(source["provider"]) or "unknown"
        tenant = _safe_text(source["tenant"]) or "unknown"
        add_node(_node("company_job_source", source["id"],
                       f"{provider} · {tenant}", {
                           "company_source_id": source["id"],
                           "provider": provider,
                           "tenant": tenant,
                           "origin": _safe_text(source["origin"]) or "UNKNOWN",
                           "collection_strategy": _safe_text(source["collection_strategy"]) or "UNKNOWN",
                           "enabled": bool(source["enabled"]),
                       }))
        edges.append(_edge("company_source", company_node, source_node))

    for job in jobs:
        add_node(_node("canonical_job", job["id"], _safe_text(job["title"]) or "Job", {
            "job_id": job["id"],
            "company_id": job["company_id"],
            "requisition": _safe_text(job["requisition"]),
            "location": _safe_text(job["location"]),
            "remote_type": _safe_text(job["remote_type"]) or "UNKNOWN",
        }))

    for posting in postings:
        job_node = f"canonical_job:{posting['job_id']}"
        posting_node = f"job_posting:{posting['id']}"
        if job_node not in node_ids:
            continue
        add_node(_node("job_posting", posting["id"],
                       _safe_text(posting["source_job_id"]) or "Posting", {
            "posting_id": posting["id"],
            "source": _safe_text(posting["source"]) or "unknown",
            "source_job_id": _safe_text(posting["source_job_id"]),
            "fetched_at": _safe_text(posting["fetched_at"], 64),
        }))
        edges.append(_edge("job_posting", job_node, posting_node))

    for source_id, posting_id in posting_source_links:
        source_node = f"company_job_source:{source_id}"
        posting_node = f"job_posting:{posting_id}"
        if source_node in node_ids and posting_node in node_ids:
            edges.append(_edge("source_posting", source_node, posting_node))

    route_by_id = {row["id"]: row for row in routes}
    for route in routes:
        job_node = f"canonical_job:{route['job_id']}"
        route_node = f"application_route:{route['id']}"
        if job_node not in node_ids:
            continue
        provider = _safe_text(route["provider"]) or "unknown"
        requisition = _safe_text(route["requisition"]) or "unknown"
        add_node(_node("application_route", route["id"],
                       f"{provider} · {requisition}", {
                           "route_id": route["id"],
                           "provider": provider,
                           "tenant": _safe_text(route["tenant"]),
                           "requisition": requisition,
                       }))
        edges.append(_edge("job_route", job_node, route_node))

    for application in applications:
        route = route_by_id.get(application["route_id"])
        if route is None or route["job_id"] != application["job_id"]:
            continue
        route_node = f"application_route:{route['id']}"
        application_node = f"application:{application['id']}"
        if route_node not in node_ids:
            continue
        state = _safe_text(application["state"]) or "UNKNOWN"
        add_node(_node("application", application["id"], state, {
            "application_id": application["id"],
            "state": state,
            "target": _safe_text(application["target"]) or "UNKNOWN",
            "created_at": _safe_text(application["created_at"], 64),
            "submitted_at": _safe_text(application["submitted_at"], 64),
        }))
        edges.append(_edge("route_application", route_node, application_node))

    node_total = len(nodes)
    queues: dict[str, list[dict]] = {}
    for node in nodes:
        queues.setdefault(node["type"], []).append(node)
    type_order = sorted(queues)
    positions = {node_type: 0 for node_type in type_order}
    selected_nodes: list[dict] = []
    while len(selected_nodes) < MAX_GRAPH_NODES:
        progressed = False
        for node_type in type_order:
            index = positions[node_type]
            if index < len(queues[node_type]):
                selected_nodes.append(queues[node_type][index])
                positions[node_type] = index + 1
                progressed = True
                if len(selected_nodes) == MAX_GRAPH_NODES:
                    break
        if not progressed:
            break
    overflow_node = None
    for node_type in type_order:
        index = positions[node_type]
        if index < len(queues[node_type]):
            overflow_node = queues[node_type][index]
            positions[node_type] = index + 1
            break
    if overflow_node is not None:
        selected_nodes.append(overflow_node)
    nodes = sorted(selected_nodes, key=lambda node: (
        node["type"], node["label"].casefold(), node["id"],
    ))
    kept_node_ids = {node["id"] for node in nodes}
    unique_edges = {edge["id"]: edge for edge in edges}
    edges = sorted((
        edge for edge in unique_edges.values()
        if edge["source"] in kept_node_ids and edge["target"] in kept_node_ids
    ), key=lambda edge: (edge["type"], edge["source"], edge["target"]))
    edge_total = len(edges)
    edges = edges[:_EDGE_GATHER_LIMIT]
    truncated = truncated or node_total > MAX_GRAPH_NODES or edge_total > MAX_GRAPH_EDGES
    result = {"nodes": nodes, "edges": edges}
    if truncated:
        result["truncated"] = True
    return result
