"""Resolve captured job identities to their current canonical membership."""
from sqlalchemy import select

from packages.persistence import models as m


def canonical_job_ids(connection, captured_ids):
    """Map merged IDs directly to their live survivor."""
    aliases = m.canonical_job_aliases
    return dict(connection.execute(select(aliases.c.id, aliases.c.canonical_job_id)
                                   .where(aliases.c.id.in_(captured_ids))).all())


def historical_job_ids(canonical_job_id):
    aliases = m.canonical_job_aliases
    return select(aliases.c.id).where(aliases.c.canonical_job_id == canonical_job_id)
