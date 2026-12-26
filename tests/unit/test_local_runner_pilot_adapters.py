"""Recorded command fixtures for B1 adapter boundaries; never calls Docker or GitHub."""
from __future__ import annotations

import hashlib
import ctypes
import io
import json
import multiprocessing
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest

from tools.local_runner import pilot_adapters as adapters
from tools.local_runner import pilot_supervisor as pilot
from tools.local_runner.activation_receipts import ReceiptRefused


def _append_journal_batch(path, batch):
    journal = adapters.Journal(path)
    for item in range(15):
        journal.append({"event": "note", "generation": "a" * 32,
                        "batch": batch, "index": item})
    return batch


class InputCapture(io.BytesIO):
    def close(self):
        self.captured = self.getvalue()
        super().close()


class FakeProcess:
    def __init__(self, stdout=b"", stderr=b"", returncode=0):
        self.stdin = InputCapture()
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode = returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


class FakeWinFunction:
    def __init__(self, callback):
        self.callback = callback
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self.callback(*args)


class DescendantHeldPipe:
    """Fake pipe stays open after its direct child exits until the descendant is killed."""
    def __init__(self):
        self.closed = threading.Event()

    def read(self, size=-1):
        self.closed.wait(timeout=10)
        return b""

    def close(self):
        self.closed.set()


class PipeHoldingProcess(FakeProcess):
    def __init__(self):
        super().__init__()
        self.stdout = DescendantHeldPipe()
        self.tree_killed = False

    def kill(self):
        self.tree_killed = True
        self.stdout.close()
        self.returncode = -9


def test_docker_inspect_is_exact_id_and_parses_recorded_fixture():
    ident = "a" * 64
    calls = []

    def popen(argv, **kwargs):
        calls.append(argv)
        return FakeProcess(json.dumps([{"Id": ident, "State": {"Running": False,
                                    "ExitCode": 0, "OOMKilled": False}}]).encode())

    docker = adapters.Docker(popen=popen)
    assert docker.container_state(ident) == {"Id": ident, "Running": False,
                                               "ExitCode": 0, "OOMKilled": False}
    assert calls == [["docker", "inspect", "--type", "container", ident]]
    with pytest.raises(ReceiptRefused):
        docker.inspect_container("short")


def test_sealed_adapter_paths_and_environment_are_explicit(tmp_path):
    ident = "b" * 64
    calls = []
    env = {"PATH": r"C:\Windows\System32;C:\Program Files\Docker\bin",
           "SYSTEMROOT": r"C:\Windows", "DOCKER_CONFIG": r"C:\ProgramData\MJobs\B1Pilot\sealed\docker-config"}

    def popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return FakeProcess(json.dumps([{"Id": ident, "State": {"Running": False,
                                    "ExitCode": 0, "OOMKilled": False}}]).encode())

    docker = adapters.Docker(popen=popen, executable=r"C:\Program Files\Docker\Docker\resources\bin\docker.exe",
                             env=env)
    docker.container_state(ident)
    assert calls[0][0][0] == r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"
    assert calls[0][1]["env"] == env


