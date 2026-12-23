# Zoomies runner image plus the packages MJobs CI gets preinstalled on hosted ubuntu-24.04.
FROM ghcr.io/eyupio/zoomies-runner-full@sha256:0c2d54451f69b79e8e30f0801fe7b0ff9d449a12643c384ade682b8eee6fc5ae

ARG PYTHON_VERSION=3.12.16
ARG NODE_VERSION=24.24.0
ARG PLAYWRIGHT_VERSION=1.63.0

USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core postgresql-client redis-tools \
 && . /etc/os-release \
 && curl -fsSL -o /tmp/ms.deb "https://packages.microsoft.com/config/ubuntu/${VERSION_ID}/packages-microsoft-prod.deb" \
 && curl -fsSL -o /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb \
 && apt-get install -y --no-install-recommends /tmp/ms.deb \
 && apt-get update \
 && apt-get install -y --no-install-recommends powershell /tmp/chrome.deb \
 && rm -rf /tmp/ms.deb /tmp/chrome.deb /var/lib/apt/lists/*

# Bake Playwright and its browsers at the version locked in requirements.txt. Browsers live in
# the image (not the shared pool cache): concurrent installs into one shared browser folder can
# corrupt it, and each ephemeral runner gets its own writable copy-on-write layer instead.
# PLAYWRIGHT_BROWSERS_PATH is set below so `python -m playwright install --with-deps chromium`
# finds them without downloading.
RUN /opt/hostedtoolcache/Python/${PYTHON_VERSION}/x64/bin/python -m pip install --no-cache-dir \
      "playwright==${PLAYWRIGHT_VERSION}" \
      "greenlet==3.5.6" \
      "pyee==13.0.1" \
      "typing_extensions==4.16.0" \
 && PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
      /opt/hostedtoolcache/Python/${PYTHON_VERSION}/x64/bin/python -m playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

# The pinned zoomies-runner-full base image already carries Python 3.12 and Node 24 in the
# runner tool cache (with the .complete markers setup-python/setup-node require). Assert them
# so a base image change cannot silently drop versions CI asks for.
RUN set -eux; \
    test -f "/opt/hostedtoolcache/Python/${PYTHON_VERSION}/x64.complete"; \
    test -f "/opt/hostedtoolcache/node/${NODE_VERSION}/x64.complete"; \
    "/opt/hostedtoolcache/Python/${PYTHON_VERSION}/x64/bin/python" --version; \
    "/opt/hostedtoolcache/node/${NODE_VERSION}/x64/bin/node" --version; \
    chown -R runner:runner \
      "/ms-playwright" \
      "/opt/hostedtoolcache/Python/${PYTHON_VERSION}/x64"; \
    mkdir -p /opt/zoomies-cache/pip /opt/zoomies-cache/npm; \
    chown -R runner:runner /opt/zoomies-cache

# As on hosted runners, the job user may install global npm packages.
RUN mkdir -p /usr/local/lib/node_modules && chown -R runner /usr/local/lib/node_modules /usr/local/bin /usr/local/share

# Zoomies mounts the pool cache at /opt/zoomies-cache in every ephemeral runner. Point pip and
# npm at subfolders there; the directories are created above so standalone runs also work.
# Playwright browsers are baked into the image above, not shared.
ENV PIP_CACHE_DIR=/opt/zoomies-cache/pip \
    npm_config_cache=/opt/zoomies-cache/npm \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

USER runner
