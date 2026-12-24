# Zoomies runner image plus the packages MJobs CI gets preinstalled on hosted ubuntu-24.04.
# External tool pins are exact versions with SHA256 digests checked before use. Apt packages
# are installed from the signed Ubuntu/Microsoft/Google repositories with apt signature
# checking enforced by /etc/apt/apt.conf.d/99require-signatures below.
FROM ghcr.io/eyupio/zoomies-runner-full@sha256:0c2d54451f69b79e8e30f0801fe7b0ff9d449a12643c384ade682b8eee6fc5ae

ARG PYTHON_VERSION=3.12.16
ARG NODE_VERSION=24.24.0
ARG PLAYWRIGHT_VERSION=1.63.0
ARG PLAYWRIGHT_CHROMIUM_REVISION=1243
ARG PLAYWRIGHT_CHROMIUM_VERSION=153.0.8010.12
ARG PLAYWRIGHT_FFMPEG_REVISION=1011
ARG PLAYWRIGHT_CHROMIUM_SHA256=8aac35011c18f6e2d10696154af89a5728ac2ddd6dc6fad24ffdf243c3fcfd5a
ARG PLAYWRIGHT_CHROMIUM_HEADLESS_SHA256=a9da028861a0cf789ff25c2fed45f5f1aaf969ed9247835b6a7821a4f7af9d1d
ARG PLAYWRIGHT_FFMPEG_SHA256=ebc74fc5b94830176a3c2914ae96bd8bc7f6a91f4f33890230f84a172ee61ccc
ARG POWERSHELL_URL=https://packages.microsoft.com/ubuntu/24.04/prod/pool/main/p/powershell/powershell_7.7.1-1.deb_amd64.deb
ARG POWERSHELL_SHA256=1ffa95b01af211cfaa694874125ed8944bae4003d08dc62aa000da9913b745da
ARG POWERSHELL_VERSION=7.7.1-1.deb
ARG CHROME_URL=https://dl.google.com/linux/chrome/deb/pool/main/g/google-chrome-stable/google-chrome-stable_159.0.8154.112-1_amd64.deb
ARG CHROME_SHA256=41145cd1d7b45a1e6138cb5dd57af3ceadd500693c011638c9befc8be8cede84
ARG CHROME_VERSION=159.0.8154.112-1
ARG FONTS_DEJAVU_VERSION=2.37-8
ARG POSTGRESQL_CLIENT_VERSION=16+257build1.1
ARG REDIS_TOOLS_VERSION=5:7.0.15-1ubuntu0.24.04.6

USER root
RUN printf '%s\n' \
      'APT::Get::AllowUnauthenticated "false";' \
      'Acquire::AllowInsecureRepositories "false";' \
      'Acquire::AllowDowngradeToInsecureRepositories "false";' \
      > /etc/apt/apt.conf.d/99require-signatures

