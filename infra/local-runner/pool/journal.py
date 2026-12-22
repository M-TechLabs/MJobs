"""Exclusive, secret-free durable lease journal for future pool adapters.

An abandoned ownership directory or interrupted write blocks automatic recovery.
Only an external operator may reconcile it with exact remote resource receipts.
"""
import json
import math
import os
import re
from dataclasses import asdict
from pathlib import Path

from lifecycle import Held, Lease, SharedPair

PHASES = {"intent", "creating-network", "acquiring-shared", "releasing-shared", "creating-container", "registering", "starting",
          "running", "removing", "removed", "quarantined"}


def validate(record):
    if not isinstance(record, dict) or set(record) != set(Lease.__dataclass_fields__):
        raise Held("invalid journal schema")
    if (not isinstance(record["key"], str) or not re.fullmatch(r"[0-9a-f]{32}", record["key"])
            or record["phase"] not in PHASES
            or type(record["deadline"]) not in (int, float)
            or not math.isfinite(record["deadline"])
            or record["deadline"] <= 0
            or (record["result"] is not None and type(record["result"]) is not int)):
        raise Held("invalid journal record")
    for key in ("network_id", "container_id", "runner_id"):
        value = record[key]
        if value is not None and (not isinstance(value, str)
                                 or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)):
            raise Held("invalid journal identity")
    if record["shared_pair"] is not None:
        if (not isinstance(record["shared_pair"], dict)
                or set(record["shared_pair"]) != set(SharedPair.__dataclass_fields__)):
            raise Held("invalid shared ownership journal")
        SharedPair(**record["shared_pair"]).validate()
        receipt = record["job_receipt_sha256"]
        if ((receipt is not None and (not isinstance(receipt, str)
                                     or not re.fullmatch(r"[0-9a-f]{64}", receipt)))
                or (record["phase"] in {"removing", "releasing-shared", "removed"} and receipt is None)):
            raise Held("shared job attribution receipt missing")
    return Lease(**record)


def sync_directory(path):
    # Windows does not expose portable directory fsync. Each new record's file
    # data is flushed; leftover .pending is refused. Power-loss durability of
    # directory metadata on Windows remains an operator qualification gate.
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class Journal:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.owned = False
        self.quarantined = False

    def recover(self):
        if self.owned or self.quarantined:
            raise Held("journal already acquired")
        if any(part.is_symlink() for part in (self.path, *self.path.parents)):
            raise Held("journal links forbidden")
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            (self.path / "owner.lock").mkdir(mode=0o700)
        except FileExistsError:
            raise Held("journal owned or abandoned; external recovery required") from None
        records = []
        try:
            sync_directory(self.path)
            for path in self.path.iterdir():
                if path.name == "owner.lock":
                    continue
                if path.is_symlink() or not path.is_file() or not re.fullmatch(r"[0-9a-f]{32}\.json", path.name):
                    raise Held("unknown or interrupted journal entry")
                if path.stat().st_size > 8192:
                    raise Held("oversized journal entry")
                lease = validate(json.loads(path.read_text(encoding="utf-8")))
                if path.stem != lease.key:
                    raise Held("journal identity mismatch")
                records.append(lease)
        except (Held, OSError, ValueError, TypeError, KeyError):
            # Keep the lock as a visible quarantine marker after failed recovery.
            self.owned = False
            self.quarantined = True
            raise Held("journal recovery quarantined") from None
        self.owned = True
        return records

    def save(self, lease):
        if not self.owned:
            raise Held("exclusive journal ownership required")
        record = asdict(lease)
        validate(record)
        target = self.path / (lease.key + ".json")
        if target.is_symlink():
            raise Held("journal links forbidden")
        temporary = self.path / (lease.key + ".pending")
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(record, handle, sort_keys=True, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        sync_directory(self.path)

    def close(self):
        """Release only a clean, fully removed journal; preserve quarantine."""
        if not self.owned:
            return
        for path in self.path.iterdir():
            if path.name == "owner.lock":
                continue
            if (path.is_symlink() or not path.is_file() or path.suffix != ".json"
                    or validate(json.loads(path.read_text(encoding="utf-8"))).phase != "removed"):
                raise Held("unfinished journal remains locked")
        (self.path / "owner.lock").rmdir()
        sync_directory(self.path)
        self.owned = False
