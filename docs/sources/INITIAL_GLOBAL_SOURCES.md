# Initial global source targets — MJ-REQ-017 reconciliation

**Requirement:** MJ-REQ-017 / issue #18
**Baseline:** current `main` at `b25defc9df647e168befbaf5b8b49bf1990691d6`
(2026-12-24 UTC)

This record reconciles the nine desired initial integrations, the public sources
discovered during implementation, and the future-provider extension architecture.
It does not grant collection permission, replace provider evidence, or claim
parent acceptance. Supported means the bounded public adapter is registered and
tested with synthetic fixtures; historical receipts remain scoped evidence, not a
new live-provider check.

Machine-readable source data and consistency checks live in
`tests/fixtures/mj_req_017_initial_sources.json` and
`tests/unit/test_mj_req_017_initial_sources.py`.

## Nine initial targets

| Provider | Child issue | Current disposition | Registered / capabilities | Evidence and pending work |
| --- | --- | --- | --- | --- |
| Dice | MJ-REQ-017.S01 / #302 | Manual, ephemeral preview only | Not registered; `MANUAL` + `DISCOVERY` declaration only | [Dice preview](DICE.md); `docs/evidence/2026-12-13-mj-req-017-s01-dice-preview-acceptance.json` |
| We Work Remotely | MJ-REQ-017.S02 / #303 | Supported public RSS feed | Registered; `FEED` + discovery, job detail, remote metadata, application redirect | `services/discovery/sources/wwr.py`; `docs/evidence/2026-10-06-we-work-remotely-job-source-adapter.json` |
| Wellfound | MJ-REQ-017.S03 / #304 | Blocked; no documented permitted public API/feed | Not registered; all capabilities false | Blocked evaluation PR #1963 pending integration |
| HiringCafe | MJ-REQ-017.S04 / #305 | Blocked by terms and absent public API/feed | Not registered; all capabilities false | [HiringCafe evaluation](HIRINGCAFE.md); `docs/evidence/2026-12-23-mj-req-017-s04-hiringcafe-evaluation.json` |
| Working Nomads | MJ-REQ-017.S05 / #306 | Blocked; terms/API permission question | Not registered; all capabilities false | Blocked evaluation PR #1970 pending integration |
| Remote Rocketship | MJ-REQ-017.S06 / #307 | Explicit fictional sandbox preview only; live paid API disabled | Registered only with `sandbox_preview=true`; `MANUAL` + `DISCOVERY`; default enrollment refuses | `services/discovery/sources/remoterocketship.py`; blocked/live boundary PR #2006 pending integration |
| Remote OK | MJ-REQ-017.S07 / #308 | Supported public JSON feed | Registered; `PUBLIC_JSON` + discovery, job detail, salary, remote metadata, application redirect | `services/discovery/sources/remoteok.py`; `docs/evidence/2026-10-06-remote-ok-job-source-adapter.json`; `docs/evidence/2026-12-20-mj-req-017-remoteok-inventory.md` |
| Remotive | MJ-REQ-017.S08 / #309 | Supported public JSON feed | Registered; `PUBLIC_JSON` + discovery, job detail, salary, remote metadata, application redirect | `services/discovery/sources/remotive.py`; `docs/evidence/2026-10-06-remotive-job-source-adapter.json` |
| Built In | MJ-REQ-017.S09 / #310 | Blocked; no documented outbound public API/feed and terms restrict automation | Not registered; all capabilities false | [Built In evaluation](BUILTIN.md); evaluation update PR #1986 pending integration |

No initial provider declares `DIRECT_APPLICATION` or `APPLICATION_STATUS`; all
real external application submission remains outside source collection and off.

## Public sources discovered during implementation

| Provider | Requirement / issue | Disposition | Registered / capabilities | Evidence |
| --- | --- | --- | --- | --- |
| Arbeitnow | MJ-REQ-017.F07 / #317 | Supported one-page European public JSON feed | Registered; `PUBLIC_JSON` + discovery, remote metadata, application redirect | [Arbeitnow](ARBEITNOW.md); `docs/evidence/2026-11-14-arbeitnow-acceptance.json` |
| USAJOBS | MJ-REQ-017.F06 / #316 | Supported bounded recent federal IT announcements | Registered; `PUBLIC_JSON` + discovery, application redirect | [USAJOBS](USAJOBS.md); `docs/evidence/2026-11-13-usajobs-source.json` |
| YubHub | Discovered public backend jobs source | Supported bounded public JSON | Registered; `PUBLIC_JSON` + discovery | `services/discovery/sources/yubhub.py`; `tests/unit/test_yubhub_source.py` |
| TestedRecruits | Discovered employer-board HTML source | Supported bounded public HTML | Registered; `PUBLIC_HTML` + discovery | `services/discovery/sources/testedrecruits.py`; `tests/integration/test_testedrecruits_source.py` |
| Configured browser collection | Trusted-origin browser discovery | Opt-in bounded rendering only | Registered only with trusted worker configuration; `BROWSER` + discovery | `services/discovery/sources/browser.py`; `tests/unit/test_source_adapter_contract_223.py` |
| Configured accessibility/DOM collection | MJ-REQ-018 rung 7 / #19 | Opt-in bounded accessible-semantics interpretation | Registered only with trusted worker configuration; `ACCESSIBILITY` + discovery | `services/discovery/sources/accessibility_dom.py`; `docs/evidence/2026-12-24-mj-req-018-accessibility-dom-stage.md` |

Greenhouse and Lever remain supported employer-board adapters, not global
alerts feeds. No source adapter performs an application submission.

## Future-provider architecture

LinkedIn (#311), Indeed (#312), ZipRecruiter (#313), Glassdoor (#314) and
Monster (#315) remain blocked and unregistered. Their point-in-time assessment
is recorded in `docs/evidence/2026-12-06-aggregator-source-breadth.json`;
individual blocked-evaluation documentation is pending in PR #2011. Government
and niche-board extension examples are the registered USAJOBS and Arbeitnow
adapters above.

Future adapters are admitted without editing the core registry through the
immutable `SourceAdapterRegistry` extension module selector
(`MJOBS_EXTENSION_REGISTRY_MODULE`), remaining opt-in and runtime-configured
through API/worker registry snapshots. `tests/unit/test_mj_req_017_future_admission.py`
proves valid extension admission through the API, fail-closed malformed or
reserved declarations, rejection of unsupported application-submission
capabilities, connected multi-source collection, and persistence/readback after
a store restart. No anti-bot, proxy, credential, or submission workaround is
part of any adapter.

## Remaining parent gaps

MJ-REQ-017 remains **PARTIAL** until the coordinator reconciles the following:

1. Merge the pending provider evaluations (#1963 Wellfound, #1970 Working
   Nomads, #1986 Built In, #2006 Remote Rocketship, #2011 future providers) and
   reconcile their exact-head evidence.
2. Owner permission/contract decisions for Wellfound, HiringCafe, Working
   Nomads and Built In; no permitted unauthenticated public collection contract
   is established for them.
3. Owner decision and credentials/subscription for live Remote Rocketship
   access, including its terms limits on caching and historical retention.
4. Coordinator confirmation that the evidenced supported, manual-preview and
   blocked dispositions satisfy the unchanged parent requirement, followed by
   the canonical acceptance record update and issue closure.
