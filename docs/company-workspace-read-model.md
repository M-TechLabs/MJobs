# Company workspace read model

`GET /profiles/{profile_id}/companies/{company_id}/workspace` provides a read-only
overview of persisted evidence for one career profile and company. It performs
no collection, scheduling, snapshot creation or restore.

## Scope and visibility

The profile and company must exist. Association requires explicit company
discovery/source enrollment for that profile, a profile-owned discovery request,
a profile-owned application, or a match at that profile's current version.
Missing and unassociated resources return `404` with
`COMPANY_WORKSPACE_NOT_FOUND`. The mounted application retains its usual
cross-site read protection.

Jobs are the company's current-profile matches, rendered through the current
canonical Jobs reader and default visibility policy. Hidden/not-interested jobs
and blacklisted companies are excluded before the 100-job limit. This endpoint
has no saved-search parameter and does not infer a saved search. Existing saved
search endpoints retain their own membership and closure policies.

Applications are scoped to the selected profile and company, including earlier
profile versions. Their milestones use the existing application tracking reader.
Company notes retain the current enrollment requirement and sequence ordering;
access through a match or application does not grant note-write authority.

Source state, quality and monitoring summaries reuse the current source view,
including review requirements and current authority checks. Domains include only
persisted verified methods. Discovery evidence exposes bounded allowlisted
metadata attributed to an explicit company source, not raw diagnostic payloads.
Display URLs in source quality and recent link samples omit credentials, queries
and fragments; raw link identity evidence remains outside this overview. Stored
source identity and quality calculations are unchanged.

## Snapshot meaning

All database reads borrow one owned `Store.read_snapshot()` connection. One
evaluation instant is used for source quality, source schedule learning, job
visibility evaluation and `source_snapshot.as_of`.

`source_snapshot.sha256` is the SHA256 of the JSON response excluding the
`source_snapshot` field, serialized with sorted keys, UTF-8, no ASCII escaping,
compact separators and finite numbers. It identifies that evaluated projection.
Current source quality contains age-derived freshness and window timestamps, so
the digest can change as evaluation time advances even without database writes.
The same persisted data at the same evaluation instant produces the same
projection digest.

The digest is not a database version, saved-history identifier, request key or
restore token. This read model has no snapshot/history mutation consumer.

## Overview limits

The inherited limits are 100 jobs, 100 applications, 100 company notes and 200
discovery-evidence entries. Verified domains are company scoped. The company
source listing (`sources` and `source_health`) is bounded to the first 100
company sources per page in deterministic (company name, source id) order.

The workspace accepts optional `limit` (integer 1-100, default 100) and `cursor`
(opaque continuation token, at most 512 characters) query parameters for that
page. The cursor is bound to the selected profile, company and deterministic
sort order. Invalid, malformed, empty, over-512-character or foreign-scope
cursors return `422` with code `COMPANY_WORKSPACE_SOURCE_CURSOR_INVALID`; a
cursor that points past the currently available sources (for example after
sources were removed) returns `409` with code
`COMPANY_WORKSPACE_SOURCE_CURSOR_OUT_OF_RANGE`. Omitting both parameters keeps
the original first-page request and its 100-source bound.

`source_listing` reports the applied `limit` and zero-based `offset`, the exact
company `total_count`, `has_more` when another page exists, `next_cursor` for
the next page (or `null` on the final page), and `truncated` when this response
omits any company source (`total_count` exceeds the returned source count). The
web workspace validates this envelope and provides previous/next source page
controls. Only the listed source objects are bounded: `jobs[].source_ids`,
discovery evidence and profile-event `source_id` attribution remain complete
for all company sources, including sources on other pages.
`source_snapshot.source_ids` lists the displayed source page, and the snapshot
digest covers that page's `source_listing` and sources. This overview is not a
complete history export; existing dedicated tracking readers remain available
for their full histories. No durable record is removed.

## Recovery provenance

The router and aggregate originate from archived commit
`2e6867e9745ab034858d1a90d58bde10e18b6024`. Integration adapts its persisted read
model to the current snapshot, Jobs, source and tracking contracts. Later
profile-history metadata and the separate workspace event-history/restore stack
are outside this slice.

This is a partial API foundation for `MJ-REF-021` (issue #391), specifically the
company-workspace aggregation criterion. It does not complete that criterion's
company-page UI or the separate generated-profile, history/undo and advisor
criteria. It preserves the existing domain/source contracts (MJ-REQ-059/067/078),
current source provenance/activity/quality (MJ-REQ-079/082/083), and scoped history,
notes and preferences (MJ-REQ-237/238/239/240). No acceptance status changes follow
from code presence. Company source pagination is a `Refs #232` slice of
`MJ-REQ-231` and leaves that requirement `PARTIAL`.
