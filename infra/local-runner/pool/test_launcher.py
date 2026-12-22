"""Fixture verification; default suite never starts containers or registers runners."""
import json
import shutil
import tempfile
import unittest
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import launcher
from journal import Journal
from lifecycle import Held, Lease


class LauncherTests(unittest.TestCase):
    def test_exported_checkout_needs_no_local_git_objects(self):
        # An exported merged tree (or shallow clone) has all required evidence;
        # no source-worktree refs, Git object alternates or Docker are needed.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pool = root / "infra/local-runner/pool"
            shutil.copytree(launcher.POOL, pool, ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copytree(launcher.ROOT / "infra/local-runner/jit-runner",
                            root / "infra/local-runner/jit-runner")
            source = launcher.ROOT / "docs/evidence/2026-12-21-jit-runner-image-qualification/qualification.json"
            target = root / source.relative_to(launcher.ROOT)
            target.parent.mkdir(parents=True)
            shutil.copyfile(source, target)
            config = launcher.configuration(pool / "candidate.json")
            with patch.object(launcher.subprocess, "run", side_effect=AssertionError("no Git or Docker")):
                self.assertEqual(launcher.verify_binding(config, root=root, pool=pool)["activation"], "HOLD")

    def test_missing_evidence_refuses(self):
        original = Path.read_bytes
        for name in ("qualification.json", "proxy-qualification.json"):
            def missing(path, name=name):
                if path.name == name:
                    raise FileNotFoundError
                return original(path)
            with self.subTest(name=name), patch.object(Path, "read_bytes", missing), self.assertRaises(Held):
                launcher.plan()

    def test_proxy_receipt_qualification_fields_required(self):
        receipt = json.loads((launcher.POOL / "evidence/proxy-qualification.json").read_bytes())
        for key, value in (("status", "PASS"), ("scope", "per-job"), ("remaining_holds", []),
                           ("config_digest", "sha256:" + "0" * 64), ("binary_sha256", "0" * 64)):
            changed = deepcopy(receipt)
            target = changed["proxy_image"] if key in {"config_digest", "binary_sha256"} else changed
            target[key] = value
            with self.subTest(key=key), self.assertRaises(Held):
                launcher.verify_proxy_receipt(changed, launcher.IMAGE)

    def test_preflight_readback_failure_refuses(self):
        for result in ([], [{"Id": "wrong", "Config": {}}]):
            with (self.subTest(result=result), patch.object(launcher, "read_json", return_value=result),
                  self.assertRaises((Held, KeyError))):
                launcher.plan(readback=True)
        with (patch.object(launcher, "read_json", side_effect=RuntimeError("unavailable")),
              self.assertRaises(RuntimeError)):
            launcher.plan(readback=True)

    def test_current_evidence_and_absent_adapter_hold(self):
        report = launcher.plan()
        self.assertEqual(report["artifact_binding"], "MATCH")
        self.assertEqual(report["input_qualification"], "BLOCKED_DEPENDENCY")
        self.assertEqual(report["activation"], "HOLD")
        self.assertEqual(report["image_readback"], "NOT_RUN")

    def test_injected_qualification_is_not_activation(self):
        class Fixture:
            def verify(self, **kwargs):
                return {"status": "INPUTS_MATCH", "activation": "NOT_AUTHORIZED",
                        "current_main_sha": kwargs["current_main_sha"]}
        self.assertEqual(launcher.plan(qualification=Fixture(), current_main_sha="a" * 40)["activation"], "HOLD")

    def test_current_main_required_and_echo_must_match(self):
        class Fixture:
            def verify(self, **kwargs):
                return {"status": "INPUTS_MATCH", "activation": "NOT_AUTHORIZED",
                        "current_main_sha": "b" * 40}
        for value in (None, "bad", "a" * 40):
            with self.subTest(value=value), self.assertRaises(Held):
                launcher.plan(qualification=Fixture(), current_main_sha=value)

    def test_qualification_failure_does_not_read_docker(self):
        class Fixture:
            def verify(self, **kwargs):
                return {"status": "PASS", "activation": "ON"}
        with patch.object(launcher, "read_json") as read:
            with self.assertRaises(Held):
                launcher.plan(qualification=Fixture(), current_main_sha="a" * 40, readback=True)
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

    def test_quarantined_instance_cannot_save_or_release_lock(self):
        self.path.mkdir()
        target = self.path / ("a" * 32 + ".json")
        target.write_text("invalid")
        with self.assertRaises(Held):
            self.journal.recover()
        self.assertFalse(self.journal.owned)
        with self.assertRaises(Held):
            self.journal.save(self.lease)
        self.journal.close()
        self.assertTrue((self.path / "owner.lock").exists())
        self.assertEqual(target.read_text(), "invalid")
        with self.assertRaises(Held):
            self.journal.recover()

    def test_wrong_filename_quarantines(self):
        self.path.mkdir()
        (self.path / ("b" * 32 + ".json")).write_text(json.dumps(asdict(self.lease)))
        with self.assertRaises(Held):
            self.journal.recover()
        self.assertFalse(self.journal.owned)

    def test_symlink_entry_refused(self):
        self.path.mkdir()
        outside = Path(self.temp.name) / "outside.json"
        outside.write_text(json.dumps(asdict(self.lease)))
        link = self.path / (self.lease.key + ".json")
        try:
            link.symlink_to(outside)
        except OSError:
            self.skipTest("host does not permit symlink creation")
        with self.assertRaises(Held):
            self.journal.recover()
        self.assertFalse(self.journal.owned)
        self.assertEqual(json.loads(outside.read_text()), asdict(self.lease))

    def test_link_detection_quarantines_without_opening_entry(self):
        self.path.mkdir()
        target = self.path / (self.lease.key + ".json")
        target.write_text(json.dumps(asdict(self.lease)))
        original = Path.is_symlink
        def linked(path):
            return path == target or original(path)
        with patch.object(Path, "is_symlink", linked), self.assertRaises(Held):
            self.journal.recover()
        self.assertFalse(self.journal.owned)
        self.assertTrue(self.journal.quarantined)


if __name__ == "__main__":
    unittest.main()
