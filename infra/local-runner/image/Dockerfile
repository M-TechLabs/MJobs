# Pinned local advisory runner image for MulattoTech/MJobs Stage 1.
# Build context: repository root.
#   docker build -f infra/local-runner/image/Dockerfile -t mjobs-ci-runner:local .
# No Docker socket, compiler, sudo, browser, or host bind mount is included.
ARG UBUNTU_BASE=ubuntu:24.04@sha256:b70dd3c4c01054b2d52f59986b17a9b070612a0a8eee1bc8a8dde885bd120e18
FROM ${UBUNTU_BASE}
ARG UBUNTU_BASE

ARG DEBIAN_FRONTEND=noninteractive
ARG NODE_VERSION=24.24.0
ARG NODE_LINUX_X64_SHA256=e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17
ARG NODE_SHASUMS_ASC_SHA256=c72c1756262c6a8e044c73da5773727c8a693a5d30122216afd2e13ffee52e18
ARG NODE_SHASUMS_SIG_SHA256=fb4a75d822d095c3aae58b81dec0606aa898f4a0aacbe712d97c4ef5e56759af
ARG NODE_SHASUMS_TXT_SHA256=b32739fdcdf461db1b6a446350f9fbc8fe147e65bc38976015c6553181de21cb
ARG NODE_KEYRING_KBX_SHA256=1a27df3b391ebb75841536d27cc649c2baca2b8ad6588eb035b42e492c7bfab7
ARG RUNNER_VERSION=2.339.1
ARG RUNNER_LINUX_X64_SHA256=54f810059f43463d2caf9d57fec2fc04fab8f57fd207c6d77be57ff7f07ba11f

ENV TZ=UTC \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    HOME=/var/lib/mjobs-runner/home \
    RUNNER_HOME=/var/lib/mjobs-runner/runner \
    PATH=/opt/mjobs/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    GIT_TERMINAL_PROMPT=0 \
    XDG_CACHE_HOME=/var/lib/mjobs-runner/home/.cache \
    XDG_CONFIG_HOME=/var/lib/mjobs-runner/home/.config

