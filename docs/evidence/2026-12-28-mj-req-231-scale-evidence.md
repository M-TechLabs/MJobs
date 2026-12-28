# MJ-REQ-231 / issue #232: scale evidence (PARTIAL)

Refs #232. Tested executable source: `136d422ed8cbef63a0a50b4a942702eae7496d89`.
This record is documentation only; its commit does not alter executable or verification inputs. The requirement says the application should comfortably handle the listed volumes without loading entire datasets into browser memory; it does not specify a numeric latency threshold. The following results do not establish a whole-product PASS.

## Exact run and environment

On 2026-12-28 UTC, sequential runs used the exclusive slot-1 lease, Python 3.12.10 with the live `prepare-worker-python.ps1` lock check and pip check, Playwright 1.63.0, the previously built web assets from the same source bytes (Node 27.0.0-alpha.0.0.0), and the disposable guarded PostgreSQL image `sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f`. Each used a separately seeded synthetic database and the higher profile. Commands, after setting `MJOBS_RUN_MJREQ231_HIGHER_VOLUME=1` and `MJOBS_MJREQ231_VOLUME_SLOT=slot-1`:

```text
.venv/Scripts/python.exe -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 10 -- .venv/Scripts/python.exe -m tools.verification.mj_req_231_volume_harness --profile higher --phase api
.venv/Scripts/python.exe -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 10 -- .venv/Scripts/python.exe -m tools.verification.mj_req_231_volume_harness --profile higher --phase browser
```

Both reported PASS with `database` and `sql_dialect` PostgreSQL; both owned containers were reported disposed and subsequently absent. Slot-1 was released at 04:49:22 UTC. Local raw logs are `H:/DEV/MJobs-campaign/handoffs/issue-232-136d422-postgres-20261228.log` (SHA-256 `144f109999fc4f2ab7ae0fecaae2bf2b18d62663fdb834b410e73862b019e33a`) and `H:/DEV/MJobs-campaign/handoffs/issue-232-136d422-browser-20261228.log` (SHA-256 `d8a8ac7eb942df85c257f4a9e0819d1a5d5405d305b0b5c462ad3bc280cc772b`). They are local evidence, not hosted CI.

## Criterion and observation matrix

| Requirement axis | Evidence from both seeded runs | Assessment and remaining limit |
| --- | --- | --- |
| Hundreds of thousands of historical postings | 250,000 postings with 25,000 jobs and the other volumes below. The jobs and graph paths ran on that database. | PARTIAL: seed count and exercised paths are proven; other posting-consuming views, filters and long-running operation are not covered. |
| Tens of thousands of canonical jobs | 25,000 jobs; API first two 40-row pages were disjoint and deterministic; browser made six jobs requests, saw 400 distinct IDs, and rendered 200 rows per page. | PARTIAL: first/second-page cycles were covered, not all filters, deep cursors, concurrency or other views. |
| Thousands of company sources | 5,000 sources across 1,000 companies; API two 40-row pages were disjoint and deterministic; browser observed 80 distinct IDs and 40 DOM rows. | PARTIAL: the tested source view is bounded for these pages; other source paths and distributions are not established. |
| Thousands of applications | 5,000 applications; API two 40-row history pages were disjoint and deterministic; browser observed 80 distinct IDs and 40 history DOM rows. | PARTIAL: application history is covered for these pages; other application modes and long histories are not. |
| Avoid loading entire datasets into browser memory | Three cycles of first/second-page navigation per jobs, application history and sources; post-GC JS heap spread was 684,216, 278,436 and 4,123,368 bytes respectively, each below the harness 4,194,304-byte workspace bound; session spread was 9,781,396 bytes below 12,582,912. Forced retained allocation was rejected by the check. Graph response was 301 nodes, 180 edges and `truncated=true`. | PARTIAL: JS heap spread is not total browser process memory or peak memory, and 301 is the server sentinel, not a claim that all records were displayed. The harness does not cover every workspace or an extended session. |
| Comfortable latency | API single page observations: jobs 0.3425 and 0.1858 seconds; application history 0.0335 and 0.0317 seconds; company-source first page 0.2387 seconds; graph 0.0658 seconds. | PARTIAL: these are individual local measurements, not browser interaction latency, p95/p99, concurrent load, or a specified acceptance threshold. No numeric latency PASS is claimed. |

The browser checks used headless Chromium against the built SPA and local API, with external requests blocked. The observed 4,123,368-byte sources spread is close to the harness limit and is one run, not a statistical stability claim. The test does not establish real provider performance, production deployment, recovery under concurrent ingestion, or all application paths. No real external submission was performed.

## Next safe work and gates

Assess uncovered ordinary paths, realistic distributions and duration, and establish an agreed measurable latency oracle before asserting the qualitative comfort criterion. Run any further heavy or browser volume work only under a fresh coordinated slot and admission checks. Independent review of the exact candidate, separately granted approved scan, live publication capacity and required PR gates remain outstanding; keep the issue PARTIAL and use `Refs #232` until every applicable criterion has evidence.
