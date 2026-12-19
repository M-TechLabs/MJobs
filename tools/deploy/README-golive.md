# Go-live deploy helper status

`python -m tools.deploy.golive --plan --sha <full-sha>` prints a read-only
operator checklist. `--rehearsal` stages a release from `git archive`, applies
owner-only ACLs, checks the tracked compose hashes, renders Compose, creates the
copy project's stopped migration identity, and starts only an explicit app
service list. It always attempts project-scoped cleanup and emits JSON when
`--evidence` is supplied. The copy uses a unique `mjobs-golive-copy-*` project,
a caller-selected port and the protected env file; the secret values are never
printed.

This first implementation is **not approved for a Docker rehearsal or live
deployment**. The rehearsal has not yet been integrated with the repository's
fixture lease/watchdog and does not yet restore a fresh backup of live data,
run the guarded migration against that restored database, or prove post-run
cleanup ownership. `--deploy` deliberately refuses to run. In particular,
parsing helpers and the plan output are not preflight evidence: exact-SHA
GitHub checks, image identity, updater state, live endpoints, queues, backup
freshness/restore proof, DB census, six-hour rate limit, rollback R1/R2, and
stateful service/container ID checks still need an end-to-end controller and
an isolated restored-data rehearsal before production use.

The tests cover output parsing, exact-SHA/image matching, baseline/data-bearing
classification and copy-proof gating, including regressions for the icacls,
psql, redirect and absent-migrate-container cutover failures. The Copilot inline
completion workflow was not available through this dispatched worker's tools;
the implementation was authored directly and locally reviewed. No live stack,
updater, network, Cloudflare setting, or external submission setting was
changed.