def test_docker_create_reconciliation_filters_exact_name_and_labels():
    ident = hashlib.sha256(b"reconciled-container").hexdigest()
    labels = {"io.mjobs.b1-db-pilot": "a" * 32, "io.mjobs.b1-role": "listener"}
    calls = []

    def popen(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "ps":
            return FakeProcess((ident + "\n").encode())
        row = {"Id": ident, "Name": "/b1-pilot-a-0", "Config": {"Labels": labels}}
        return FakeProcess(json.dumps([row]).encode())

    docker = adapters.Docker(popen=popen)
    assert docker.find_container_candidates(name="b1-pilot-a-0", labels=labels) == [ident]
    assert calls[0][:5] == ["docker", "ps", "-a", "-q", "--no-trunc"]
    assert "name=^/b1-pilot-a-0$" in calls[0]
    assert all(f"label={key}={value}" in calls[0] for key, value in labels.items())
    assert calls[1] == ["docker", "inspect", "--type", "container", ident]


def test_github_fixture_uses_fixed_host_and_redacts_mutation_result(tmp_path, monkeypatch):
    calls = []
    auth = tmp_path / "pinned-gh-auth"
    auth.mkdir()
    monkeypatch.setenv("GH_TOKEN", "never-inherit-this-fixture")
    monkeypatch.setenv("EXTRA_SECRET", "also-never-inherit")

    def popen(argv, **kwargs):
        process = FakeProcess(json.dumps({"runner": {"id": 41, "name": "pilot-one"},
                                         "encoded_jit_config": "c3ludGhldGljLWppdC1jb25maWc="}).encode())
        calls.append((argv, kwargs, process))
        return process

    client = adapters.GitHub(auth_config=auth, popen=popen)
    runner_id, secret = client.generate_jitconfig(name="pilot-one", runner_group_id=1,
                                                  labels=["self-hosted"])
    assert runner_id == 41
    assert repr(secret) == "Secret(<redacted>)"
    argv, kwargs, process = calls[0]
    assert argv[:5] == ["gh", "api", "--hostname", "github.com", "--method"]
    assert "--input" in argv
    expected = json.dumps({"name": "pilot-one", "runner_group_id": 1,
                           "labels": ["self-hosted"], "work_folder": "_work"},
                          separators=(",", ":")).encode()
    assert process.stdin.captured == expected
    assert b"c3ludGhldGljLWppdC1jb25maWc=" not in expected
    assert kwargs["env"] == {"GH_CONFIG_DIR": str(auth), "GH_PROMPT_DISABLED": "1",
                              "PATH": os.environ["PATH"], "SYSTEMROOT": os.environ["SYSTEMROOT"],
                              "WINDIR": os.environ["WINDIR"]}
    assert "never-inherit-this-fixture" not in repr(kwargs["env"])


def test_github_runner_reconciliation_reads_only_the_exact_name(tmp_path):
    auth = tmp_path / "gh"
    auth.mkdir()
    row = {"id": 41, "name": "pilot-run-0", "runner_group_id": 1,
           "labels": [{"name": "self-hosted"}]}
    calls = []

    def popen(argv, **kwargs):
        calls.append(argv)
        return FakeProcess(json.dumps({"total_count": 1, "runners": [row]}).encode())

    client = adapters.GitHub(auth_config=auth, popen=popen)
    assert client.runners_named("pilot-run-0") == [row]
    assert calls == [["gh", "api", "--hostname", "github.com", "--method", "GET",
                      "repos/M-TechLabs/MJobs/actions/runners?per_page=100&page=1"]]


def test_root_writer_sends_content_only_on_stdin_and_requires_exact_record_path():
    ident = hashlib.sha256(b"root-writer-id").hexdigest()
    seen = {}

    def popen(argv, **kwargs):
        process = FakeProcess()
        seen.update(argv=argv, kwargs=kwargs, process=process)
        return process

    writer = adapters.RootWriter(popen=popen)
    record = pilot.RootFile(ident, pilot.ADMISSION_PATH, b'{"fixture":true}')
    writer.create(record)
    assert seen["process"].stdin.captured == record.content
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
    docker = adapters.Docker(popen=lambda *a, **k: FakeProcess(b"saved-log"))
    assert docker.saved_log_sha256(ident) == hashlib.sha256(b"saved-log").hexdigest()


def test_docker_cleanup_readback_keeps_mismatched_presence_visible():
    ident = hashlib.sha256(b"container-cleanup-fixture").hexdigest()
    calls = []

    def popen(argv, **kwargs):
        calls.append(argv)
        body = ident.encode() if argv[1] == "ps" else b""
        return FakeProcess(body)

    docker = adapters.Docker(popen=popen)
    docker.remove_container(ident)
    assert docker.container_exists(ident) is True
    assert calls == [["docker", "rm", "-f", ident],
                     ["docker", "ps", "-a", "-q", "--no-trunc", "--filter", "id=" + ident]]


def test_gh_hostile_response_shapes_are_typed_and_do_not_echo_payload(tmp_path):
    auth = tmp_path / "gh"
    auth.mkdir()
    body = b'{"token":"sensitive-fixture-value"}'
    client = adapters.GitHub(auth_config=auth, popen=lambda *a, **k: FakeProcess(body))
    with pytest.raises(ReceiptRefused) as error:
        client.main_sha()
    assert "sensitive-fixture-value" not in str(error.value)

    page = {"total_count": 1, "runners": ["hostile-string-row"]}
    client = adapters.GitHub(auth_config=auth,
                             popen=lambda *a, **k: FakeProcess(json.dumps(page).encode()))
    with pytest.raises(ReceiptRefused, match="malformed"):
        client.fast_lane_runners()


def test_bounded_subprocess_reader_stops_retaining_overflow_and_sanitizes_start_error():
    with pytest.raises(ReceiptRefused, match="output exceeds bound") as error:
        adapters._bounded_process(["fake"], limit=8,
                                  popen=lambda *a, **k: FakeProcess(b"credential-fixture"))
    assert "credential-fixture" not in str(error.value)
    with pytest.raises(ReceiptRefused, match="unavailable") as error:
        adapters._bounded_process(["fake"], popen=lambda *a, **k: (_ for _ in ()).throw(
            OSError("raw secret fixture")))
    assert "raw secret fixture" not in str(error.value)


def test_descendant_holding_pipe_is_killed_and_reader_wait_is_bounded(monkeypatch):
    process = PipeHoldingProcess()
    tree_kills = []
    launch = {}

    def popen(argv, **kwargs):
        launch.update(kwargs)
        return process

    monkeypatch.setattr(adapters, "_terminate_tree",
                        lambda child: (tree_kills.append(child), child.kill()))
    started = time.monotonic()
    with pytest.raises(ReceiptRefused, match="pipe did not close"):
        adapters._bounded_process(["fake-child"], timeout=0.03,
                                  popen=popen)
    assert process.tree_killed is True
    assert tree_kills == [process]
    if os.name == "nt":
        assert launch["creationflags"] == subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        assert launch["start_new_session"] is True
    assert time.monotonic() - started < 1


def test_direct_process_timeout_uses_tree_termination_and_bounded_reap(monkeypatch):
    class TimedProcess(FakeProcess):
        def __init__(self):
            super().__init__()
            self.killed = False

        def wait(self, timeout=None):
            if not self.killed:
                raise subprocess.TimeoutExpired("fake", timeout)
            return -9

        def kill(self):
            self.killed = True
            super().kill()

    process = TimedProcess()
    monkeypatch.setattr(adapters, "_terminate_tree", lambda child: child.kill())
    with pytest.raises(ReceiptRefused, match="timed out"):
        adapters._bounded_process(["fake-child"], timeout=0.01,
                                  popen=lambda *a, **k: process)
    assert process.killed is True


@pytest.mark.skipif(os.name != "nt", reason="Windows event and Job Object contract")
def test_windows_failed_wait_exits_before_launching_command(monkeypatch):
    class FailedWaitApi:
        def __init__(self):
            self.closed = []
            self.WaitForSingleObject = FakeWinFunction(lambda *a: 0xFFFFFFFF)
            self.CloseHandle = FakeWinFunction(lambda handle: self.closed.append(handle) or 1)

    api = FailedWaitApi()
    launches = []
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: api)
    monkeypatch.setattr(sys, "argv", ["-c", '["must-not-run"]', "456"])
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: launches.append(a) or None)
    with pytest.raises(SystemExit) as error:
        exec(adapters._WINDOWS_BOOTSTRAP, {"__name__": "__main__"})
    assert error.value.code == 126
    assert launches == []
    assert api.closed == [456]


