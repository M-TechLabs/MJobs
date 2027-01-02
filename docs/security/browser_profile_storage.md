# Browser session directory admission (MJ-REQ-171)

Persistent browser profiles contain session data. New `browser-profile` roots
and selected named child directories are created explicitly with mode 0700.
This avoids the intermediate-directory default left by `mkdir(parents=True)`
when a named profile is selected.

On POSIX, both existing session-bearing levels must be real directories with no
group/other permission bits. The check runs during initialization and read-only
lookup, including manual authentication. Symlinks and junctions remain refused.
Existing profiles are never chmodded, deleted, copied, or changed to another
selection. A permissive profile is refused with `BROWSER_PROFILE_UNSAFE`;
manual-auth consumers retain their fixed unavailable/stale outcomes and do not
launch a browser. Filesystem failures are also reduced to that fixed error
without returning a private path.

Application/output ancestors retain their existing modes. The configured
selection stays pinned, the backup exclusion root remains `browser-profile`,
and read-only lookup of an absent profile creates no state. An unlabelled
profile can be pinned as default only after the same admission checks.

## Closed inventory

Before writing a selection, provisioning directories or taking the session
lock, MJobs enumerates the profile tree. It checks each directory before
descending. Only the selected name and MJobs lock/session/restore files are
allowed in a named profile's parent. The selected user-data directory admits
the MJobs metadata sidecar and its private temporary filename pattern,
`Default`, `Profile N` (one to nine decimal digits without leading zeros),
`Guest Profile` and `System Profile`. Subprofile matching is ASCII case
insensitive. All other components use exact names.

The path rules in `services/applications/browser_profile_inventory.py` admit
these entries only in their specified locations.

- Cookies in a subprofile or its Network directory, Login Data, Login Data For
  Account, Web Data, History, DIPS, declarative performance and shared dictionary
  databases, SQLite sidecars and the network migration marker.
- The pinned headless browser's cache indexes, blocks, no-vary-search files,
  code and graphics cache layouts, LevelDB control and numbered files for
  local/session storage, origin trials and shared protocol data, and empty
  UUID directories beneath blob_storage.

Unknown names (including a top-level Cookies file), wrong types, multiply
linked files, symlinks, junctions, reparse points and unreadable entries refuse
admission. The inventory reads metadata only. Windows uses private handle ACL
checks on files and directories. POSIX requires the current effective owner and
no group or other mode bits throughout. New Chromium versions, other browser
modes or more complex sites may produce unrecognised entries. Keep such a
profile untouched until the owner chooses a fresh private session. There is no
automatic fallback, migration or exception for old data.

MJobs headless launches minimise persisted diagnostics. Other Chromium launches
can leave `Default/chrome_debug.log`. For this exact file the Windows handle
check recognises Chromium's leading explicit denial of FILE_EXECUTE to Everyone
(S-1-1-0). This restriction grants no access. The owner and every grant must
still pass the normal private-file policy. Any further denial, different mask
or trustee, broad grant, link or unexpected log path causes refusal. Admission
never reads log contents or changes the ACL.

After confirmed exit the owned session compares Network,
its known files, Cache and Shared Dictionary against its pre-launch baseline.
Windows propagates changes on the cache roots to inherited grants. Structural
checks on those subtrees precede any rewrite. Only session-added capability
allow entries are eligible for removal. Subsequent admission still checks
every object, including cache descendants.

## Rollout and recovery

This is an intentional fail-closed change for existing permissive POSIX browser
profiles. Before rollout, the release owner should assess the modes of the
affected MJobs profile directories without reading cookie content. Sessions
with group/other access require an explicitly reviewed owner-side remediation
before reuse. Do not silently repair or discard an existing session to make a
test or release pass. There is no database migration or bulk permission rewrite.

A protected revert restores the previous admission behavior; it also restores
the previous privacy gap. The patch itself never rewrites stored session data.

## Verification and limits

The synthetic privacy regressions cover default/named creation under an open
umask, legacy and pinned refusal without mutation, directory type checks,
read-only behavior, storage-error sanitization, and replacement after creation.
Manual-auth entrypoint regressions assert that a permissive session cannot
launch a browser. Existing configuration, deadline, backup/recovery and
path-containment fixtures remain part of the focused regression suite.

The synthetic inventory test compares content hashes, identity, link and
reparse metadata, and Windows owner/group/DACL descriptors across refusal.
The headless loopback sign-in test requires a server-validated HttpOnly cookie
across three launches and a fresh interpreter, with one synthetic login.

These tests do not certify real sites, POSIX extended ACLs, hostile concurrent
ancestor replacement or permission changes after admission. Full MJ-REQ-171
remains PARTIAL. Merge, deployment and whole-requirement acceptance need
separate evidence.
