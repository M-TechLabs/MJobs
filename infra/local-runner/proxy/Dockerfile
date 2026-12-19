# Minimal allow-list forward proxy for the local runner internal network.
# Build from infra/local-runner/proxy (docker compose builds this service).
FROM ubuntu:24.04@sha256:b70dd3c4c01054b2d52f59986b17a9b070612a0a8eee1bc8a8dde885bd120e18

ARG DEBIAN_FRONTEND=noninteractive
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends squid ca-certificates; \
    rm -rf /var/lib/apt/lists/*; \
    groupadd --gid 1002 squidproxy; \
    useradd --uid 1002 --gid 1002 --no-create-home --shell /bin/false squidproxy

COPY squid.conf /etc/squid/squid.conf
RUN squid -k parse -f /etc/squid/squid.conf

USER 1002:1002
EXPOSE 3128
STOPSIGNAL SIGTERM
CMD ["squid", "-N", "-f", "/etc/squid/squid.conf", "-d1"]
