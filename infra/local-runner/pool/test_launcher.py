"""Fixture verification; default suite never starts containers or registers runners."""
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import launcher
from journal import Journal
from lifecycle import Held, Lease


class LauncherTests(unittest.TestCase):
    def test_current_evidence_and_absent_adapter_hold(self):
        report = launcher.plan()
        self.assertEqual(report["artifact_binding"], "MATCH")
        self.assertEqual(report["input_qualification"], "BLOCKED_DEPENDENCY")
        self.assertEqual(report["activation"], "HOLD")
        self.assertEqual(report["image_readback"], "NOT_RUN")

    def test_injected_qualification_is_not_activation(self):
        class Fixture:
            def verify(self, **kwargs):
                return {"status": "INPUTS_MATCH", "activation": "NOT_AUTHORIZED"}
        self.assertEqual(launcher.plan(qualification=Fixture())["activation"], "HOLD")

    def test_qualification_failure_does_not_read_docker(self):
        class Fixture:
            def verify(self, **kwargs):
                return {"status": "PASS", "activation": "ON"}
        with patch.object(launcher, "read_json") as read:
            with self.assertRaises(Held):
                launcher.plan(qualification=Fixture(), readback=True)
            read.assert_not_called()

    def test_recipe_drift_refuses(self):
        original = Path.read_bytes
        def changed(path):
            raw = original(path)
            return raw + b"changed" if path.name == "jit_config.py" else raw
        with patch.object(Path, "read_bytes", changed), self.assertRaises(Held):
            launcher.plan()

    def test_binding_drift_refuses(self):
        config = launcher.configuration(launcher.POOL / "candidate.json")
        config["contract_sha256"] = "0" * 64
        with self.assertRaises(Held):
            launcher.verify_binding(config)

    def test_image_contract_rejects_mounts_ports_entrypoint_user_and_wrong_digest(self):
        baseline = {"Id": "sha256:" + "1" * 64, "Os": "linux", "Architecture": "amd64",
                    "Config": {"User": "1001:1001", "Entrypoint": ["entry"], "Cmd": None}}
        launcher.verify_image(baseline, image_id=baseline["Id"], user="1001:1001", entrypoint=["entry"])
        for key, value in (("Volumes", {"/data": {}}), ("ExposedPorts", {"80/tcp": {}}),
                           ("User", "0"), ("Entrypoint", ["other"]), ("Cmd", ["other"])):
            with self.subTest(key=key), self.assertRaises(Held):
                image = deepcopy(baseline)
                image["Config"][key] = value
                launcher.verify_image(image, image_id=baseline["Id"], user="1001:1001", entrypoint=["entry"])
        with self.assertRaises(Held):
            launcher.verify_image(baseline, image_id="sha256:" + "2" * 64, user="1001:1001", entrypoint=["entry"])

    def test_plan_has_exact_runtime_and_no_secret_transport(self):
        args = launcher.plan()["runner_create_plan_example"]
        for flag in ("--read-only", "--pull=never", "--log-driver=none", "--restart=no"):
            self.assertIn(flag, args)
        self.assertEqual(args.count("--tmpfs"), 3)
        self.assertNotIn("--volume", args)
        self.assertNotIn("--publish", args)
        self.assertFalse(any("ACTIONS_RUNNER_INPUT" in arg for arg in args))


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "journal"
        self.journal = Journal(self.path)
        self.lease = Lease("a" * 32, 1000)

    def test_persist_exclusive_owner_and_clean_reopen(self):
        self.assertEqual(self.journal.recover(), [])
        self.journal.save(self.lease)
        with self.assertRaises(Held):
            Journal(self.path).recover()
        with self.assertRaises(Held):
            self.journal.close()
        self.lease.phase = "removed"
        self.journal.save(self.lease)
        self.journal.close()
        other = Journal(self.path)
        self.assertEqual(other.recover(), [self.lease])
        other.close()

    def test_crash_lock_never_stolen(self):
        self.journal.recover()
        self.journal.save(self.lease)
        with self.assertRaises(Held):
            Journal(self.path).recover()

    def test_pending_file_and_corrupt_json_quarantine(self):
        for name, content in (("b" * 32 + ".pending", "{}"), ("b" * 32 + ".json", "bad")):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                path = Path(folder)
                (path / name).write_text(content)
                with self.assertRaises(Held):
                    Journal(path).recover()
                self.assertTrue((path / "owner.lock").exists())

    def test_save_requires_owner_and_rejects_nonfinite_deadline(self):
        with self.assertRaises(Held):
            self.journal.save(self.lease)
        self.journal.recover()
        self.lease.deadline = float("nan")
        with self.assertRaises(Held):
            self.journal.save(self.lease)

    def test_secret_field_and_wrong_filename_refused(self):
        self.path.mkdir()
        record = {"key": "a" * 32, "deadline": 1000, "phase": "intent", "network_id": None,
                  "container_id": None, "runner_id": None, "result": None, "jit": "private"}
        (self.path / ("a" * 32 + ".json")).write_text(json.dumps(record))
        with self.assertRaises(Held):
            self.journal.recover()


if __name__ == "__main__":
    unittest.main()
