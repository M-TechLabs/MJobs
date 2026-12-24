# #80 / MJ-REQ-079 Company Sources provenance screenshots

Route: Companies → Sources, selected profile `fixture`, learned `Acme Cloud`
source card with **Recent discovery and company notes** open.

- Local URL: isolated synthetic loopback server started by the repo browser
  harness (ephemeral `127.0.0.1` port; mounted equivalent of the local
  development server; no external requests).
- Viewports: `1365x1000` (desktop) and `390x844` (mobile).
- Fixture: `persist_aggregator_origin_fixture` synthetic Remotive origin
  (public job id `1001`); review-only, external submission OFF.

Before: the card reports "No source-linked activity recorded." even though the
persisted `COMPANY_SOURCE_DISCOVERED` event carries `discovered_from`.

After: the same state explains "Discovered from Remotive job 1001." in the
normal Recent discovery list, with the raw persisted evidence still available
under View Evidence.
