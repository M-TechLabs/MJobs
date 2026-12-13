"""Explicit capability declaration and ephemeral preview bridge for Dice."""

from __future__ import annotations

from typing import Any

from services.discovery.sources.contract import (
    CollectionStrategy,
    SourceCapabilities,
    SourceCapability,
)
from services.discovery.dice_preview import search_dice_jobs as _search_dice_jobs


DICE_CAPABILITIES = SourceCapabilities(
    CollectionStrategy.MANUAL,
    frozenset({SourceCapability.DISCOVERY}),
)


def capabilities() -> SourceCapabilities:
    """Return the deliberately narrow, manual-only Dice capability set."""
    return DICE_CAPABILITIES


def search_dice_jobs(
    keyword: str,
    location: str | None = None,
    *,
    transport: Any = None,
    timeout: float = 10.0,
) -> list[dict[str, str]]:
    """Run the existing bounded MCP preview without adding collection state."""
    return _search_dice_jobs(keyword, location, transport=transport, timeout=timeout)
