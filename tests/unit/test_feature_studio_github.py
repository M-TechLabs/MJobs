"""Repository-scoped deployment and webhook safety."""
import hashlib
import hmac
import json
from pathlib import Path
import subprocess

import pytest

from tools.feature_studio import github_sync
from tools.feature_studio.github_sync import verify_webhook, rollout_preview, rollout_repo


def test_webhook_signature_and_rejection():
    body=b'{"action":"opened"}'
    secret=b"local-test-secret"
    signature="sha256="+hmac.new(secret,body,hashlib.sha256).hexdigest()
    assert verify_webhook(body,signature,secret)
    assert not verify_webhook(body+b"!",signature,secret)
    assert not verify_webhook(body,signature,b"")
    assert not verify_webhook(body,"sha1=deadbeef",secret)


def test_rollout_preview_excludes_archived_repos():
    report=rollout_preview([{"repository":"MulattoTech/MJobs","archived":False},
                            {"repository":"MulattoTech/Legacy","archived":True}])
    assert report["eligible_repositories"]==["MulattoTech/MJobs"]
    assert report["executed_rollout"]==0
    assert report["approval_required"]


def test_rollout_rejects_invalid_identity_before_git():
    with pytest.raises(ValueError,match="Invalid repository"):
        rollout_repo("../wrong",source=Path("never-read"))


@pytest.mark.parametrize("default_branch", [None, 7, "x" * 256])
def test_rollout_rejects_missing_non_string_or_long_default_branch_before_clone(
        tmp_path, monkeypatch, default_branch):
    source = tmp_path / "intake.yml"
    source.write_text("name: Feature Studio guided intake\n", encoding="utf-8")
    commands = []
    subprocess_calls = []

    def command(args, **_kwargs):
        commands.append(args)
        if args == ["gh", "api", "repos/MulattoTech/Example"]:
            return json.dumps({
                "archived": False, "permissions": {"push": True},
                "default_branch": default_branch,
            })
        raise AssertionError("unexpected command")

    def run(args, **kwargs):
        subprocess_calls.append(args)
        raise AssertionError("unexpected subprocess")

    writes = []
    monkeypatch.setattr(github_sync, "command", command)
    monkeypatch.setattr(github_sync.subprocess, "run", run)
    monkeypatch.setattr(Path, "write_text",
                        lambda *_args, **_kwargs: writes.append(True))

    with pytest.raises(ValueError, match="Invalid remote default branch"):
        rollout_repo("MulattoTech/Example", source=source)

    assert commands == [["gh", "api", "repos/MulattoTech/Example"]]
    assert subprocess_calls == []
    assert writes == []


def test_rollout_rejects_invalid_ref_shape_before_probe_clone_or_write(
        tmp_path, monkeypatch):
    source = tmp_path / "intake.yml"
    source.write_text("name: Feature Studio guided intake\n", encoding="utf-8")
    commands = []
    subprocess_calls = []

    def command(args, **_kwargs):
        commands.append(args)
        if args == ["gh", "api", "repos/MulattoTech/Example"]:
            return json.dumps({
                "archived": False, "permissions": {"push": True},
                "default_branch": "invalid branch",
            })
        raise AssertionError("unexpected command")

    def run(args, **kwargs):
        subprocess_calls.append(args)
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert args[:2] == ["git", "check-ref-format"]
        return subprocess.CompletedProcess(args, 1)

    writes = []
    monkeypatch.setattr(github_sync, "command", command)
    monkeypatch.setattr(github_sync.subprocess, "run", run)
    monkeypatch.setattr(Path, "write_text",
                        lambda *_args, **_kwargs: writes.append(True))

    with pytest.raises(ValueError, match="Invalid remote default branch"):
        rollout_repo("MulattoTech/Example", source=source)

    assert commands == [["gh", "api", "repos/MulattoTech/Example"]]
    assert subprocess_calls == [["git", "check-ref-format",
                                 "refs/heads/invalid branch"]]
    assert writes == []


def test_rollout_keeps_hierarchical_default_branch_as_one_base_operand(
        tmp_path, monkeypatch):
    source = tmp_path / "intake.yml"
    source.write_text("name: Feature Studio guided intake\n", encoding="utf-8")
    commands = []
    subprocess_calls = []

    def command(args, **_kwargs):
        commands.append(args)
        if args == ["gh", "api", "repos/MulattoTech/Example"]:
            return json.dumps({
                "archived": False, "permissions": {"push": True},
                "default_branch": "release/stable",
            })
        if args[:3] == ["gh", "pr", "create"]:
            return "https://github.example/pr/1"
        return ""

    def run(args, **kwargs):
        subprocess_calls.append(args)
        if args[:2] == ["git", "check-ref-format"]:
            return subprocess.CompletedProcess(args, 0)
        if args[:2] == ["gh", "api"]:
            return subprocess.CompletedProcess(args, 1, stderr="404 Not Found")
        raise AssertionError("unexpected subprocess")

    monkeypatch.setattr(github_sync, "command", command)
    monkeypatch.setattr(github_sync.subprocess, "run", run)

    result = rollout_repo("MulattoTech/Example", source=source)

    assert result["draft_pr"] == "https://github.example/pr/1"
    assert result["merged"] is False
    create_pr = next(args for args in commands if args[:3] == ["gh", "pr", "create"])
    assert "--base=release/stable" in create_pr
    assert "--base" not in create_pr
    assert subprocess_calls[0] == ["git", "check-ref-format",
                                   "refs/heads/release/stable"]
