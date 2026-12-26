"""Stage 4 local Docker cache: Docker Hub mirror and read-only layer cache.

Run from the repository root on the runner host (outside any GitHub runner):

    python -m tools.dev.local_cache status
    python -m tools.dev.local_cache deploy
    python -m tools.dev.local_cache preload
    python -m tools.dev.local_cache publish-main

The module is intentionally free of credentials and never edits Docker Desktop
settings. No host port is published: the layer cache write door is the backend
registry on the private cache network only, and preload/publish use a temporary
trusted container attached to that network.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = ROOT / "ops" / "local-cache" / "compose.yml"
CONFIG_FILES = (
    "registry-mirror.yml",
    "registry-layer-cache.yml",
    "nginx-readonly.conf",
    "builder-daemon.json",
    "buildkitd.toml",
)
DEFAULT_ROOT = "E:/MJobs/local-cache"
DEFAULT_SIZE_GB = 60
DEFAULT_RUNNERS_NETWORK = "mjobs-main-integration-runners"
DEFAULT_SUBNET = "172.16.250.0/24"
DEFAULT_MIRROR_HOST = "mjobs-docker-mirror"
DEFAULT_LAYER_HOST = "mjobs-layer-cache"
CACHE_NETWORK = "mjobs-local-cache-internal"
WRITE_DOOR_HOST = "mjobs-layer-cache-backend:5000"
BUILDER_IMAGE = "docker:27-dind@sha256:aa3df78ecf320f5fafdce71c659f1629e96e9de0968305fe1de670e0ca9176ce"
BUILDKIT_IMAGE = "moby/buildkit:v0.20.1@sha256:c5137fdd77377ea102a2622714df55459fe42e5867ba180bda07291aa7952d9b"
DEVCONTAINER_DOCKERFILE = Path(".devcontainer") / "Dockerfile"
APPROVED_BASE_IMAGE_REGISTRY = "mcr.microsoft.com"
_LOCAL_HOST_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_DOCKER_NETWORK_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", re.ASCII)
_IMAGE_PATH_COMPONENT_PATTERN = re.compile(
    r"[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*",
    re.ASCII,
)
_IMAGE_TAG_PATTERN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", re.ASCII)
_IMAGE_DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
RUNNER_ENV_MARKERS = (
    "GITHUB_ACTIONS",
    "GITHUB_WORKFLOW",
    "RUNNER_NAME",
    "RUNNER_TEMP",
    "RUNNER_WORKSPACE",
    "RUNNER_TRACKING_ID",
    "ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE",
    "MJOBS_LOCAL_RUNNER",
)


def _positive_int(env: dict[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw, 10)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer, got {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {raw!r}")
    return value


def _validate_local_host(value: str, name: str) -> str:
    """Validate an internal single-label Docker host without URL components."""
    if not value:
        raise ValueError(f"{name} must be a non-empty local host name")
    if not value.isascii() or any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in value
    ):
        raise ValueError(f"{name} must be a local host name without spaces or control characters")
    try:
        parsed = urlsplit(f"http://{value}")
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{name} must be a local host name without URL components") from exc
    if (
        parsed.scheme != "http"
        or parsed.netloc != value
        or hostname is None
        or hostname != value.lower()
        or port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or not _LOCAL_HOST_PATTERN.fullmatch(hostname)
    ):
        raise ValueError(
            f"{name} must be a single local host name without scheme, port, path, "
            "query or fragment"
        )
    return hostname


def _validate_network_name(value: str, name: str) -> str:
    if not value or not _DOCKER_NETWORK_PATTERN.fullmatch(value):
        raise ValueError(
            f"{name} must be a non-empty Docker network name without spaces, "
            "slashes or URL components"
        )
    return value


def _validate_devcontainer_base_image(image: str) -> str:
    """Parse a Docker image reference and require the approved MCR registry."""
    if (
        not image
        or not image.isascii()
        or any(
            ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in "\\?#"
            for ch in image
        )
    ):
        raise ValueError("image reference contains unsupported characters")
    try:
        parsed = urlsplit(f"https://{image}")
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValueError("image reference is not a valid URL-like reference") from exc
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.query
        or parsed.fragment
        or hostname != APPROVED_BASE_IMAGE_REGISTRY
        or parsed.netloc.lower() != APPROVED_BASE_IMAGE_REGISTRY
        or not parsed.path.startswith("/")
    ):
        raise ValueError("image reference does not target an approved registry")
    reference = parsed.path[1:]
    name_part, at, digest = reference.partition("@")
    if at and ("@" in digest or not _IMAGE_DIGEST_PATTERN.fullmatch(digest)):
        raise ValueError("image reference has an invalid digest")
    last_slash = name_part.rfind("/")
    colon = name_part.rfind(":")
    tag = ""
    if colon > last_slash:
        name_part, tag = name_part[:colon], name_part[colon + 1 :]
        if not _IMAGE_TAG_PATTERN.fullmatch(tag):
            raise ValueError("image reference has an invalid tag")
    components = name_part.split("/")
    if not name_part or any(
        not _IMAGE_PATH_COMPONENT_PATTERN.fullmatch(component) for component in components
    ):
        raise ValueError("image reference has an invalid repository path")
    normalized = f"{APPROVED_BASE_IMAGE_REGISTRY}/{name_part}"
    if tag:
        normalized = f"{normalized}:{tag}"
    if at:
        normalized = f"{normalized}@{digest}"
    return normalized


@dataclass(frozen=True)
class Settings:
    root: Path
    total_size_gb: int
    mirror_size_gb: int
    layers_size_gb: int
    runners_network: str
    subnet: str
    mirror_host: str
    layer_host: str

    @property
    def mirror_dir(self) -> Path:
        return self.root / "mirror"

    @property
    def layers_dir(self) -> Path:
        return self.root / "layers"

    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def mirror_address(self) -> str:
        return f"http://{self.mirror_host}:5000"

    @property
    def layer_cache_read_address(self) -> str:
        return f"http://{self.layer_host}:5000"

    @property
    def layer_cache_write_address(self) -> str:
        return f"http://{WRITE_DOOR_HOST}"


def load_settings(env: dict[str, str] | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    root_raw = env.get("MJOBS_CACHE_ROOT", DEFAULT_ROOT).strip()
    if not root_raw:
        raise ValueError("MJOBS_CACHE_ROOT must not be empty")
    total = _positive_int(env, "MJOBS_CACHE_SIZE_GB", DEFAULT_SIZE_GB)
    if env.get("MJOBS_CACHE_MIRROR_SIZE_GB"):
        mirror = _positive_int(env, "MJOBS_CACHE_MIRROR_SIZE_GB", total // 2)
    else:
        mirror = total // 2
    if env.get("MJOBS_CACHE_LAYERS_SIZE_GB"):
        layers = _positive_int(env, "MJOBS_CACHE_LAYERS_SIZE_GB", total - mirror)
    else:
        layers = total - mirror
    if mirror < 1 or layers < 1:
        raise ValueError("MJOBS_CACHE_SIZE_GB is too small for two non-empty caches")
    if mirror + layers > total:
        raise ValueError(
            "MJOBS_CACHE_MIRROR_SIZE_GB plus MJOBS_CACHE_LAYERS_SIZE_GB "
            f"({mirror}+{layers}) exceeds MJOBS_CACHE_SIZE_GB ({total})"
        )
    subnet = env.get("MJOBS_CACHE_SUBNET", DEFAULT_SUBNET).strip()
    try:
        network = ipaddress.ip_network(subnet, strict=False)
    except ValueError as exc:
        raise ValueError(f"MJOBS_CACHE_SUBNET is not a valid network: {subnet!r}") from exc
    if network.version != 4:
        raise ValueError(f"MJOBS_CACHE_SUBNET must be IPv4, got {subnet!r}")
    runners_network = env.get("MJOBS_RUNNERS_NETWORK", DEFAULT_RUNNERS_NETWORK).strip()
    mirror_host = env.get("MJOBS_DOCKER_MIRROR_HOST", DEFAULT_MIRROR_HOST).strip()
    layer_host = env.get("MJOBS_LAYER_CACHE_HOST", DEFAULT_LAYER_HOST).strip()
    runners_network = _validate_network_name(runners_network, "MJOBS_RUNNERS_NETWORK")
    mirror_host = _validate_local_host(mirror_host, "MJOBS_DOCKER_MIRROR_HOST")
    layer_host = _validate_local_host(layer_host, "MJOBS_LAYER_CACHE_HOST")
    return Settings(
        root=Path(root_raw),
        total_size_gb=total,
        mirror_size_gb=mirror,
        layers_size_gb=layers,
        runners_network=runners_network,
        subnet=network.with_prefixlen,
        mirror_host=mirror_host,
        layer_host=layer_host,
    )


def runner_environment(env: dict[str, str] | None = None) -> str | None:
    """Return the first GitHub runner marker found, or None."""
    env = os.environ if env is None else env
    if str(env.get("GITHUB_ACTIONS", "")).lower() == "true":
        return "GITHUB_ACTIONS"
    for key in RUNNER_ENV_MARKERS:
        if key == "GITHUB_ACTIONS":
            continue
        if env.get(key):
            return key
    return None


def publish_preconditions(
    env: dict[str, str],
    branch: str,
    dirty: bool,
    head: str,
    origin_main: str,
) -> str | None:
    """Return an error message when a main publish must not run."""
    marker = runner_environment(env)
    if marker:
        return f"refusing to write the layer cache from a runner environment ({marker} is set)"
    if branch != "main":
        return f"refusing to publish layers: expected branch 'main', got {branch!r}"
    if dirty:
        return "refusing to publish layers: the main working tree is not clean"
    if not head or not origin_main:
        return "refusing to publish layers: HEAD or origin/main is unknown"
    if head != origin_main:
        return (
            "refusing to publish layers: HEAD does not match origin/main "
            f"({head} != {origin_main})"
        )
    return None


def devcontainer_base_image(repo: Path = ROOT) -> str:
    path = Path(repo) / DEVCONTAINER_DOCKERFILE
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"cannot read {path}: {exc}") from exc
    for line in text.splitlines():
        match = re.match(r"^\s*FROM\s+([^\s]+)", line, re.IGNORECASE)
        if match:
            image = match.group(1)
            try:
                return _validate_devcontainer_base_image(image)
            except ValueError as exc:
                raise RuntimeError(
                    f"{DEVCONTAINER_DOCKERFILE} base image is not an approved "
                    f"Microsoft devcontainer image: {image}"
                ) from exc
    raise RuntimeError(f"{DEVCONTAINER_DOCKERFILE} has no FROM line")


def split_image_reference(image: str) -> tuple[str, str]:
    """Split an image reference into (repository, tag), defaulting to latest."""
    if "@" in image:
        image = image.split("@", 1)[0]
    name, separator, tag = image.rpartition(":")
    if not separator or "/" in tag:
        return image, "latest"
    return name, tag


def cache_references(
    image: str,
    write_host: str,
    read_host: str,
) -> tuple[str, str]:
    repository, tag = split_image_reference(image)
    return (
        f"{write_host}/{repository}:{tag}",
        f"{read_host}/{repository}:{tag}",
    )


def directory_usage_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for directory, _subdirectories, filenames in os.walk(path, followlinks=False):
        for filename in filenames:
            candidate = os.path.join(directory, filename)
            try:
                if not os.path.islink(candidate):
                    total += os.path.getsize(candidate)
            except OSError:
                continue
    return total


def _existing_ancestor(path: Path) -> Path:
    candidate = path
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return candidate


def status_report(settings: Settings) -> dict[str, object]:
    mirror_bytes = directory_usage_bytes(settings.mirror_dir)
    layers_bytes = directory_usage_bytes(settings.layers_dir)
    total_bytes = mirror_bytes + layers_bytes
    ancestor = _existing_ancestor(settings.root)
    free_bytes = shutil.disk_usage(ancestor).free if ancestor.exists() else None
    return {
        "root": str(settings.root),
        "mirror": {
            "path": str(settings.mirror_dir),
            "used_bytes": mirror_bytes,
            "budget_gib": settings.mirror_size_gb,
        },
        "layers": {
            "path": str(settings.layers_dir),
            "used_bytes": layers_bytes,
            "budget_gib": settings.layers_size_gb,
        },
        "used_bytes": total_bytes,
        "budget_gib": settings.total_size_gb,
        "free_bytes": free_bytes,
        "addresses": {
            "docker_hub_mirror": settings.mirror_address,
            "layer_cache_read_only": settings.layer_cache_read_address,
            "layer_cache_write_private": settings.layer_cache_write_address,
        },
        "runners_network": settings.runners_network,
        "cache_network": CACHE_NETWORK,
    }


def _format_gib(value: int) -> str:
    return f"{value / (1024 ** 3):.2f} GiB"


def format_status(report: dict[str, object]) -> str:
    mirror = report["mirror"]
    layers = report["layers"]
    addresses = report["addresses"]
    lines = [
        f"cache root: {report['root']}",
        f"mirror: {mirror['path']} - {_format_gib(mirror['used_bytes'])} used of {mirror['budget_gib']} GiB budget",
        f"layers: {layers['path']} - {_format_gib(layers['used_bytes'])} used of {layers['budget_gib']} GiB budget",
        f"total: {_format_gib(report['used_bytes'])} used of {report['budget_gib']} GiB budget",
    ]
    if report.get("free_bytes") is not None:
        lines.append(f"free space on cache volume: {_format_gib(report['free_bytes'])}")
    lines.extend([
        f"docker hub mirror: {addresses['docker_hub_mirror']}",
        f"layer cache read-only door: {addresses['layer_cache_read_only']}",
        f"layer cache write door (private cache network only): {addresses['layer_cache_write_private']}",
        f"runners network: {report['runners_network']}",
        f"private cache network: {report['cache_network']}",
    ])
    return "\n".join(lines)


def _run(command: list[str], env: dict[str, str] | None = None, cwd: Path | None = None) -> None:
    completed = subprocess.run(
        command,
        env=env,
        cwd=cwd,
        check=False,
        text=True,
        capture_output=True,
    )
    if completed.stdout:
        sys.stdout.write(completed.stdout)
    if completed.stderr:
        sys.stderr.write(completed.stderr)
    if completed.returncode != 0:
        raise RuntimeError(f"command failed ({completed.returncode}): {' '.join(command)}")


def compose_environment(settings: Settings, env: dict[str, str] | None = None) -> dict[str, str]:
    merged = dict(os.environ if env is None else env)
    merged.update({
        "MJOBS_CACHE_ROOT": settings.root.as_posix(),
        "MJOBS_CACHE_SIZE_GB": str(settings.total_size_gb),
        "MJOBS_CACHE_MIRROR_SIZE_GB": str(settings.mirror_size_gb),
        "MJOBS_CACHE_LAYERS_SIZE_GB": str(settings.layers_size_gb),
        "MJOBS_RUNNERS_NETWORK": settings.runners_network,
        "MJOBS_CACHE_SUBNET": settings.subnet,
        "MJOBS_DOCKER_MIRROR_HOST": settings.mirror_host,
        "MJOBS_LAYER_CACHE_HOST": settings.layer_host,
    })
    return merged


def _require_absolute_root(settings: Settings) -> Path:
    root = settings.root.expanduser()
    if not root.is_absolute():
        raise RuntimeError(
            f"MJOBS_CACHE_ROOT must be an absolute path, got {str(settings.root)!r}"
        )
    return root


def deploy(settings: Settings, dry_run: bool = False, env: dict[str, str] | None = None) -> None:
    marker = runner_environment(env)
    if marker:
        raise RuntimeError(f"refusing to deploy cache containers from a runner environment ({marker})")
    root = _require_absolute_root(settings)
    resolved = replace(settings, root=root)
    ancestor = _existing_ancestor(root)
    if ancestor.exists():
        free = shutil.disk_usage(ancestor).free
        needed = resolved.total_size_gb * (1024 ** 3)
        if free < needed:
            raise RuntimeError(
                f"not enough free space at {ancestor}: {_format_gib(free)} free, "
                f"{resolved.total_size_gb} GiB budget requested"
            )
    steps = [
        f"create {resolved.mirror_dir}, {resolved.layers_dir} and {resolved.config_dir}",
        f"copy cache config files from {COMPOSE_FILE.parent} into {resolved.config_dir}",
        f"docker compose -f {COMPOSE_FILE} up -d",
    ]
    if dry_run:
        print("\n".join(steps))
        print(format_status(status_report(resolved)))
        return
    resolved.mirror_dir.mkdir(parents=True, exist_ok=True)
    resolved.layers_dir.mkdir(parents=True, exist_ok=True)
    resolved.config_dir.mkdir(parents=True, exist_ok=True)
    for name in CONFIG_FILES:
        shutil.copyfile(COMPOSE_FILE.parent / name, resolved.config_dir / name)
    compose_env = compose_environment(resolved, env)
    network = subprocess.run(
        ["docker", "network", "inspect", resolved.runners_network],
        env=compose_env,
        check=False,
        text=True,
        capture_output=True,
    )
    if network.returncode != 0:
        raise RuntimeError(
            f"runners network {resolved.runners_network!r} does not exist; "
            "start the runner pool first or set MJOBS_RUNNERS_NETWORK"
        )
    _run(["docker", "compose", "-f", str(COMPOSE_FILE), "up", "-d"], env=compose_env)
    print(format_status(status_report(resolved)))


def _dind_builder_command(
    settings: Settings,
    inner_commands: list[str],
) -> list[str]:
    script = "\n".join([
        "set -eu",
        "dockerd-entrypoint.sh >/tmp/dockerd.log 2>&1 &",
        "i=0",
        "until docker info >/dev/null 2>&1; do",
        "  i=$((i + 1))",
        "  if [ \"$i\" -gt 90 ]; then cat /tmp/dockerd.log; exit 1; fi",
        "  sleep 1",
        "done",
        *inner_commands,
    ])
    return [
        "docker", "run", "--rm", "--privileged",
        "--network", CACHE_NETWORK,
        "-e", "DOCKER_TLS_CERTDIR=",
        "-v", f"{settings.config_dir / 'builder-daemon.json'}:/etc/docker/daemon.json:ro",
        "--entrypoint", "sh", BUILDER_IMAGE, "-c", script,
    ]


def _buildkit_command(
    settings: Settings,
    repo: Path,
    write_ref: str,
    cache_ref: str,
) -> list[str]:
    build = (
        "buildctl --addr unix:///run/buildkit/buildkitd.sock build "
        "--frontend dockerfile.v0 --local context=/src --local dockerfile=/src "
        "--opt filename=infra/docker/Dockerfile "
        f"--output type=image,name={write_ref},push=true "
        f"--import-cache type=registry,ref={cache_ref} "
        f"--export-cache type=registry,ref={cache_ref},mode=max"
    )
    script = "\n".join([
        "set -eu",
        "buildkitd --config /etc/buildkit/buildkitd.toml --addr unix:///run/buildkit/buildkitd.sock >/tmp/buildkitd.log 2>&1 &",
        "i=0",
        "until buildctl --addr unix:///run/buildkit/buildkitd.sock debug workers >/dev/null 2>&1; do",
        "  i=$((i + 1))",
        "  if [ \"$i\" -gt 90 ]; then cat /tmp/buildkitd.log; exit 1; fi",
        "  sleep 1",
        "done",
        build,
    ])
    return [
        "docker", "run", "--rm", "--privileged",
        "--network", CACHE_NETWORK,
        "-v", f"{settings.config_dir / 'buildkitd.toml'}:/etc/buildkit/buildkitd.toml:ro",
        "-v", f"{repo}:/src:ro",
        "--entrypoint", "sh", BUILDKIT_IMAGE, "-c", script,
    ]


def _require_deployed(
    settings: Settings,
    config_name: str,
    env: dict[str, str] | None = None,
) -> None:
    config = settings.config_dir / config_name
    if not config.is_file():
        raise RuntimeError(f"missing {config}; run deploy first")
    network = subprocess.run(
        ["docker", "network", "inspect", CACHE_NETWORK],
        env=env,
        check=False,
        text=True,
        capture_output=True,
    )
    if network.returncode != 0:
        raise RuntimeError(f"private cache network {CACHE_NETWORK!r} is missing; run deploy first")
    backend = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Running}}", "mjobs-layer-cache-backend"],
        env=env,
        check=False,
        text=True,
        capture_output=True,
    )
    if backend.returncode != 0 or backend.stdout.strip() != "true":
        raise RuntimeError("layer cache backend is not running; run deploy first")


def _run_dind_builder(
    settings: Settings,
    inner_commands: list[str],
    env: dict[str, str] | None = None,
) -> None:
    _require_deployed(settings, "builder-daemon.json", env)
    _run(_dind_builder_command(settings, inner_commands), env=env)


def preload(
    settings: Settings,
    repo: Path = ROOT,
    dry_run: bool = False,
    env: dict[str, str] | None = None,
) -> dict[str, str]:
    marker = runner_environment(env)
    if marker:
        raise RuntimeError(f"refusing to write the layer cache from a runner environment ({marker})")
    image = devcontainer_base_image(repo)
    write_ref, read_ref = cache_references(
        image,
        WRITE_DOOR_HOST,
        f"{settings.layer_host}:5000",
    )
    inner_commands = [
        f"docker pull {image}",
        f"docker tag {image} {write_ref}",
        f"docker push {write_ref}",
    ]
    if dry_run:
        print(f"trusted one-shot builder on {CACHE_NETWORK}: {' '.join(inner_commands)}")
        print(f"cached base image: {read_ref}")
        return {"image": image, "write_ref": write_ref, "read_ref": read_ref}
    _run_dind_builder(settings, inner_commands, env=env)
    print(f"cached base image: {read_ref}")
    print(
        "A job with insecure-registries containing "
        f"{(settings.layer_host + ':5000')!r} can pull {read_ref} and tag it as {image}."
    )
    return {"image": image, "write_ref": write_ref, "read_ref": read_ref}


def _git(repo: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *arguments],
        check=False,
        text=True,
        capture_output=True,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(arguments)} failed: {completed.stderr.strip() or completed.stdout.strip()}"
        )
    return completed.stdout.strip()


def publish_main(
    settings: Settings,
    repo: Path = ROOT,
    dry_run: bool = False,
    tag: str = "main",
    env: dict[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ if env is None else env)
    branch = _git(repo, "branch", "--show-current")
    dirty = bool(_git(repo, "status", "--porcelain"))
    head = _git(repo, "rev-parse", "HEAD")
    origin_main = _git(repo, "rev-parse", "origin/main")
    error = publish_preconditions(env, branch, dirty, head, origin_main)
    if error:
        raise RuntimeError(error)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", tag):
        raise RuntimeError(f"invalid cache tag: {tag!r}")
    write_ref = f"{WRITE_DOOR_HOST}/mjobs/app:{tag}"
    cache_ref = f"{WRITE_DOOR_HOST}/mjobs/app-buildcache:{tag}"
    cache_from_ref = f"{WRITE_DOOR_HOST}/mjobs/app-buildcache:{tag}"
    inner_command = (
        "buildctl build --frontend dockerfile.v0 --local context=/src --local dockerfile=/src "
        "--opt filename=infra/docker/Dockerfile "
        f"--output type=image,name={write_ref},push=true "
        f"--import-cache type=registry,ref={cache_from_ref} "
        f"--export-cache type=registry,ref={cache_ref},mode=max"
    )
    image_read_ref = f"{settings.layer_host}:5000/mjobs/app:{tag}"
    cache_read_ref = f"{settings.layer_host}:5000/mjobs/app-buildcache:{tag}"
    if dry_run:
        print(f"publish {head[:12]} from {repo}")
        print(f"trusted one-shot BuildKit on {CACHE_NETWORK}: {inner_command}")
        print(f"image read-only reference: {image_read_ref}")
        print(f"build cache read-only reference: {cache_read_ref}")
        return {
            "commit": head,
            "image_write_ref": write_ref,
            "cache_write_ref": cache_ref,
            "image_read_ref": image_read_ref,
            "cache_read_ref": cache_read_ref,
        }
    _require_deployed(settings, "buildkitd.toml", env)
    _run(_buildkit_command(settings, Path(repo), write_ref, cache_ref), env=env)
    print(f"published {head[:12]} to {write_ref}")
    print(f"image read-only reference: {image_read_ref}")
    print(f"build cache read-only reference: {cache_read_ref}")
    return {
        "commit": head,
        "image_write_ref": write_ref,
        "cache_write_ref": cache_ref,
        "image_read_ref": image_read_ref,
        "cache_read_ref": cache_read_ref,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local Docker cache controls")
    subparsers = parser.add_subparsers(dest="command", required=True)
    deploy_parser = subparsers.add_parser("deploy", help="create storage and start the cache containers")
    deploy_parser.add_argument("--dry-run", action="store_true")
    status_parser = subparsers.add_parser("status", help="show configured addresses and disk use")
    status_parser.add_argument("--json", action="store_true", dest="as_json")
    preload_parser = subparsers.add_parser("preload", help="copy the devcontainer base image into the layer cache")
    preload_parser.add_argument("--dry-run", action="store_true")
    preload_parser.add_argument("--repo", type=Path, default=ROOT)
    publish_parser = subparsers.add_parser("publish-main", help="build main and write layers to the cache")
    publish_parser.add_argument("--dry-run", action="store_true")
    publish_parser.add_argument("--repo", type=Path, default=ROOT)
    publish_parser.add_argument("--tag", default="main")
    arguments = parser.parse_args(argv)
    try:
        settings = load_settings()
        if arguments.command == "deploy":
            deploy(settings, dry_run=arguments.dry_run)
        elif arguments.command == "status":
            report = status_report(settings)
            if arguments.as_json:
                print(json.dumps(report, indent=2))
            else:
                print(format_status(report))
        elif arguments.command == "preload":
            preload(settings, repo=arguments.repo, dry_run=arguments.dry_run)
        elif arguments.command == "publish-main":
            publish_main(settings, repo=arguments.repo, dry_run=arguments.dry_run, tag=arguments.tag)
        return 0
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
