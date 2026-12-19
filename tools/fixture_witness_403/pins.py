"""Exact pins for the #403 DISCOVER witness lifecycle (dormant; no side effects)."""

SOURCE_COMMIT = "ede3202bf3ed9bbe3b8677416582b48f6bfb0673"
SOURCE_TREE = "d5f1d06c3c1b8e82879a1a655709cc6e3db633ad"
SOURCE_PARENT = "c01c4aeef7b7587e3b55b0a95abc3e203e2257bd"

TEST_PATH = "tests/integration/test_discover_workhorse_deadline_403.py"
TEST_BLOB = "313b8d1fad172e956a043f14cc2a22627d65ce9c"
SELECTOR = (
    "tests/integration/test_discover_workhorse_deadline_403.py"
    "::TestDiscoverWorkhorseDeadline::test_rq_timeout_signal_maps_to_durable_discover_failure"
)

# Scoped archive built from the 409-path closure of SOURCE_COMMIT (see archive-manifest.json).
ARCHIVE_NAME = "mjobs-403-ede3202b-scoped.tar"
ARCHIVE_SHA256 = "28a695ec7f2dc950a73894726397340e97b60d81d74a9112083299a26dccfb62"
ARCHIVE_BYTES = 5560320
ARCHIVE_FILE_COUNT = 409
ARCHIVE_DIR_COUNT = 35
ARCHIVE_MANIFEST_SHA256 = "05f072700a93a9191ad4c7cd9c03dea220f79594910587a1cb28ac6f8d291833"

# Coordinator-observed local metadata only; this source never queries the daemon.
REDIS_IMAGE_REF = "redis:7"
REDIS_IMAGE_ID = "sha256:c6eabf748fc7a61dbb5a705c78bcf3d6377b1127a97d0ce965c11c44ba46896f"
DOCKER_ENGINE_VERSION = "29.9.3"
DOCKER_PLATFORM = "linux/amd64"

REDIS_URL = "redis://127.0.0.1:6379/0"
REDIS_TMPFS_SIZE = "64m"
REDIS_MEMORY = "256m"
REDIS_PIDS = "128"

TTL_SECONDS = 600
CLEANUP_RESERVE_SECONDS = 180

LABEL_RUN = "com.mjobs.witness.run"
LABEL_OWNER = "com.mjobs.witness.owner"
LABEL_EXPIRY = "com.mjobs.witness.expires"
OWNER_VALUE = "403-discover-witness"

# Fail closed: no runner wheel/import closure or runner image digest has been reviewed.
RUNNER_DEPENDENCY = {"status": "PENDING", "digest": None, "reason": "no reviewed runner closure evidence"}
