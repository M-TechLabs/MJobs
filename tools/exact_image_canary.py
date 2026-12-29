"""Planning-only API canary boundary. No Docker calls or guard entry point."""
from dataclasses import dataclass
import hashlib
import json
import re

from tools import dev_fixture_guard as guard


MODE = "exact-image"
HASH = re.compile(r"[0-9a-f]{64}\Z")
GIT_ID = re.compile(r"[0-9a-f]{40}\Z")
CPU_LIMITS = dict(zip(
    ("postgres", "redis", "migrate", "api", "mock", "worker", "scheduler",
     "source-worker", "company-discovery-worker", "ai-worker", "document-worker"),
    (0.35, 0.15, 0.30, 0.55, 0.20, 0.35, 0.20, 0.40, 0.40, 0.35, 0.40),
    strict=True,
))
SERVICE_FIELDS = {
    "command", "cpus", "depends_on", "entrypoint", "environment", "healthcheck",
    "image", "init", "labels", "logging", "mem_limit", "networks", "profiles",
    "pull_policy", "restart", "volumes",
}
RUNTIME_ENTRYPOINT = ("python", "-m", "cli.runtime_database")
WORKER = ("python", "-m", "workers.main")
WORKER_HEALTH = ("CMD", "python", "-m", "services.runtime_health", "worker")
RUNTIME_MOUNTS = {
    ("documents", "/data/documents", False),
    ("runtime-database", "/run/mjobs-database", True),
}
# Values are projected from the protected Compose contract. Image defaults
# remain in use for the reviewed PostgreSQL/Redis entrypoints and PostgreSQL command.
SERVICE_EXECUTION = {
    "postgres": (None, None, ("CMD-SHELL", "pg_isready -U mjobs -d mjobs"), {
        ("database", "/var/lib/postgresql/data", False),
        ("migration-backups", "/var/lib/mjobs-migration-backups", False),
    }),
    "redis": (None, ("redis-server", "--appendonly", "yes"), ("CMD", "redis-cli", "ping"),
              {("queue", "/data", False)}),
    "migrate": ((), ("python", "-m", "cli.provision_database"), None, {
        ("runtime-database", "/run/mjobs-database", False),
        ("migration-backups", "/var/lib/mjobs-migration-backups", False),
    }),
    "api": (RUNTIME_ENTRYPOINT,
            ("python", "-m", "uvicorn", "apps.api.main:create_from_env", "--factory",
             "--host", "0.0.0.0", "--port", "8000", "--no-access-log"),
            ("CMD", "python", "-c",
             "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=3)"),
            RUNTIME_MOUNTS),
    "mock": ((), ("python", "-m", "fixtures.mock_server"),
             ("CMD", "python", "-c",
              "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=3)"),
             {("mock-receipts", "/data", False)}),
    "worker": (RUNTIME_ENTRYPOINT, WORKER, WORKER_HEALTH, RUNTIME_MOUNTS),
    "scheduler": (RUNTIME_ENTRYPOINT, ("python", "-m", "services.discovery.scheduler"),
                  ("CMD", "python", "-m", "services.runtime_health", "scheduler"), RUNTIME_MOUNTS),
    "source-worker": (RUNTIME_ENTRYPOINT, WORKER, WORKER_HEALTH, RUNTIME_MOUNTS),
    "company-discovery-worker": (RUNTIME_ENTRYPOINT, ("python", "-m", "workers.company_discovery_worker"),
                                 WORKER_HEALTH, RUNTIME_MOUNTS),
    "ai-worker": (RUNTIME_ENTRYPOINT, WORKER, WORKER_HEALTH, RUNTIME_MOUNTS),
    "document-worker": (RUNTIME_ENTRYPOINT, WORKER, WORKER_HEALTH, RUNTIME_MOUNTS),
}
VERIFY = ("/usr/bin/env", "-i", "/usr/local/bin/python", "-E", "-s", "-B",
          "-m", "cli.mock_e2e", "--api", "http://127.0.0.1:8000")


