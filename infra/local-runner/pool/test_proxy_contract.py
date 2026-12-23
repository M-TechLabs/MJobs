"""Synthetic proposal tests only; never create networks or make connections."""
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("pool_proxy_contract", Path(__file__).with_name("proxy_contract.py"))
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


class ProxyContractTests(unittest.TestCase):
    def test_exact_reference_is_held_and_not_per_job(self):
        result = proxy.validate(proxy.reference())
        self.assertEqual(result["status"], "REFERENCE_MATCH_LIVE_APPLY_HELD")
        self.assertFalse(result["per_job_lifecycle_compatible"])

    def test_no_mutable_tag_live_apply_or_fabricated_job_identity(self):
        for key, value in (("image_id", "proxy:latest"), ("live_apply", True),
                           ("scope", "per-job"), ("per_job_proxy_receipts", True),
                           ("container_name", "mjobs-proxy-job-123")):
            with self.subTest(key=key):
                proposal = proxy.reference()
                proposal[key] = value
                with self.assertRaises(ValueError):
                    proxy.validate(proposal)

    def test_runtime_weakening_and_mounts_are_rejected(self):
        for key, value in (("read_only", False), ("read_only", 1), ("user", "0:0"),
                           ("cap_drop", []), ("ports", [3128]),
                           ("volumes", ["/var/run/docker.sock"]), ("cpus", 4)):
            with self.subTest(key=key):
                proposal = proxy.reference()
                proposal["runtime"][key] = value
                with self.assertRaises(ValueError):
                    proxy.validate(proposal)

    def test_runner_egress_attachment_or_proxy_credentials_are_rejected(self):
        proposal = proxy.reference()
        proposal["runner_networks"].append("mjobs-main-integration-egress")
        with self.assertRaises(ValueError):
            proxy.validate(proposal)
        proposal = proxy.reference()
        proposal["runner_proxy_environment"]["PROXY_AUTHORIZATION"] = "fixture"
        with self.assertRaises(ValueError):
            proxy.validate(proposal)

    def test_overlapping_incumbent_network_is_not_adopted(self):
        for subnet in ("10.254.90.0/28", "10.254.90.16/28", "10.0.0.0/8"):
            with self.subTest(subnet=subnet), self.assertRaises(ValueError):
                proxy.validate(proxy.reference(), occupied_subnets=[subnet])
        proxy.validate(proxy.reference(), occupied_subnets=["172.31.0.0/16", "172.17.0.0/16"])

    def test_allowlist_or_source_widening_rejected(self):
        for key, value in (("source_cidrs", ["0.0.0.0/0"]), ("port", 80),
                           ("exact_domains", ["example.com"]), ("deny_raw_ip", False)):
            with self.subTest(key=key):
                proposal = proxy.reference()
                proposal["policy"][key] = value
                with self.assertRaises(ValueError):
                    proxy.validate(proposal)

    def test_reference_returns_independent_copy(self):
        proposal = proxy.reference()
        proposal["runtime"]["ports"].append(1)
        self.assertEqual(proxy.reference()["runtime"]["ports"], [])
