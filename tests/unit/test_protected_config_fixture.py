"""Deterministic audit of the protected-config private temp fixture."""
import importlib.util
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cli import protected_config_backup as backup
from tests.integration import protected_config_fixture as fixture
from tests.integration.protected_config_fixture import ProtectedConfigTemporaryDirectory

DEPENDENCIES = all(importlib.util.find_spec(name) is not None for name in ("sqlalchemy", "alembic"))


def _minimal_env(**values: str) -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() in ("SYSTEMROOT", "WINDIR", "PATH", "PATHEXT")}
    environment.update(values)
    return environment


def _acl_snapshot(path: Path):
    if os.name != "nt":
        info = path.stat()
        return info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)
    script = r'''$ErrorActionPreference='Stop';
$a=Get-Acl -LiteralPath $env:MJOBS_AUDIT_ACL_PATH;
[Convert]::ToBase64String($a.GetSecurityDescriptorBinaryForm())'''
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env=_minimal_env(MJOBS_AUDIT_ACL_PATH=str(path)),
        check=True, capture_output=True, timeout=30,
    )
    return result.stdout.decode("ascii").strip()


def _make_untrusted_ancestor(path: Path) -> None:
    if os.name != "nt":
        path.chmod(0o777)
        return
    script = r'''$ErrorActionPreference='Stop';
$p=$env:MJOBS_AUDIT_BASE;
$a=[IO.Directory]::GetAccessControl($p,[Security.AccessControl.AccessControlSections]::Access);
$sid=[Security.Principal.SecurityIdentifier]::new('S-1-1-0');
$rule=[Security.AccessControl.FileSystemAccessRule]::new($sid,'Modify','Allow');
$a.AddAccessRule($rule);
[IO.Directory]::SetAccessControl($p,$a)'''
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env=_minimal_env(MJOBS_AUDIT_BASE=str(path)),
        check=True, capture_output=True, timeout=30,
    )


@unittest.skipUnless(DEPENDENCIES, "Protected-config fixture audit requires SQLAlchemy and Alembic")
class ProtectedConfigFixtureAuditTests(unittest.TestCase):
    def test_fixture_root_passes_real_checks_without_altering_candidate_ancestors(self):
        from cli.migration_precondition import require_private_parent
        from services.documents.private_storage import require_private_directory

        candidates = [base for base in fixture.private_temp_candidates()
                      if base.is_dir() and not base.is_symlink()]
        ancestors_before = {base: _acl_snapshot(base) for base in candidates}
        temporary = ProtectedConfigTemporaryDirectory(prefix="mjobs-protected-config-audit-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)

        require_private_parent(root)
        require_private_directory(root)
        self.assertIn(root.parent, fixture.private_temp_candidates())
        for base in candidates:
            self.assertEqual(_acl_snapshot(base), ancestors_before[base])

        keys = root / "keys"
        keys.mkdir(mode=0o700)
        backup.generate_key(keys / "recovery.key")
        self.assertEqual(len((keys / "recovery.key").read_bytes()), 32)
        temporary.cleanup()
        self.assertFalse(root.exists())

    def test_fixture_fails_closed_and_cleans_probe_when_ancestor_is_untrusted(self):
        safe = ProtectedConfigTemporaryDirectory(prefix="mjobs-protected-config-audit-safe-")
        self.addCleanup(safe.cleanup)
        untrusted = Path(safe.name) / "untrusted-ancestor"
        untrusted.mkdir(mode=0o700)
        _make_untrusted_ancestor(untrusted)
        before = _acl_snapshot(untrusted)

        with patch.object(fixture, "private_temp_candidates", return_value=(untrusted,)), \
                self.assertRaisesRegex(
                    RuntimeError, "No secure private temporary subtree with trusted ancestors"):
                ProtectedConfigTemporaryDirectory(prefix="mjobs-protected-config-audit-reject-")
        self.assertEqual(list(untrusted.iterdir()), [])
        self.assertEqual(_acl_snapshot(untrusted), before)

    def test_candidate_order_prefers_temp_and_fails_without_any_candidate(self):
        candidates = fixture.private_temp_candidates()
        self.assertEqual(candidates[0], Path(tempfile.gettempdir()))
        if os.name == "nt":
            self.assertGreaterEqual(len(candidates), 2)
        with patch.object(fixture, "private_temp_candidates", return_value=()), \
                self.assertRaisesRegex(
                    RuntimeError, "No secure private temporary subtree with trusted ancestors"):
                ProtectedConfigTemporaryDirectory(prefix="mjobs-protected-config-audit-none-")


if __name__ == "__main__":
    unittest.main()
