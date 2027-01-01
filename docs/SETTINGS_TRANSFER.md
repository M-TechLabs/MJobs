# Settings transfer

In Profile, download settings JSON, select it on the target installation, review
the category counts, and confirm replacement of the selected profile's settings.
Career facts, documents, credentials, source history, and application history are
outside this transfer.

The version 2 document transfers saved-search criteria, discovery schedules, and
public source configuration. Each `scheduled_search` automation rule references
a saved search by name and has a boolean `enabled` plus an integer
`interval_seconds` from 300 through 604800. These are the existing durable
discovery schedules; they cannot submit applications. The search and its source
must also be enabled before the scheduler can enqueue discovery.

Each source association carries `source_ids` and a `sources` list with canonical
`id`, `provider`, `tenant`, `enabled`, `poll_interval`, `concurrency`,
`request_timeout`, `rate_limit`, and `jitter_seconds`. Admission reuses the source
configuration validator without provider traffic. Missing sources are created
in the same transaction as profile replacement. Existing shared sources must
match every imported policy field, so an import never overwrites their settings
or affects another profile. Review a mismatch in Sources before trying again.

Version 2 defines schedules only in `automation_rules`, avoiding duplicate
definitions. Version 1 files are migrated when you confirm import; per-search
`scheduler` fields and automation rules are accepted, and when both occur they
must agree. Re-export produces version 2 without changing the schedule. Files
with only source IDs require those sources to exist on the target. Unsupported
versions are rejected; changing a version number by hand is not a migration.

Invalid rules,
unknown fields, missing sources, policy conflicts, and malformed search criteria
reject the entire import. No partial source creation or profile replacement is
committed. Re-export after import or reload to verify the saved configuration.

When an imported saved search has the same name as a search already owned by
the target profile, replacement keeps that owned search identity. Queued
campaign snapshots and run-history lineage stay attached to the same saved
search, and any stale queued operation is fenced when the imported effective
campaign configuration differs from its snapshot. Searches owned by other
profiles are never matched or changed.

If replacement removes or renames a campaign saved search that still has a
queued source-bound manual run, the stale run fails closed as
FIXTURE_SEARCH_NOT_FOUND with its pinned campaign/profile snapshot history
preserved for readback.

When an import restores a campaign's old display name, the target profile's
durable import and run-history identities for that name are reused instead of
creating a new saved-search identity or borrowing the renamed campaign's
pinned runs. Restored campaigns therefore keep version lineage readable after
reopen while other profiles and previous pinned snapshots stay isolated.
Saved-search identities that were deleted are never reused: a deletion
tombstone excludes that ID from historical recovery, and the restored search
receives a fresh editable identity instead.


Deployment environment controls such as notification enablement and the default
browser-profile label are outside portable search-settings transfer. They are
validated on process startup and retained in version-3 backup runtime snapshots
for manual review. Importing search settings cannot switch an application's
pinned browser session or transfer its cookies.
