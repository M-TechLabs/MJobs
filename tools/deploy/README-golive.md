# Go-live deployment entrypoints

`infra/deploy/windows/deploy_sha.ps1` is the canonical guarded deployment
script. Its `-DryRun` mode is read-only and emits a sanitized plan; deployment
execution requires the protected host, owner-only inputs, exact-SHA checks, and
the required backup and restore evidence. Use an explicit `-PythonExe` path.

`python -m tools.deploy.golive --plan --sha <full-sha>` remains a deprecated,
read-only outline for compatibility. Its former `--rehearsal` and `--deploy`
modes have been removed so it cannot act as a second controller. The guarded
PowerShell script expects `restore-proof.json` to bind the SHA-256 of the exact
backup `manifest.json` using `archive_manifest_sha256`, with `result: PASS`.
For a data-bearing database, the same protected proof file must also include
`database_mode: data-bearing`, `target_sha`, and PASS values for
`restore_result`, `migration_rehearsal`, and `lossy_migration_rehearsal`.

No Docker rehearsal or live deployment is part of script unit validation.
R2 restore uses the candidate image's local-backup tooling; that cross-version
path still requires a separately authorized isolated-copy rehearsal before it
can be considered operationally proven.
