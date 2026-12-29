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

From the bundle directory, use a new, unused tag for an approved build. For
example, use `27-3` if it is available. The large pool keeps using
`mtl-local-dind:27-2` until its image setting is changed separately.

```powershell
docker build -t mtl-local-dind:27-3 ./dind-image-27-2
```

The recipe uses the Docker Desktop resolver and the host-local registry mirror
and layer cache from `daemon.json`. Those HTTP registry endpoints must stay on
the local runner network.

## Tailnet gateway

The optional tailnet gateway remains a separate host-managed deployment.
Before adding its configuration to this bundle, verify that only the trusted
tailnet forwarder can reach either PROXY protocol listener and that direct
access outside that boundary is rejected. The peer allowlist depends on that
isolation because the listeners use addresses asserted by the forwarder.