# Minimal OS runtime. apt package versions are resolved at build time and
# recorded in /opt/mjobs/apt-manifest.txt and /opt/mjobs/manifest.txt.
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      git \
      gpgv \
      libicu74 \
      libkrb5-3 \
      liblttng-ust1t64 \
      libssl3t64 \
      libunwind8 \
      libzstd1 \
      passwd \
      python3.12 \
      python3.12-venv \
      xz-utils; \
    rm -rf /var/lib/apt/lists/*

RUN set -eu; \
    groupadd --gid 1001 runner; \
    useradd --uid 1001 --gid 1001 --home-dir /var/lib/mjobs-runner/home \
      --shell /bin/false --no-create-home --comment "MJobs local runner" runner; \
    mkdir -p /opt/mjobs /var/lib/mjobs-runner/home /var/lib/mjobs-runner/runner /usr/local/bin; \
    python3.12 -m venv /opt/mjobs/venv

# Python dependencies are installed from the generated, hash-pinned lock.
# The venv is root-owned and read-only to the job user.
COPY infra/local-runner/image/requirements.lock.txt /opt/mjobs/requirements.lock.txt
RUN set -eu; \
    /opt/mjobs/venv/bin/python -m pip install --no-cache-dir --require-hashes \
      -r /opt/mjobs/requirements.lock.txt; \
    /opt/mjobs/venv/bin/python -m pip check

# Node.js 24: verify the signed SHASUMS256 document with the pinned Node.js
# release-key keyring, verify the tarball SHA-256, then install to /usr/local.
COPY infra/local-runner/keys/node-release-keyring.kbx.b64 /tmp/node-release-keyring.kbx.b64
RUN set -eu; \
    tr -d '\r\n' < /tmp/node-release-keyring.kbx.b64 | base64 -d > /tmp/node-release-keyring.kbx; \
    echo "${NODE_KEYRING_KBX_SHA256}  /tmp/node-release-keyring.kbx" | sha256sum -c -; \
    curl -fsSL --retry 3 -o /tmp/SHASUMS256.txt \
      "https://nodejs.org/dist/v${NODE_VERSION}/SHASUMS256.txt"; \
    echo "${NODE_SHASUMS_TXT_SHA256}  /tmp/SHASUMS256.txt" | sha256sum -c -; \
    curl -fsSL --retry 3 -o /tmp/SHASUMS256.txt.sig \
      "https://nodejs.org/dist/v${NODE_VERSION}/SHASUMS256.txt.sig"; \
    echo "${NODE_SHASUMS_SIG_SHA256}  /tmp/SHASUMS256.txt.sig" | sha256sum -c -; \
    gpgv --keyring /tmp/node-release-keyring.kbx \
      /tmp/SHASUMS256.txt.sig /tmp/SHASUMS256.txt; \
    grep -F "  node-v${NODE_VERSION}-linux-x64.tar.xz" /tmp/SHASUMS256.txt \
      | grep -F "${NODE_LINUX_X64_SHA256}" > /dev/null; \
    curl -fsSL --retry 3 -o "/tmp/node-v${NODE_VERSION}-linux-x64.tar.xz" \
      "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz"; \
    echo "${NODE_LINUX_X64_SHA256}  /tmp/node-v${NODE_VERSION}-linux-x64.tar.xz" | sha256sum -c -; \
    tar -xJf "/tmp/node-v${NODE_VERSION}-linux-x64.tar.xz" -C /usr/local \
      --strip-components=1 --no-same-owner; \
    test "$(node --version)" = "v${NODE_VERSION}"; \
    npm --version; \
    rm -f "/tmp/node-v${NODE_VERSION}-linux-x64.tar.xz" /tmp/SHASUMS256.txt \
      /tmp/SHASUMS256.txt.sig /tmp/node-release-keyring.kbx /tmp/node-release-keyring.kbx.b64

# actions/runner v2.339.1: verify the release-published SHA-256 and install.
# Auto-update is disabled by forcing disableUpdate in the JIT config file
# in normalize_jit.py before run.sh is executed (equivalent to the pinned
# config.sh --disableupdate setting; JIT bypasses config.sh).
COPY infra/local-runner/image/normalize_jit.py /opt/mjobs/normalize_jit.py
COPY infra/local-runner/scripts/check_dependency_drift.py /opt/mjobs/check_dependency_drift.py
COPY infra/local-runner/versions.lock /opt/mjobs/versions.lock
RUN set -eu; \
    curl -fsSL --retry 3 -o /tmp/actions-runner.tar.gz \
      "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-x64-${RUNNER_VERSION}.tar.gz"; \
    echo "${RUNNER_LINUX_X64_SHA256}  /tmp/actions-runner.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/actions-runner.tar.gz -C /var/lib/mjobs-runner/runner --no-same-owner; \
    rm -f /tmp/actions-runner.tar.gz; \
    test -x /var/lib/mjobs-runner/runner/run.sh; \
    test -f /var/lib/mjobs-runner/runner/run-helper.sh.template; \
    if ldd /var/lib/mjobs-runner/runner/bin/Runner.Listener | grep -q 'not found'; then \
      echo 'actions-runner missing shared libraries' >&2; exit 1; \
    fi; \
    /opt/mjobs/venv/bin/python -c 'import yaml, markdown, pytest, fastapi, sqlalchemy'; \
    chown -R 1001:1001 /var/lib/mjobs-runner; \
    chmod -R a+rX /opt/mjobs; \
    dpkg-query -W -f='${Package}=${Version}\n' | sort > /opt/mjobs/apt-manifest.txt; \
    { \
      echo "image_schema=1"; \
      echo "ubuntu_base=${UBUNTU_BASE}"; \
      echo "python=$(python3.12 --version)"; \
      echo "node=$(node --version)"; \
      echo "npm=$(npm --version)"; \
      echo "actions_runner=${RUNNER_VERSION}"; \
      echo "actions_runner_sha256=${RUNNER_LINUX_X64_SHA256}"; \
      echo "node_linux_x64_sha256=${NODE_LINUX_X64_SHA256}"; \
      echo "--- python_requirements ---"; \
      /opt/mjobs/venv/bin/python -m pip freeze; \
      echo "--- apt_manifest ---"; \
      cat /opt/mjobs/apt-manifest.txt; \
    } > /opt/mjobs/manifest.txt

COPY infra/local-runner/image/entrypoint.sh /usr/local/bin/mjobs-entrypoint.sh
RUN chmod 0755 /usr/local/bin/mjobs-entrypoint.sh

USER 1001:1001
WORKDIR /var/lib/mjobs-runner/runner
ENTRYPOINT ["/usr/local/bin/mjobs-entrypoint.sh"]