# Pin the packages installed directly and verify the two downloaded .deb files by SHA256.
# Their transitive dependencies come from the signed Ubuntu archive with apt authentication
# required; PowerShell and Chrome's own package metadata are checked by dpkg after install.
RUN set -eux; \
    apt-get -o Acquire::AllowInsecureRepositories=false -o APT::Get::AllowUnauthenticated=false update; \
    apt-get -o Acquire::AllowInsecureRepositories=false -o APT::Get::AllowUnauthenticated=false install -y --no-install-recommends \
      "fonts-dejavu-core=${FONTS_DEJAVU_VERSION}" \
      "postgresql-client=${POSTGRESQL_CLIENT_VERSION}" \
      "redis-tools=${REDIS_TOOLS_VERSION}"; \
    fetch() { \
      curl -fsSL --retry 6 --retry-all-errors --retry-delay 2 --retry-max-time 900 -o "$2" "$1"; \
      echo "$3  $2" | sha256sum -c -; \
    }; \
    fetch "${POWERSHELL_URL}" /tmp/powershell.deb "${POWERSHELL_SHA256}"; \
    fetch "${CHROME_URL}" /tmp/chrome.deb "${CHROME_SHA256}"; \
    apt-get -o Acquire::AllowInsecureRepositories=false -o APT::Get::AllowUnauthenticated=false install -y --no-install-recommends \
      /tmp/powershell.deb /tmp/chrome.deb; \
    test "$(dpkg-query -W -f='${Version}' powershell)" = "${POWERSHELL_VERSION}"; \
    test "$(dpkg-query -W -f='${Version}' google-chrome-stable)" = "${CHROME_VERSION}"; \
    rm -f /tmp/powershell.deb /tmp/chrome.deb; \
    rm -rf /var/lib/apt/lists/*

# Bake Playwright at the version locked in requirements.txt. Wheel and sdist hashes are pinned
# with --require-hashes. Browsers live in the image (not the shared pool cache): concurrent
# installs into one shared browser folder can corrupt it, and each ephemeral runner gets its
# own writable copy-on-write layer instead.
COPY requirements-playwright.txt /tmp/requirements-playwright.txt
RUN set -eux; \
    PY=/opt/hostedtoolcache/Python/${PYTHON_VERSION}/x64/bin/python; \
    "$PY" -m pip install --no-cache-dir --only-binary=:all: --require-hashes \
      -r /tmp/requirements-playwright.txt; \
    rm -f /tmp/requirements-playwright.txt; \
    "$PY" -c "import json, pathlib, playwright; b={x['name']: x for x in json.loads((pathlib.Path(playwright.__file__).parent/'driver/package/browsers.json').read_text())['browsers']}; assert b['chromium']['revision']=='${PLAYWRIGHT_CHROMIUM_REVISION}' and b['chromium']['browserVersion']=='${PLAYWRIGHT_CHROMIUM_VERSION}'; assert b['chromium-headless-shell']['revision']=='${PLAYWRIGHT_CHROMIUM_REVISION}'; assert b['ffmpeg']['revision']=='${PLAYWRIGHT_FFMPEG_REVISION}'; print('playwright browser pins match')"

# Download the pinned browser archives, verify their SHA256 digests, then unpack them into the
# locations Playwright expects. The final `playwright install --with-deps` runs with an
# unreachable download host so any unexpected browser download fails the build; it only
# installs the signed-repository OS dependencies for Chromium.
RUN set -eux; \
    export PLAYWRIGHT_BROWSERS_PATH=/ms-playwright; \
    PY=/opt/hostedtoolcache/Python/${PYTHON_VERSION}/x64/bin/python; \
    fetch() { \
      curl -fsSL --retry 6 --retry-all-errors --retry-delay 2 --retry-max-time 900 -o "$2" "$1"; \
      echo "$3  $2" | sha256sum -c -; \
    }; \
    mkdir -p \
      "${PLAYWRIGHT_BROWSERS_PATH}/chromium-${PLAYWRIGHT_CHROMIUM_REVISION}" \
      "${PLAYWRIGHT_BROWSERS_PATH}/chromium_headless_shell-${PLAYWRIGHT_CHROMIUM_REVISION}" \
      "${PLAYWRIGHT_BROWSERS_PATH}/ffmpeg-${PLAYWRIGHT_FFMPEG_REVISION}"; \
    fetch "https://cdn.playwright.dev/builds/cft/${PLAYWRIGHT_CHROMIUM_VERSION}/linux64/chrome-linux64.zip" \
      /tmp/playwright-chromium.zip "${PLAYWRIGHT_CHROMIUM_SHA256}"; \
    unzip -q /tmp/playwright-chromium.zip -d "${PLAYWRIGHT_BROWSERS_PATH}/chromium-${PLAYWRIGHT_CHROMIUM_REVISION}"; \
    fetch "https://cdn.playwright.dev/builds/cft/${PLAYWRIGHT_CHROMIUM_VERSION}/linux64/chrome-headless-shell-linux64.zip" \
      /tmp/playwright-headless.zip "${PLAYWRIGHT_CHROMIUM_HEADLESS_SHA256}"; \
    unzip -q /tmp/playwright-headless.zip -d "${PLAYWRIGHT_BROWSERS_PATH}/chromium_headless_shell-${PLAYWRIGHT_CHROMIUM_REVISION}"; \
    fetch "https://cdn.playwright.dev/dbazure/download/playwright/builds/ffmpeg/${PLAYWRIGHT_FFMPEG_REVISION}/ffmpeg-linux.zip" \
      /tmp/playwright-ffmpeg.zip "${PLAYWRIGHT_FFMPEG_SHA256}"; \
    unzip -q /tmp/playwright-ffmpeg.zip -d "${PLAYWRIGHT_BROWSERS_PATH}/ffmpeg-${PLAYWRIGHT_FFMPEG_REVISION}"; \
    rm -f /tmp/playwright-chromium.zip /tmp/playwright-headless.zip /tmp/playwright-ffmpeg.zip; \
    touch \
      "${PLAYWRIGHT_BROWSERS_PATH}/chromium-${PLAYWRIGHT_CHROMIUM_REVISION}/INSTALLATION_COMPLETE" \
      "${PLAYWRIGHT_BROWSERS_PATH}/chromium-${PLAYWRIGHT_CHROMIUM_REVISION}/DEPENDENCIES_VALIDATED" \
      "${PLAYWRIGHT_BROWSERS_PATH}/chromium_headless_shell-${PLAYWRIGHT_CHROMIUM_REVISION}/INSTALLATION_COMPLETE" \
      "${PLAYWRIGHT_BROWSERS_PATH}/chromium_headless_shell-${PLAYWRIGHT_CHROMIUM_REVISION}/DEPENDENCIES_VALIDATED" \
      "${PLAYWRIGHT_BROWSERS_PATH}/ffmpeg-${PLAYWRIGHT_FFMPEG_REVISION}/INSTALLATION_COMPLETE" \
      "${PLAYWRIGHT_BROWSERS_PATH}/ffmpeg-${PLAYWRIGHT_FFMPEG_REVISION}/DEPENDENCIES_VALIDATED"; \
    mkdir -p "${PLAYWRIGHT_BROWSERS_PATH}/.links"; \
    pkg="/opt/hostedtoolcache/Python/${PYTHON_VERSION}/x64/lib/python3.12/site-packages/playwright/driver/package"; \
    link="$(printf %s "$pkg" | sha1sum | cut -d' ' -f1)"; \
    printf %s "$pkg" > "${PLAYWRIGHT_BROWSERS_PATH}/.links/${link}"; \
    PLAYWRIGHT_DOWNLOAD_HOST=http://127.0.0.1:9 "$PY" -m playwright install --with-deps chromium; \
    rm -rf /var/lib/apt/lists/*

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

# Baked Playwright browsers are used directly from the image. The shared Zoomies pool cache is
# deliberately not wired in here: the bucket is writable by any job in a pool, so it must only
# be enabled per pool after untrusted pull_request jobs have a separate pool/cache volume from
# merge_group and main. See README.md for the rollout options.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

USER runner

# Test workers start with a trimmed environment that keeps HOME and drops PLAYWRIGHT_BROWSERS_PATH,
# so the default browser location must lead to the baked browsers too.
RUN mkdir -p /home/runner/.cache && ln -s /ms-playwright /home/runner/.cache/ms-playwright
