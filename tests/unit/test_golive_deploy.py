from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from tools.deploy.golive import (
    database_mode, deployment_gates, parse_icacls_acl, parse_psql_tuples,
    parse_redirect, require_data_safety, ensure_migrate_identity,
)


class GoLiveParserTests(unittest.TestCase):
    def test_icacls_requires_grant_line_not_header_substring(self):
        good = "C:\\private\\.env\nMULATTECHBOX\\Dylan:(F)\n"
        self.assertTrue(parse_icacls_acl(good, r"MULATTECHBOX\Dylan"))
        self.assertFalse(parse_icacls_acl("MULATTECHBOX\\Dylan (F)\n", r"MULATTECHBOX\Dylan"))
        self.assertFalse(parse_icacls_acl(good + "BUILTIN\\Users:(R)\n", r"MULATTECHBOX\Dylan"))

    def test_psql_ignores_command_tag_and_validates_tuple_shape(self):
        self.assertEqual(parse_psql_tuples("20261219mh01\n(1 row)\n", 1),
                         [["20261219mh01"]])
        with self.assertRaises(ValueError):
            parse_psql_tuples("1|2|3\n", 2)
        with self.assertRaises(ValueError):
            parse_psql_tuples("UPDATE 1\n", 1)

    def test_redirect_does_not_accept_non_access_or_followed_login(self):
        self.assertEqual(parse_redirect(302, {"Location": "https://team.cloudflareaccess.com/cdn-cgi/access/login/mjobs.example.com?kid=x"}), "access-302")
        for status, location in ((301, "https://team.cloudflareaccess.com/cdn-cgi/access/login/x"),
                                 (302, "https://attacker.example/login"),
                                 (302, "https://team.cloudflareaccess.com/cdn-cgi/access/login/x/extra")):
            with self.assertRaises(ValueError):
                parse_redirect(status, {"Location": location})


class GoLiveGateTests(unittest.TestCase):
    def test_exact_sha_gate_and_image_binding(self):
        deployment_gates({"CI / required": "success", "MJobs deployment candidate": "success"}, "a" * 40, "a" * 40)
        with self.assertRaises(ValueError):
            deployment_gates({"CI / required": "success"}, "a" * 40, "a" * 40)
        with self.assertRaises(ValueError):
            deployment_gates({"CI / required": "success", "MJobs deployment candidate": "success"}, "a" * 40, "b" * 40)

    def test_baseline_and_data_bearing_require_copy_proofs(self):
        baseline = {"alembic_version": 1, "workspace_identity": 1, "applications": 0}
        self.assertEqual(database_mode(baseline, baseline), "baseline")
        self.assertEqual(database_mode({**baseline, "applications": 3}, baseline), "data-bearing")
        with self.assertRaises(ValueError):
            require_data_safety("data-bearing", fresh_backup=True, restore_proof=True, lossy_rehearsal=False)
        require_data_safety("baseline", fresh_backup=False, restore_proof=False, lossy_rehearsal=False)

    def test_missing_migrate_container_is_created_stopped(self):
        with patch("tools.deploy.golive.compose") as compose:
            compose.return_value.stdout = "api\npostgres\n"
            self.assertTrue(ensure_migrate_identity("mjobs-golive-copy-test", Path("."), {}))
            self.assertEqual(compose.call_args.args[2:], ("up", "--no-start", "--no-deps", "migrate"))
        with patch("tools.deploy.golive.compose") as compose:
            compose.return_value.stdout = "api\nmigrate\npostgres\n"
            self.assertFalse(ensure_migrate_identity("mjobs-golive-copy-test", Path("."), {}))
            compose.assert_called_once()


if __name__ == "__main__":
    unittest.main()
