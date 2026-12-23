# Zoomies runner image plus the packages MJobs CI gets preinstalled on hosted ubuntu-24.04.
FROM ghcr.io/eyupio/zoomies-runner-full@sha256:0c2d54451f69b79e8e30f0801fe7b0ff9d449a12643c384ade682b8eee6fc5ae
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core postgresql-client redis-tools \
 && rm -rf /var/lib/apt/lists/*
USER runner
