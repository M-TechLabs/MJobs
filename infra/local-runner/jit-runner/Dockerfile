# MJobs ephemeral GitHub Actions JIT runner image (separate from the
# exact-main workload container).
#
# Pinned base: mjobs-ci-runner@sha256:df6d78b6dccd153c131219803ab8e9ef8db4fee46711d3ddc3f7a46e3ce85481
#   Ubuntu 24.04 (base digest sha256:b70dd3c4c01054b2d52f59986b17a9b070612a0a8eee1bc8a8dde885bd120e18)
#   Python 3.12.3 + hash-locked /opt/mjobs/venv
#   Node v24.24.0 (SHA-256 + GPG-verified) and npm 11.21.3
#   actions/runner 2.339.1 (SHA-256 54f810059f43463d2caf9d57fec2fc04fab8f57fd207c6d77be57ff7f07ba11f)
# The base image is referenced only by its immutable local content digest; no
# pull or push is required.  No VOLUME, EXPOSE, Docker socket, host mount,
# credential or proxy setting is baked into this image.
FROM mjobs-ci-runner@sha256:df6d78b6dccd153c131219803ab8e9ef8db4fee46711d3ddc3f7a46e3ce85481

USER root
COPY jit_config.py /opt/mjobs/jit/jit_config.py
COPY entrypoint.py /opt/mjobs/jit/entrypoint.py
# Root-owned job-started admission guard: rejects merge_group, pull_request_target,
# unknown events and fork pull requests before any job step runs.
COPY job_started.py /opt/mjobs/jit/job_started.py
COPY job-started.sh /opt/mjobs/jit/job-started.sh
RUN set -eu; \
    chown root:root /opt/mjobs/jit/jit_config.py /opt/mjobs/jit/entrypoint.py \
      /opt/mjobs/jit/job_started.py /opt/mjobs/jit/job-started.sh; \
    chmod 0444 /opt/mjobs/jit/jit_config.py; \
    chmod 0555 /opt/mjobs/jit/entrypoint.py /opt/mjobs/jit/job_started.py \
      /opt/mjobs/jit/job-started.sh; \
    install -d -o 1001 -g 1001 -m 0700 /var/lib/mjobs-jit; \
    rm -f /usr/local/bin/mjobs-entrypoint.sh /opt/mjobs/normalize_jit.py; \
    rm -rf /var/lib/mjobs-runner/runner/_work /var/lib/mjobs-runner/runner/_diag \
      /var/lib/mjobs-runner/runner/.runner /var/lib/mjobs-runner/runner/.credentials \
      /var/lib/mjobs-runner/runner/.credentials_rsaparams \
      /var/lib/mjobs-runner/home/.cache /var/lib/mjobs-runner/home/.config; \
    test -x /var/lib/mjobs-runner/runner/bin/Runner.Listener; \
    test -x /var/lib/mjobs-runner/runner/externals/node24/bin/node; \
    test -x /usr/bin/python3.12

ENV HOME=/var/lib/mjobs-jit/home \
    ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/mjobs/jit/job-started.sh \
    TMPDIR=/var/lib/mjobs-jit/tmp \
    XDG_CACHE_HOME=/var/lib/mjobs-jit/home/.cache \
    XDG_CONFIG_HOME=/var/lib/mjobs-jit/home/.config \
    RUNNER_HOME=/var/lib/mjobs-jit/runner \
    RUNNER_TOOL_CACHE=/var/lib/mjobs-jit/toolcache \
    DOTNET_EnableDiagnostics=0 \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_NOLOGO=1 \
    PYTHONDONTWRITEBYTECODE=1

USER 1001:1001
WORKDIR /var/lib/mjobs-jit
ENTRYPOINT ["/usr/bin/python3.12", "-I", "-B", "/opt/mjobs/jit/entrypoint.py"]
