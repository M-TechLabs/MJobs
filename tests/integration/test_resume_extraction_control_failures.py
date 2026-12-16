"""Stopped resume extraction must not publish suggestions after a recovered check."""
from contextlib import ExitStack
import logging
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from apps.api.main import create_app
from fixtures.resume_scans import scanned_resume
from packages.persistence.store import Store
from services.career_profile import extraction, ocr
from services.career_profile.durable_extraction import queue_extraction
from services.documents.uploads import save_resume
from tests.integration.test_spine import PROFILE
from workers import tasks
from workers.operations import (
    OperationCancelled, OperationControlUnavailable, OperationTimedOut,
)


@pytest.mark.parametrize("cleanup_failure", [False, True], ids=["normal-cleanup", "cleanup-error"])
@pytest.mark.parametrize("stage,error_type,expected_state,expected_error", [
    ("ocr", OperationCancelled, "CANCELLED", "CANCEL_REQUESTED"),
    ("ocr", OperationTimedOut, "DEAD_LETTERED", "OPERATION_TIMEOUT"),
    ("ocr", OperationControlUnavailable, "BLOCKED", "OPERATION_CONTROL_UNAVAILABLE"),
    ("pdf", OperationTimedOut, "DEAD_LETTERED", "OPERATION_TIMEOUT"),
])
def test_failed_control_is_durable_without_results_and_new_intent_can_recover(
        tmp_path, monkeypatch, caplog, stage, error_type, expected_state, expected_error,
        cleanup_failure):
    database_url = f"sqlite:///{(tmp_path / 'control.db').as_posix()}"
    store = Store(database_url)
    children = []
    real_popen = subprocess.Popen
    real_check = tasks.check_cancelled
    injected = []
    cleanup_errors = []
    real_parser = extraction._run_parser_process
    real_unlink = Path.unlink
    failure = (error_type() if error_type is OperationControlUnavailable
               else error_type("SYNTHETIC_PRIVATE_CONTROL_DETAIL"))

    def launch(_command, **kwargs):
        child = real_popen(
            [sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        children.append(child)
        return child

    def fail_one_check(*args, **kwargs):
        real_check(*args, **kwargs)
        if children and not injected:
            injected.append(True)
            raise failure

    def fail_parser_cleanup(*args, **kwargs):
        try:
            return real_parser(*args, **kwargs)
        finally:
            if injected:
                cleanup_errors.append(True)
                raise PermissionError("SYNTHETIC_PRIVATE_CLEANUP_DETAIL")

    def fail_png_cleanup(path, *args, **kwargs):
        if (injected and path.name.startswith("page-") and path.suffix == ".png"
                and path.parent.name.startswith("mjobs-resume-ocr-")):
            cleanup_errors.append(True)
            raise PermissionError("SYNTHETIC_PRIVATE_CLEANUP_DETAIL")
        return real_unlink(path, *args, **kwargs)

    try:
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        profile_id = "control-" + uuid4().hex[:12]
        store.save_profile(dict(PROFILE, id=profile_id, email="control@example.invalid"))
        before = store.profile(profile_id)
        data = scanned_resume(mixed=True)
        resume = save_resume(
            store, tmp_path, profile_id, "synthetic.pdf", "application/pdf", data)
        intent = "control-intent-" + uuid4().hex
        operation_id = queue_extraction(store, profile_id, resume, intent)["operation_id"]
        monkeypatch.setenv("MJOBS_DATABASE_URL", database_url)
        monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("MJOBS_OPERATION_MODE", "PERSONAL")
        with ExitStack() as stack:
            stack.enter_context(patch.object(tasks, "check_cancelled", side_effect=fail_one_check))
            stack.enter_context(patch.object(subprocess, "Popen", side_effect=launch))
            if stage == "ocr":
                stack.enter_context(patch.object(
                    extraction, "_run_native_parser",
                    return_value=(["Native text", ""], [], [2])))
                stack.enter_context(patch.object(ocr, "RESOURCE_LIMITS_AVAILABLE", True))
                stack.enter_context(patch.object(
                    ocr.shutil, "which", side_effect=lambda name: "/synthetic/" + name))
            if cleanup_failure:
                if stage == "ocr":
                    stack.enter_context(patch.object(Path, "unlink", fail_png_cleanup))
                else:
                    stack.enter_context(patch.object(
                        extraction, "_run_parser_process", side_effect=fail_parser_cleanup))
            with caplog.at_level(logging.INFO, logger="mjobs.operations"):
                result = tasks.execute_operation(operation_id)
        assert injected == [True]
        assert cleanup_errors == ([True] if cleanup_failure else [])
        assert len(children) == 1
        assert children[0].poll() is not None, "owned child was not reaped"
        reopened = Store(database_url)
        try:
            with TestClient(create_app(
                    reopened, "http://127.0.0.1:1", tmp_path,
                    operation_mode="PERSONAL")) as client:
                endpoint = f"/profiles/{profile_id}/resumes/{resume['id']}/extract/queued"
                response = client.get(f"{endpoint}/{operation_id}")
                assert response.status_code == 200, response.text
                readback = response.json()
                assert result["status"] == expected_state
                assert readback["state"] == expected_state
                assert readback["error"] == expected_error
                assert "result" not in readback
                assert reopened.count("resume_extraction_results") == 0
                assert reopened.profile(profile_id) == before
                assert (tmp_path / "uploads" / f"{resume['id']}.pdf").read_bytes() == data
                replay = queue_extraction(reopened, profile_id, resume, intent)
                assert replay["operation_id"] == operation_id
                assert replay["state"] == expected_state

                # Recovery is a new explicit intent; the failed intent is immutable.
                recovered_id = queue_extraction(
                    reopened, profile_id, resume, "recovery-" + uuid4().hex)["operation_id"]
                with patch.object(extraction, "_run_native_parser",
                                  return_value=(["Skills\nPython"], [], [])):
                    assert tasks.execute_operation(recovered_id)["status"] == "COMPLETED"
                recovered = client.get(f"{endpoint}/{recovered_id}").json()
                assert recovered["state"] == "COMPLETED"
                assert recovered["result"]["facts"]
                assert reopened.count("resume_extraction_results") == 1
                assert client.get(f"{endpoint}/{operation_id}").json()["state"] == expected_state
                assert reopened.profile(profile_id) == before
        finally:
            reopened.engine.dispose()
        assert "SYNTHETIC_PRIVATE_CONTROL_DETAIL" not in caplog.text
        assert "SYNTHETIC_PRIVATE_CLEANUP_DETAIL" not in caplog.text
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
        store.engine.dispose()


@pytest.mark.parametrize("error_type,expected_state,expected_error", [
    (OperationCancelled, "CANCELLED", "CANCEL_REQUESTED"),
    (OperationTimedOut, "DEAD_LETTERED", "OPERATION_TIMEOUT"),
])
def test_txt_extraction_stops_during_contact_projection(
        tmp_path, monkeypatch, error_type, expected_state, expected_error):
    database_url = f"sqlite:///{(tmp_path / 'txt-control.db').as_posix()}"
    store = Store(database_url)
    data = ("Skills\n" + "".join(f"Fixture skill {index}\n" for index in range(900))).encode()
    profile_id = "txt-control-" + uuid4().hex[:12]
    intent = "txt-control-intent-" + uuid4().hex
    processed_tokens = 0
    injected = False
    real_contact_token = extraction._contact_token
    real_check = tasks.check_cancelled
    failure = error_type("SYNTHETIC_PRIVATE_CONTROL_DETAIL")

    def track_contact_line(token, *, in_header):
        nonlocal processed_tokens
        processed_tokens += 1
        return real_contact_token(token, in_header=in_header)

    def stop_after_contact_starts(*args, **kwargs):
        nonlocal injected
        real_check(*args, **kwargs)
        if processed_tokens and not injected:
            injected = True
            raise failure

    try:
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        store.save_profile(dict(PROFILE, id=profile_id, email="txt-control@example.invalid"))
        before = store.profile(profile_id)
        resume = save_resume(store, tmp_path, profile_id, "synthetic.txt", "text/plain", data)
        operation_id = queue_extraction(store, profile_id, resume, intent)["operation_id"]
        monkeypatch.setenv("MJOBS_DATABASE_URL", database_url)
        monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("MJOBS_OPERATION_MODE", "PERSONAL")
        with monkeypatch.context() as stopped:
            stopped.setattr(extraction, "_contact_token", track_contact_line)
            stopped.setattr(tasks, "check_cancelled", stop_after_contact_starts)
            result = tasks.execute_operation(operation_id)

        assert result["status"] == expected_state
        assert injected
        assert 0 < processed_tokens < len(data.splitlines())
        reopened = Store(database_url)
        try:
            with TestClient(create_app(
                    reopened, "http://127.0.0.1:1", tmp_path,
                    operation_mode="PERSONAL")) as client:
                endpoint = f"/profiles/{profile_id}/resumes/{resume['id']}/extract/queued"
                response = client.get(f"{endpoint}/{operation_id}")
                assert response.status_code == 200
                readback = response.json()
                assert readback["state"] == expected_state
                assert readback["error"] == expected_error
                assert "result" not in readback
                assert reopened.count("resume_extraction_results") == 0
                assert reopened.profile(profile_id) == before
                assert (tmp_path / "uploads" / f"{resume['id']}.txt").read_bytes() == data
                assert queue_extraction(reopened, profile_id, resume, intent)["state"] == expected_state

                new_intent = "txt-recovery-" + uuid4().hex
                recovered_id = queue_extraction(reopened, profile_id, resume, new_intent)["operation_id"]
                assert tasks.execute_operation(recovered_id)["status"] == "COMPLETED"
                assert client.get(f"{endpoint}/{recovered_id}").json()["result"]["facts"]
                assert reopened.count("resume_extraction_results") == 1
                assert reopened.profile(profile_id) == before
        finally:
            reopened.engine.dispose()
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("stage", ["pdf", "ocr"])
@pytest.mark.parametrize("cleanup_mode", ["kill-refused", "wait-times-out", "reaped"],
                         ids=["kill-refused", "wait-times-out", "proven-reap"])
@pytest.mark.parametrize("error_type,expected_state,expected_error", [
    (OperationTimedOut, "DEAD_LETTERED", "OPERATION_TIMEOUT"),
    (OperationCancelled, "CANCELLED", "CANCEL_REQUESTED"),
])
def test_termination_refusal_preserves_control_without_durable_result(
        tmp_path, monkeypatch, caplog, stage, cleanup_mode, error_type,
        expected_state, expected_error):
    class Pipe:
        def read(self, _size):
            return b''
        def write(self, _data):
            return None
        def close(self):
            return None

    class RefusingChild:
        def __init__(self):
            self.stdin = Pipe()
            self.stdout = Pipe()
            self.started = False
            self.wait_timeouts = []
            self.kill_calls = 0

        def poll(self):
            return None

        def kill(self):
            self.kill_calls += 1
            if cleanup_mode == "kill-refused":
                raise PermissionError("SYNTHETIC_PRIVATE_CLEANUP_DETAIL")

        def wait(self, timeout=None):
            self.wait_timeouts.append(timeout)
            if cleanup_mode == "wait-times-out":
                raise subprocess.TimeoutExpired("synthetic-owned-child", timeout)
            return 0

    database_url = f"sqlite:///{(tmp_path / 'termination-refusal.db').as_posix()}"
    store = Store(database_url)
    child = RefusingChild()
    injected = []
    failure = error_type("SYNTHETIC_PRIVATE_CONTROL_DETAIL")
    real_check = tasks.check_cancelled

    def launch_fake(*_args, **_kwargs):
        child.started = True
        return child

    def fail_after_launch(*args, **kwargs):
        real_check(*args, **kwargs)
        if child.started and not injected:
            injected.append(True)
            raise failure

    try:
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        profile_id = "termination-refusal-" + uuid4().hex[:12]
        store.save_profile(dict(PROFILE, id=profile_id, email="control@example.invalid"))
        before = store.profile(profile_id)
        data = scanned_resume(mixed=True)
        resume = save_resume(store, tmp_path, profile_id, "synthetic.pdf", "application/pdf", data)
        operation_id = queue_extraction(
            store, profile_id, resume, "termination-refusal-" + uuid4().hex)["operation_id"]
        monkeypatch.setenv("MJOBS_DATABASE_URL", database_url)
        monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("MJOBS_OPERATION_MODE", "PERSONAL")
        with ExitStack() as stack:
            stack.enter_context(patch.object(tasks, "check_cancelled", side_effect=fail_after_launch))
            stack.enter_context(patch.object(subprocess, "Popen", side_effect=launch_fake))
            if stage == "ocr":
                stack.enter_context(patch.object(
                    extraction, "_run_native_parser", return_value=(['Native text', ''], [], [2])))
                stack.enter_context(patch.object(ocr, "RESOURCE_LIMITS_AVAILABLE", True))
                stack.enter_context(patch.object(
                    ocr.shutil, "which", side_effect=lambda name: "/synthetic/" + name))
            with caplog.at_level(logging.INFO, logger="mjobs.operations"):
                result = tasks.execute_operation(operation_id)
        assert injected == [True]
        terminal_state = ("BLOCKED" if cleanup_mode == "wait-times-out" else expected_state)
        terminal_error = ("RESUME_EXTRACTION_CLEANUP_UNPROVED"
                          if cleanup_mode == "wait-times-out" else expected_error)
        assert result["status"] == terminal_state
        assert result["error_category"] == terminal_error
        assert result["failure"] == {"code": terminal_error, "category": None}
        assert child.kill_calls == 1
        assert child.wait_timeouts == ([] if cleanup_mode == "kill-refused"
                                       else [ocr.PROCESS_CLEANUP_TIMEOUT])
        reopened = Store(database_url)
        try:
            with TestClient(create_app(
                    reopened, "http://127.0.0.1:1", tmp_path,
                    operation_mode="PERSONAL")) as client:
                endpoint = f"/profiles/{profile_id}/resumes/{resume['id']}/extract/queued/{operation_id}"
                response = client.get(endpoint)
                assert response.status_code == 200, response.text
                readback = response.json()
                assert readback["state"] == terminal_state
                assert readback["error"] == terminal_error
                assert "result" not in readback
                assert reopened.count("resume_extraction_results") == 0
                assert reopened.profile(profile_id) == before
        finally:
            reopened.engine.dispose()
        if cleanup_mode == "wait-times-out":
            assert "RESUME_EXTRACTION_CLEANUP_UNPROVED" in caplog.text
        assert "SYNTHETIC_PRIVATE_CONTROL_DETAIL" not in caplog.text
        assert "SYNTHETIC_PRIVATE_CLEANUP_DETAIL" not in caplog.text
    finally:
        store.engine.dispose()
