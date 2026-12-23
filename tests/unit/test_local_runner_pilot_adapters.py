"""Recorded command fixtures for B1 adapter boundaries; never calls Docker or GitHub."""
from __future__ import annotations

import hashlib
import json

import pytest

from tools.local_runner import pilot_adapters as adapters
from tools.local_runner import pilot_supervisor as pilot
from tools.local_runner.activation_receipts import ReceiptRefused


class Result:
    def __init__(self, body=b"", code=0, err=b""):
        self.stdout, self.stderr, self.returncode = body, err, code


def test_docker_inspect_is_exact_id_and_parses_recorded_fixture():
    ident = "a" * 64
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return Result(json.dumps([{"Id": ident, "State": {"Running": False,
                       "ExitCode": 0, "OOMKilled": False}}]).encode())

    docker = adapters.Docker(run=run)
    assert docker.container_state(ident) == {"Id": ident, "Running": False,
                                               "ExitCode": 0, "OOMKilled": False}
    assert calls == [["docker", "inspect", "--type", "container", ident]]
    with pytest.raises(ReceiptRefused):
        docker.inspect_container("short")


def test_github_fixture_uses_fixed_host_and_redacts_mutation_result():
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return Result(json.dumps({"runner": {"id": 41, "name": "pilot-one"},
                                  "encoded_jit_config": "c3ludGhldGljLWppdC1jb25maWc="}).encode())

    client = adapters.GitHub(run=run)
    runner_id, secret = client.generate_jitconfig(name="pilot-one", runner_group_id=1,
                                                  labels=["self-hosted"])
    assert runner_id == 41
    assert repr(secret) == "Secret(<redacted>)"
    argv, kwargs = calls[0]
    assert argv[:5] == ["gh", "api", "--hostname", "github.com", "--method"]
    assert "--input" in argv
    assert kwargs["input"] == json.dumps({"name": "pilot-one", "runner_group_id": 1,
                                           "labels": ["self-hosted"], "work_folder": "_work"},
                                          separators=(",", ":")).encode()
    assert b"c3ludGhldGljLWppdC1jb25maWc=" not in kwargs["input"]


def test_root_writer_sends_content_only_on_stdin_and_requires_exact_record_path():
    ident = hashlib.sha256(b"root-writer-id").hexdigest()
    seen = {}

    def run(argv, **kwargs):
        seen.update(argv=argv, kwargs=kwargs)
        return Result()

    writer = adapters.RootWriter(run=run)
    record = pilot.RootFile(ident, pilot.ADMISSION_PATH, b'{"fixture":true}')
    writer.create(record)
    assert seen["kwargs"]["input"] == record.content
    assert record.content.decode() not in " ".join(seen["argv"])
    assert seen["argv"][seen["argv"].index("--user") + 1] == "0"
    with pytest.raises(ReceiptRefused):
        writer.create(pilot.RootFile(ident, "/tmp/arbitrary.json", b"bad"))


def test_journal_fsync_roundtrip_and_unresolved_state(tmp_path):
    journal = adapters.Journal(tmp_path / "pilot.jsonl")
    assert journal.unresolved() is False
    journal.append({"event": "opened", "generation": "c" * 32})
    assert journal.unresolved() is True
    journal.append({"event": "closed", "generation": "c" * 32})
    assert journal.unresolved() is False
    rows = [json.loads(line) for line in journal.path.read_text().splitlines()]
    assert [row["event"] for row in rows] == ["opened", "closed"]


def test_journal_corruption_fails_closed(tmp_path):
    path = tmp_path / "pilot.jsonl"
    path.write_bytes(b'{"event":"opened"}')
    with pytest.raises(ReceiptRefused):
        adapters.Journal(path).unresolved()


def test_docker_log_digest_uses_recorded_bytes():
    ident = hashlib.sha256(b"docker-log-id").hexdigest()
    docker = adapters.Docker(run=lambda *a, **k: Result(b"saved-log"))
    assert docker.saved_log_sha256(ident) == hashlib.sha256(b"saved-log").hexdigest()
