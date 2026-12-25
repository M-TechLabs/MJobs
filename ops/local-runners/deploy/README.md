# Local runner deployment bundle

[Runner operations runbook](../../../docs/runbooks/LOCAL_RUNNER_OPS.md)

Keep the relative layout when staging these files in an approved deployment
directory. Compose project `mjobs-runner-ops` runs Zoomies, Prometheus and Grafana.
Its images must already be available locally because the pull policy is `never`.
The Docker engine must have the host-managed runner network
`mjobs-main-integration-runners`. Zoomies uses that network for its runners,
while the controller, Prometheus and Grafana use the Compose project's default
network. Runner pools and GitHub App registration are configured separately.

The 2026-12-25 snapshot replaced a stale “STAGED DELTA ONLY” comment. Read-only
Docker inspection confirmed the live controller image
`ghcr.io/eyupio/zoomies:v1.4.8`, the runner network setting and the Compose
project and service labels. Compose settings were copied as deployed.

## Local secrets and persistent state

Keep `private/` local and access-restricted. Supply these inputs from approved
host storage before deployment.

| Input | Where it is used |
| --- | --- |
| `private/zoomies-local-tls/certificate.pem` | Zoomies serves this certificate. Prometheus trusts it for the `zoomies` scrape target. |
| `private/zoomies-local-tls/private-key.pem` | Zoomies uses the matching TLS private key. |
| `private/prometheus.token` | Prometheus reads the Zoomies metrics bearer token through the Compose secret. |
| Zoomies bootstrap password | Keep it in host-local `private/` for operator bootstrap. This Compose file has no bootstrap password mount. |
| Zoomies encryption key | Keep recovery material in host-local `private/`. The running controller reads `/var/lib/zoomies/encryption.key` from the named volume `mjobs-runner-ops-zoomies`. Restore that key with its matching Zoomies database when recovering an existing deployment. |

Preserve the named volumes during a deployment or rollback. Keep certificates,
credentials, databases and backups out of Git. The controller mounts the host
Docker socket, and Grafana exposes an anonymous Viewer on a loopback-only port.
Keep the published ports bound to loopback.

From the deployment directory, `docker compose config --quiet` validates the
Compose model without starting services. It does not validate credentials or
connectivity. For an approved deployment of an already provisioned host, run
`docker compose up -d` there and follow the runbook checks.

## Large-pool Docker daemon image

From the bundle directory, the following builds the live recipe. Build only as
part of an approved image change and use a new tag for recipe updates.

```powershell
docker build -t mtl-local-dind:27-2 ./dind-image-27-2
```

The recipe uses the Docker Desktop resolver and the host-local registry mirror
and layer cache from `daemon.json`. Those HTTP registry endpoints must stay on
the local runner network.

## Optional tailnet gateway

The [NGINX template](tailscale-dashboard-gateway/nginx.conf) is deployed
separately from Compose. Render it outside the checkout. Set both
`server_name` entries to the actual tailnet hostname. Mount a locally supplied
`runner-ops-allowlist.conf` at `/etc/nginx/runner-ops-allowlist.conf` with
explicit `allow <address>;` directives for approved devices. Keep the final
`deny all;` in the template. The include must exist for NGINX to load the
configuration.

Verify the trusted Docker Desktop publishing gateway address in
`set_real_ip_from` before use and preserve the PROXY protocol boundary. Attach
NGINX where it can resolve `zoomies` and `grafana`. Mount the trusted Zoomies
origin certificate at `/etc/nginx/zoomies-origin.pem` so the gateway verifies the
`zoomies` upstream. Keep the actual hostname, allowlist and certificate local.