def _document(payload, expected_digest):
    def unique_keys(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate canary document key")
        return result

    if not isinstance(payload, bytes) or hashlib.sha256(payload).hexdigest() != expected_digest:
        raise ValueError("Canary document digest mismatch")
    document = json.loads(payload, object_pairs_hook=unique_keys)
    if not isinstance(document, dict):
        raise ValueError("Expected a canary document object")
    return document


@dataclass(frozen=True)
class ApiCanaryPlan:
    project: str
    token: str
    expires: int
    endpoint: str
    engine_id: str
    app_image: str
    approval_digest: str
    config_digest: str

    @property
    def labels(self):
        return {
            guard.PROJECT_LABEL: self.project,
            guard.TOKEN_LABEL: self.token,
            guard.EXPIRY_LABEL: str(self.expires),
            guard.MODE_LABEL: MODE,
        }


def _reviewed_execution(name, service):
    entrypoint, command, health_test, approved_mounts = SERVICE_EXECUTION[name]
    for key, expected in (("entrypoint", entrypoint), ("command", command)):
        if service.get(key) != (None if expected is None else list(expected)):
            return False
    healthcheck = service.get("healthcheck")
    if health_test is None:
        if healthcheck is not None:
            return False
    elif (not isinstance(healthcheck, dict) or healthcheck.get("test") != list(health_test)
          or set(healthcheck) - {"test", "interval", "timeout", "retries", "start_period"}):
        return False
    volumes = service.get("volumes", [])
    if not isinstance(volumes, list) or len(volumes) != len(approved_mounts):
        return False
    mounts = set()
    for volume in volumes:
        if (not isinstance(volume, dict)
                or set(volume) - {"type", "source", "target", "read_only", "volume"}
                or volume.get("type") != "volume" or volume.get("volume", {}) != {}
                or type(volume.get("read_only", False)) is not bool):
            return False
        mount = (volume.get("source"), volume.get("target"), volume.get("read_only", False))
        if mount not in approved_mounts:
            return False
        mounts.add(mount)
    return mounts == approved_mounts


def model_admission(receipt_bytes, approved_digest, config_bytes, *,
                    source, engine, local_images, project, token, now, expires):
    """Check proposed bytes and scoped observations, without acquiring a lease."""
    receipt = _document(receipt_bytes, approved_digest)
    if (set(receipt) != {"source", "engine", "images", "config_sha256"} or receipt["source"] != source
            or receipt["engine"] != engine):
        raise ValueError("Canary source or engine does not match the approved receipt")
    if (set(source) != {"commit", "tree", "archive_sha256", "build_context_sha256"}
            or not GIT_ID.fullmatch(source["commit"]) or not GIT_ID.fullmatch(source["tree"])
            or not HASH.fullmatch(source["archive_sha256"])
            or not HASH.fullmatch(source["build_context_sha256"])
            or set(engine) != {"id", "context", "endpoint"} or not engine["id"]
            or not guard.DOCKER_CONTEXT_PATTERN.fullmatch(engine["context"])
            or guard.normalize_local_docker_endpoint(engine["endpoint"]) != engine["endpoint"]):
        raise ValueError("Invalid canary source or local engine identity")
    images = receipt["images"]
    if (images != local_images or set(images) != {"app", "postgres", "redis"}
            or len(set(images.values())) != 3
            or any(not guard.IMAGE_ID_PATTERN.fullmatch(value) for value in images.values())):
        raise ValueError("Local images do not match all approved immutable IDs")
    if (not guard.PATTERN.fullmatch(project) or not re.fullmatch(r"[0-9a-f]{32}", token)
            or type(now) is not int or type(expires) is not int or not 0 < expires - now <= 3600):
        raise ValueError("Invalid canary project or lease interval")
    plan = ApiCanaryPlan(project, token, expires, engine["endpoint"], engine["id"],
                         images["app"], approved_digest, receipt["config_sha256"])
    config = _document(config_bytes, plan.config_digest)
    if (set(config) != {"name", "services", "networks", "volumes"} or config["name"] != project
            or set(config["services"]) != guard.SERVICES or "$" in json.dumps(config)):
        raise ValueError("Unexpected canary project configuration")
    owned = {key: value for key, value in plan.labels.items() if key != guard.PROJECT_LABEL}
    if config["networks"] != {
        "private": {"name": f"{project}_private", "internal": True, "labels": owned},
    } or config["volumes"] != {
        name: {"name": f"{project}_{name}", "labels": owned} for name in guard.VOLUMES
    }:
        raise ValueError("Canary requires only owned private networks and volumes")
    for name, service in config["services"].items():
        app = name not in ("postgres", "redis")
        environment = service.get("environment", {})
        if (set(service) - SERVICE_FIELDS or service.get("image") != images["app" if app else name]
                or service.get("labels") != owned or service.get("restart") != "no"
                or service.get("pull_policy") != "never" or service.get("cpus") != CPU_LIMITS[name]
                or service.get("networks") != {"private": None}
                or not _reviewed_execution(name, service)
                or any(key.upper() in {"PATH", "ENV", "BASH_ENV"}
                       or key.upper().startswith(("PYTHON", "LD_")) for key in environment)
                or any(value and key.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}
                       for key, value in environment.items())
                or any(key in environment and environment[key] != value
                       for key, value in guard.RECOVERY_ENV_VALUES.items())
                or (app and any(environment.get(key) != value for key, value in {
                    "MJOBS_OPERATION_MODE": "FIXTURE", "MJOBS_COMPOSE_MOCK": "1",
                    "MJOBS_EXTERNAL_SUBMISSIONS_ENABLED": "0",
                    "MJOBS_MOCK_ORIGIN": "http://mock:8090",
                }.items()))):
            raise ValueError("Unsafe canary service configuration")
    return plan