@pytest.mark.skipif(os.name != "nt", reason="Windows event and Job Object contract")
def test_windows_failed_job_assignment_never_runs_target(tmp_path):
    marker = tmp_path / "target-ran.txt"
    target = [sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('ran')",
              str(marker)]
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ}
    assign_calls = []

    def reject_assignment(*args):
        assign_calls.append(args)
        return 0

    with pytest.raises(ReceiptRefused, match="job assignment failed"):
        adapters._spawn_windows_job(target, env=env, assign_process=reject_assignment)
    assert len(assign_calls) == 1
    assert not marker.exists()


def _pid_stopped(pid):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if not handle:
                return True
            try:
                stopped = kernel32.WaitForSingleObject(handle, 0) == 0
            finally:
                kernel32.CloseHandle(handle)
            if stopped:
                return True
        else:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            proc_stat = Path(f"/proc/{pid}/stat")
            if proc_stat.exists() and proc_stat.read_text().split()[2] == "Z":
                return True
        time.sleep(0.05)
    return False


def test_real_python_child_and_grandchild_are_gone_after_direct_child_exits(tmp_path):
    pid_file = tmp_path / "local-processes.json"
    grandchild_code = "import time; time.sleep(60)"
    child_code = """import json,os,subprocess,sys
grandchild=subprocess.Popen([sys.executable,'-c',%r],stdout=sys.stdout.buffer,stderr=sys.stderr.buffer)
with open(sys.argv[1],'w',encoding='ascii') as stream:
 stream.write(json.dumps([os.getpid(),grandchild.pid]))
""" % grandchild_code
    command = [sys.executable, "-c", child_code, str(pid_file)]
    started = time.monotonic()
    with pytest.raises(ReceiptRefused, match="pipe did not close"):
        adapters._bounded_process(command, timeout=0.5)
    pids = json.loads(pid_file.read_text())
    try:
        assert len(pids) == 2
        assert all(_pid_stopped(pid) for pid in pids)
        assert time.monotonic() - started < 8
    finally:
        for pid in pids:
            if not _pid_stopped(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except (OSError, ProcessLookupError):
                    pass


def test_root_writer_uses_atomic_cleanup_program_and_sanitizes_failure():
    ident = hashlib.sha256(b"root-writer-failure").hexdigest()
    seen = {}

    def popen(argv, **kwargs):
        process = FakeProcess(b"", b"hostile credential fixture", returncode=1)
        seen.update(argv=argv, kwargs=kwargs, process=process)
        return process

    writer = adapters.RootWriter(popen=popen)
    record = pilot.RootFile(ident, pilot.ADMISSION_PATH, b"private-record-fixture")
    with pytest.raises(ReceiptRefused) as error:
        writer.create(record)
    script = seen["argv"][seen["argv"].index("-c") + 1]
    compile(script, "root-writer-fixture", "exec")
    assert "os.link(tmp,p,follow_symlinks=False)" in script
    assert "os.fsync(dfd)" in script and "os.unlink(tmp)" in script
    assert seen["process"].stdin.captured == record.content
    assert "private-record-fixture" not in " ".join(seen["argv"])
    assert "hostile credential fixture" not in str(error.value)


def test_journal_interprocess_writers_are_serialized_and_complete(tmp_path):
    journal = adapters.Journal(tmp_path / "concurrent.jsonl")
    with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context("spawn")) as pool:
        assert list(pool.map(_append_journal_batch, [str(journal.path)] * 4, range(4))) == list(range(4))
    rows = [json.loads(line) for line in journal.path.read_text().splitlines()]
    assert len(rows) == 60
    assert {(row["batch"], row["index"]) for row in rows} == {
        (batch, index) for batch in range(4) for index in range(15)}


