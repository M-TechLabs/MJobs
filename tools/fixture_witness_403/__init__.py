"""Dormant #403 witness lifecycle source. Nothing here is armed or imported by a runner.

The module set is stdlib-only and performs no Docker, Redis, network or process
actions. Pins are pre-observed facts; the runner dependency pin is intentionally
PENDING so that every entry point fails closed until reviewed evidence is added.
"""