def model_verifier(plan, api, network, *, receipt_bytes, approved_digest, config_bytes,
                   source, engine, local_images, now):
    """Return only the reviewed argv for a previously inspected API container."""
    approved = model_admission(
        receipt_bytes, approved_digest, config_bytes, source=source, engine=engine,
        local_images=local_images, project=plan.project, token=plan.token, now=now, expires=plan.expires,
    )
    if approved != plan:
        raise ValueError("Canary plan differs from the approved receipt and configuration")
    private = f"{approved.project}_private"
    if (not HASH.fullmatch(api.get("id", "")) or api.get("image") != approved.app_image
            or api.get("labels") != {**approved.labels, guard.SERVICE_LABEL: "api"}
            or api.get("published_ports") != {} or api.get("running") is not True
            or set(api.get("networks", {})) != {private}
            or not HASH.fullmatch(network.get("id", "")) or network.get("labels") != approved.labels
            or network.get("internal") is not True
            or api["networks"][private] != network["id"]):
        raise ValueError("Canary API ownership, image or network verification failed")
    return ("--host", approved.endpoint, "exec", "--workdir", "/app", api["id"], *VERIFY)


def model_teardown(plan, resources, *, engine_id, startup_settled):
    """Select a complete verified inventory for future teardown under the held lease."""
    if engine_id != plan.engine_id or startup_settled is not True:
        raise ValueError("Canary startup must settle on the admitted engine before teardown")
    selected = []
    roles = set()
    identities = set()
    for item in resources:
        kind, identity, labels = item["kind"], item["id"], item["labels"]
        if kind == "container":
            service = labels.get(guard.SERVICE_LABEL)
            role = service
            owned = (service in guard.SERVICES and HASH.fullmatch(identity)
                     and labels == {**plan.labels, guard.SERVICE_LABEL: service})
        elif kind == "network":
            role = "private"
            owned = (HASH.fullmatch(identity) and item.get("name") == f"{plan.project}_private"
                     and labels == plan.labels)
        elif kind == "volume":
            role = identity
            owned = identity in {f"{plan.project}_{name}" for name in guard.VOLUMES} and labels == plan.labels
        else:
            raise ValueError("Unknown canary resource kind")
        if not owned or (kind, role) in roles or (kind, identity) in identities:
            raise ValueError("Ambiguous or unowned canary resource")
        roles.add((kind, role))
        identities.add((kind, identity))
        selected.append((kind, identity))
    return tuple(selected)
