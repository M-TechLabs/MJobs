"""Qualified shared-pair proxy reference, not live-apply authority.

Artifact evidence: evidence/proxy-qualification.json, exact sanitized receipt
from 3e01c7013e6f8f6cefe2914120d4164353a84230. Operator topology/names/labels
are a separate design reference from the merged pool contract, not receipt facts.
This module validates/prints local proposals. It creates no Docker resources.
"""
import ipaddress
import json
from copy import deepcopy

IMAGE = "sha256:6bb2d7bd4c23c94b766555bdbec81a197fa1c0e936368ae288385c986d5908b3"
SHARED_DECISION = {
    "id": "dylan-2026-12-22T00:38Z",
    "owner": "pr1893-main-pair",
    "scope": "shared-workload-pair",
    "repository": "M-TechLabs/MJobs",
    "peer_access_accepted": True,
    "forks_hosted": True,
    "ephemeral_one_job": True,
    "approved_slots": 2,
    "daemon_reserve_cpus": 1.5,
    "shared_proxy_cpus": 0.5,
    "shared_proxy_memory_bytes": 268435456,
    "activation_authorized": False,
}
REFERENCE = {
    "scope": "shared-workload-pair",
    "live_apply": False,
    "standing_pool_decision": deepcopy(SHARED_DECISION),
    "source_sha": "e39331a111b43dd5dcf5d53ba44c9c5d1a62364e",
    "evidence_commit": "3e01c7013e6f8f6cefe2914120d4164353a84230",
    "reference_provenance": {
        "artifact_receipt": "infra/local-runner/pool/evidence/proxy-qualification.json",
        "receipt_backed_fields": ["image_id", "config_digest", "binary_sha256", "subnets",
                                  "policy.port", "policy.listen", "policy.max_connections",
                                  "policy.source_cidrs", "policy.domains_and_subdomains", "policy.exact_domains"],
        "operator_contract_source": "18089cf5defcfce72183eac507e7a886337784bb:infra/local-runner/pool/proxy_contract.py",
        "runtime_source": "6be59ce2af3b50dfc075ccbc170a990e26661ea4:infra/local-runner/jit-runner/README.md",
        "operator_fields": ["container_name", "owner_labels", "runner_network", "egress_network",
                            "runner_networks", "runner_proxy_environment", "runtime", "attribution",
                            "policy.default_deny", "policy.deny_raw_ip",
                            "policy.deny_private_reserved_destinations_before_dial",
                            "policy.strip_proxy_authorization_and_hop_headers"],
        "operator_status": "DYLAN_SHARED_PAIR_DECISION_ACCEPTED_ACTIVATION_HOLD",
    },
    "image_id": IMAGE,
    "config_digest": "sha256:3131379f4ce584c048fb80ee72a9e39545028b08c74dab7e498c23b7a0e28642",
    "binary_sha256": "d0691cf4f819d67893e9f66f644e1843a93c0e8e3d83ccdc03626328671c2dc9",
    "container_name": "mjobs-main-integration-proxy",
    "owner_labels": {"io.mjobs.zoomies.pilot": "pr1893-main-pair"},
    "runner_network": {
        "name": "mjobs-main-integration-runners", "driver": "bridge", "internal": True,
        "subnet": "10.254.90.0/28",
        "labels": {"io.mjobs.zoomies.main-integration": "runner-network"},
        "proxy_alias": "mjobs-main-integration-egress-proxy",
    },
    "egress_network": {
        "name": "mjobs-main-integration-egress", "driver": "bridge", "internal": False,
        "subnet": "10.254.90.16/28", "proxy_aliases": [], "attach_after_start": True,
    },
    "runner_networks": ["mjobs-main-integration-runners"],
    "proxy_environment": {},
    "runner_proxy_environment": {
        key: "http://mjobs-main-integration-egress-proxy:3128"
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
    },
    "runtime": {
        "user": "1002:1002", "entrypoint": ["/mjobs-egress-proxy"], "cmd": [],
        "read_only": True, "cap_drop": ["ALL"], "no_new_privileges": True,
        "cpus": 0.5, "memory_bytes": 268435456, "memory_swap_bytes": 268435456,
        "pids_limit": 256, "ports": [], "volumes": [], "host_mounts": [],
        "tmpfs_paths": ["/tmp", "/var/log/squid", "/var/spool/squid", "/run"],
    },
    "policy": {
        "port": 443, "listen": ":3128", "max_connections": 128,
        "source_cidrs": ["10.254.90.0/28"],
        "domains_and_subdomains": ["github.com", "githubusercontent.com", "blob.core.windows.net"],
        "exact_domains": ["registry.npmjs.org", "pypi.org", "files.pythonhosted.org"],
        "default_deny": True, "deny_raw_ip": True,
        "deny_private_reserved_destinations_before_dial": True,
        "strip_proxy_authorization_and_hop_headers": True,
    },
    "attribution": "shared operator label plus operator/GitHub/Zoomies runner-to-job receipts",
    "per_job_proxy_receipts": False,
}


def reference():
    """Return a proposal copy; mutation never changes the authoritative reference."""
    return deepcopy(REFERENCE)


def validate(proposal: dict, *, occupied_subnets=()) -> dict:
    """Require the exact qualified proposal and reject subnet overlap.

    Inputs are untrusted data. Matching this shape proves configuration parity,
    not operator approval, live image readback or network isolation at runtime.
    Do not feed it to the per-job lifecycle driver: that ownership model differs.
    """
    # JSON representation distinguishes false from 0 and true from 1, unlike
    # Python mapping equality; do not silently accept bool/int substitutions.
    if json.dumps(proposal, sort_keys=True, allow_nan=False) != json.dumps(REFERENCE, sort_keys=True):
        raise ValueError("proposal differs from the qualified shared-pair contract")
    targets = [ipaddress.ip_network(REFERENCE[key]["subnet"])
               for key in ("runner_network", "egress_network")]
    for value in ("172.31.0.0/16", "172.17.0.0/16", *occupied_subnets):
        subnet = ipaddress.ip_network(value, strict=True)
        if any(subnet.overlaps(target) for target in targets):
            raise ValueError("shared proxy subnet overlaps an occupied network")
    return {"status": "REFERENCE_MATCH_LIVE_APPLY_HELD", "scope": REFERENCE["scope"],
            "image_id": IMAGE, "per_job_lifecycle_compatible": False,
            "shared_pool_scope_approved": True, "activation_authorized": False,
            "attribution": REFERENCE["attribution"]}


if __name__ == "__main__":
    print(json.dumps({"reference": reference(), "validation": validate(reference())}, indent=2))