def test_journal_partial_write_rolls_back_and_removes_initial_temp(tmp_path, monkeypatch):
    path = tmp_path / "partial.jsonl"
    journal = adapters.Journal(path)
    original_write = os.write
    calls = {"count": 0}

    def fail_during_new_journal(fd, data):
        calls["count"] += 1
        if calls["count"] == 2:
            return original_write(fd, bytes(data[:2]))
        if calls["count"] == 3:
            raise OSError("credential-fixture")
        return original_write(fd, data)

    monkeypatch.setattr(adapters.os, "write", fail_during_new_journal)
    with pytest.raises(ReceiptRefused) as error:
        journal.append({"event": "opened", "generation": "b" * 32, "padding": "x" * 100})
    assert "credential-fixture" not in str(error.value)
    assert not path.exists()
    assert list(tmp_path.glob(".b1-journal-*")) == []


def test_journal_rejects_symlink_path(tmp_path, monkeypatch):
    target = tmp_path / "target.jsonl"
    link = tmp_path / "linked.jsonl"
    target.write_text("")
    original_is_symlink = type(link).is_symlink
    monkeypatch.setattr(type(link), "is_symlink",
                        lambda path: True if path == link else original_is_symlink(path))
    with pytest.raises(ReceiptRefused):
        adapters.Journal(link)
