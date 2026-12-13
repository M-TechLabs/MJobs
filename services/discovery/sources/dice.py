"""Explicit capability declaration and ephemeral preview bridge for Dice."""

from __future__ import annotations

from services.discovery.sources.contract import (
    CollectionStrategy,
    SourceCapabilities,
    SourceCapability,
)
from services.discovery.dice_preview import search_dice_jobs


DICE_CAPABILITIES = SourceCapabilities(
    CollectionStrategy.MANUAL,
    frozenset({SourceCapability.DISCOVERY}),
)


def capabilities() -> SourceCapabilities:
    """Return the deliberately narrow, manual-only Dice capability set."""
    return DICE_CAPABILITIES


__all__ = ["capabilities", "search_dice_jobs"]
