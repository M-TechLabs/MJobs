# Local user-testing guide

For a complete command-driven dry-run or a current installed-stack report,
see [Verify the platform](runbooks/VERIFY_PLATFORM.md). The explicit dry-run
executes discovery through browser validation and proves zero submissions.

## Application review in 1.0

Auto-submit is unavailable in MJobs 1.0. Greenhouse, Lever and Ashby each
score 80/100 for adapter confidence, below the required 96/100. A high job
match cannot compensate. Profile switches and source checkboxes save
preferences only. They cannot override the refusal.

In **Automation**, check the availability notice. In **Applications**, open
a prepared application and check that automatic submission is disabled.
Review the documents and answers yourself. For a real job, use the employer’s
site to submit manually if you choose. No live submission is part of this test.

## Start

Install/start Docker Desktop in Linux-container mode. In PowerShell:

```powershell
cd C:\Tools\Dev\MJobs
.\Start-MJobs.ps1
```

Open http://127.0.0.1:18700. First startup downloads/builds the images. The script
creates an ignored private `.env` atomically only when absent; existing
configuration and volumes are preserved. It waits for PostgreSQL, Redis, the
scheduler, all three worker queues, and the mock service. No separate
Node/Python install is needed
for normal use.
If an older `.env` lacks `MJOBS_CREDENTIAL_ENCRYPTION_KEY`, the launcher preserves
it and stops before Compose. Follow the [configuration recovery runbook](runbooks/WORKSPACE_MODE.md);
never replace a key that protected stored credentials.
For startup without opening a browser, add `-NoOpen`. Use `-NoBuild` only when
the current source has already been built.

For personal job-search operation, run `./Start-MJobs.ps1 -Personal`. The
launcher defaults to the separate `mjobs-personal` Compose project and port
18701, so its PostgreSQL, queue, documents and mock receipts do not share the
fictional verification project's volumes. Personal mode hides the demo and
rejects fictional discovery, preparation and mock submission at the API and
worker, including old queued fixture work. Public Greenhouse reads, matching,
factual document preparation and manual application links remain available.
Switching modes does not copy profiles or documents between projects. External
auto-submit remains disabled; this milestone is not a release-readiness claim.
The API and workers bind each fresh database to one operation mode and refuse a
mode flip. An older database with data but no binding is preserved and pauses
startup for explicit review; see the [workspace mode runbook](runbooks/WORKSPACE_MODE.md).

## Optional desktop watchdog (MJ-REF-027, opt-in)

For a local always-on setup you may explicitly run, in your own (non-admin) session:

```powershell
python -m tools.maintenance.desktop_watchdog run --project mjobs --port 18700
python -m tools.maintenance.desktop_watchdog status
```

It checks `/health` and `/ready` on loopback each interval and, on failure, restarts only
the allow-listed MJobs application services (api, worker, scheduler and the source,
company-discovery, ai and document workers) of that one Compose project, with exponential
backoff (30 s doubling to 10 min) and a cap of 5 consecutive restarts before it stops and
reports `gave_up`. A PostgreSQL or Redis outage (including the HTTP 500 `/health` returns when the database is down,
and the all-workers-missing readings Redis loss causes) triggers no restart and is reported as
`dependency_outage`; configuration/schema faults are reported while only genuinely missing workers are
restarted. Probes ignore system proxies and never follow redirects. One supervisor per user state directory is enforced by an OS file lock. State and the
last restart reason (fixed codes, no secrets) live in `%LOCALAPPDATA%\MJobs\watchdog`. Press
Ctrl+C to stop; the stack, Compose restart policies and `Set-MJobsUserStartup.ps1` are
unchanged. To start it at sign-in, add `-IncludeWatchdog` (default off, current user only, no elevation) to `Set-MJobsUserStartup.ps1 -Action OptIn`; it appends one hidden, detached line to the same owned Startup entry (optionally `-WatchdogPython`, `-WatchdogProject`, `-WatchdogPort`) and `-Action OptOut` removes the whole entry. A real Windows sign-in run of this path has not been performed (NOT_RUN).

## Try the full safe journey

1. Choose **Load fictional demo**. This creates a separate labeled profile and
   two fictional jobs; it does not replace your own profile.
2. Search for **Data**, select **Data Engineer**, and inspect the skill coverage,
   missing skills, source postings, retrieval time, and snapshot checksums.
3. In **Profile**, remove approval from SQL and save. Its fact becomes pending;
   matching and generated documents exclude it. Restore approval and save to
   include it again. Verification and approval are separate explicit controls.
4. Select the job and choose **Prepare documents**. The background worker creates
   resume and cover-letter PDF/DOCX downloads from eligible facts. Profile edits
   do not change existing files. Preparing again after an edit creates a new
   revision while retaining the old revision. Confirmed or active submissions
   cannot have their history replaced.
5. Choose **Run dry-run**. Check for the local **REVIEW_REQUIRED** state
   and the full set of required questions. The queue cannot confirm answers.
6. To test fictional confirmation, follow the one-time approval steps below.
   The final confirmation runs one local mock attempt. Check that the local
   receipt has a submission count of one.
7. Reload the page or restart the fictional workspace with `docker compose --profile fixture restart`. The selected profile,
   document revisions, application history, and receipt remain available.

### Saved answers and one-time approval

Every required application question needs one-time owner approval, including
**Name**, **Email**, **Phone** and **Country**. Saved answers, approved stories,
profile values and historical ordinary marks cannot answer them. There is no
marking action. Optional questions stay blank. File uploads and application IDs
carry no answers and still undergo their own checks.

Run a local mock preflight. Under **ATS question preflight**, choose **Review this
question** for each missing field, enter the answer and confirm it for this
application. Confirm repeated labels separately by field ID. The final
confirmation starts one local mock attempt. A change of form, profile, wording
or application requires fresh approvals. Each confirmation expires after two
minutes and is lost on restart. A queue worker cannot use it. Neither the
one-time answer nor a digest derived from it is recorded in the profile,
documents, operation queue or audit. Separate manually authored TXT exports
are saved documents and cannot include one-time drafts.

Only the owner may use the one-time approval screen. Agents, workers and
scripts must never imitate it. A program running under Dylan's Windows
account could forge the browser headers checked by the server. Stronger
verification is tracked in [issue #2259](https://github.com/M-TechLabs/MJobs/issues/2259)
for after 1.0.

The controlled CLI fixture named ordinary-only omits Country and its
dependent region. Its remaining questions also stop at review. CLI and
verification tools never send owner-screen headers.

## Use your own profile and real public listings

Choose **New profile** and enter your contact details and career facts. Use a
single skill name for a skill fact (for example, `Python`); other fact types can
contain factual experience statements. Supply evidence/source, confidence,
verification, and approval. Facts below confidence 80, unsourced facts, and
pending facts are excluded. No experience, qualification, or answer is inferred.

After saving and selecting the profile, use **Base resume files** in **Profile**
to store a PDF, DOCX, or UTF-8 TXT original up to 10 MiB. The local copy is
marked **STORED UNREVIEWED** and can be downloaded for a checksum-checked
readback. It does not extract, verify, approve, or use facts automatically;
enter and review career facts separately. Offline backup includes the uploaded
bytes and metadata together with the rest of the document volume and database.

In **Sources**, enter an employer's Greenhouse board token, such as the token
in its Greenhouse careers URL. Each source exposes its declared capabilities and
keeps independent poll interval, timeout, rate-limit, concurrency, jitter,
health, cooldown and provider-backoff policy. **Collect now** runs an immediate
bounded collection with a selected career profile.

To run discovery continuously, create one or more **Scheduled search profiles**
for the selected career profile. Give each search a name and desired titles,
remote preference, employment type, and either one source or all enabled
sources. The local scheduler evaluates each source independently, queues only
durable work when that source is due, and never receives external-network
access itself; the discovery worker remains the egress boundary. Pause/resume
is persistent. The Greenhouse board was verified live again on 2026-10-01.
Public listings can change.

### Find and review remote or Texoma IT jobs

1. Select your career profile. You can search before uploading a résumé or
   configuring an AI provider. Add and approve career facts when you want the
   match explanation to compare jobs against them.
2. Open **Sources** and find **Scheduled search profiles**. Use **Remote IT /
   Infrastructure** for fully remote work with Oklahoma residence eligibility.
   Use **Texoma Local IT / Support** for on-site and hybrid work in Durant,
   Denison, and Sherman. Review the editable titles and locations, then save
   each search separately. Both schedules start off.
3. Enroll an approved public job source. On the saved search, select an enabled
   source and choose **Collect** for that search. If a local employer has no
   supported source, use **Capture a job** in **Jobs** to save its official
   posting for manual review. Enter its reported location and work arrangement
   so it can appear in the local search.
4. Open **Jobs** and select the saved search. Check the posting source, location,
   freshness, and match explanation. Use **Save job** or **Hide job** to manage
   the queue. **Open employer application** opens the employer's own page for
   your manual review. Saved searches exclude postings recorded as closed, filled,
   expired, or removed. Choose **All jobs** to review their stored records. Use
   **Posted within** when you want to apply a posting-age limit.
5. For recurring discovery, enable the schedule and save its cadence. An
   optional local time window can cross midnight, such as 22:00 to 06:00 in
   `America/Chicago`. In **Activity → Search History**, review completed and
   failed runs and use **Review jobs** to reopen the corresponding search.

Collection performs bounded public GET requests, preserves native posting IDs
and raw snapshots, and records health/backoff. Repeated clicks and scheduler
ticks cannot override cooldown, active-operation deduplication, or provider
backoff. After profile edits, **Refresh matches** recalculates stored jobs
without contacting the provider.

Live matching measures coverage of detected skill mentions. It does not prove
mandatory requirements or overall suitability. Missing salary/remote data stays
unknown. Distinct native posting IDs remain separate even when titles match.

Real jobs support factual document preparation and an **Open employer
application** link. Their tracker entry is `PREPARED`, labeled **Manual only**.
Submit through the employer's own site yourself if you choose. This milestone
has no real submission implementation or enablement control; server-side gates
also reject attempts to run the mock adapter on real applications.

## Diagnostics and recovery

`docker compose ps` reports health for every long-running service. The API uses
`/ready`, so a running process is unhealthy when its database, Redis, scheduler,
required workers, or fixture mock is unavailable. Each worker checks its own
container registration, queue, live process and fresh heartbeat; the scheduler
checks its last successful tick. The one-shot migration service has no ongoing
health check. Allow startup and heartbeat grace periods before diagnosing an
unhealthy service, then inspect that service's bounded logs. Health probes do not
restart containers or delete data.

**Activity** shows database/queue/worker readiness and, in fictional verification
mode, mock readiness. Durable operation
states. Failed, blocked, and cancelled work stops UI polling and displays an
error category. Cancellation is available before a submission reservation;
an uncertain or reserved submission requires reconciliation instead of retry.
An interrupted browser before submission becomes `REVIEW_REQUIRED`.

If Docker is stopped, start it and run the startup command again. Inspect
`docker compose logs --tail 80 api source-worker document-worker worker` when
an operation fails. `SOURCE_COOLDOWN` and `SOURCE_BACKOFF` mean wait for the
recorded policy time; `DOCUMENT_NO_APPROVED_FACTS` means approve and verify at
least one sourced fact. `DOCUMENT_PROFILE_CHANGED` means prepare again from
the current profile. Do not delete volumes to retry; they contain local data.
For an offline PostgreSQL/document backup, including uploaded base resumes,
and a tested fresh-project restore,
follow the [local backup runbook](runbooks/LOCAL_BACKUP.md). It preserves the
original project and refuses an occupied restore target.

## Guarded offline database migration

For a populated database with a pending reviewed Alembic upgrade, use the matching
reviewed checkout and migrate image. Keep PostgreSQL running; explicitly stop the
API, scheduler, every worker and migrate service first (also mock in fixture mode),
as described in the [backup runbook](runbooks/LOCAL_BACKUP.md). Retain exclusive
operator control: do not start writers until validation succeeds.

Choose a **new** archive beneath an existing private, current-user-owned directory
outside this checkout; the command refuses unsafe permissions or an occupied path.
From the repository root, using the actual project name, run:

```powershell
.venv\Scripts\python.exe -m cli.guarded_migration --project <project> --archive <new-private-archive>
```

The command creates and verifies a full backup with PostgreSQL17 native tools,
then internally passes a fresh target-bound, one-use receipt to migrate. Do not
copy/reuse receipts or supply secrets on the command line. Required schema and
workspace identity are checked before runtime credentials are published. A failed
command preserves the archive and leaves writers stopped for inspection; it never
automatically restores, deletes or recreates the source database. Keep the backup
and private configuration; recovery is a separate reviewed operator action. Fresh
catalog-proven empty bootstrap and validated already-current provisioning remain
supported; a populated pending upgrade cannot bypass this guarded path.

## Required application and source acceptance

The required synthetic connected-acceptance job runs
`tests/browser/test_full_application_e2e_213.py` after building the production
web app. This follows fictional Job B through scoring, generated documents,
answer review, a validated dry-run, one explicitly approved mock submission,
and database reopen. It uses temporary SQLite storage and the local mock ATS;
no real employer application is submitted.

`tests/unit/test_source_adapter_contract_223.py` applies the same read-only
contract assertions to every registered source adapter: stable job identity,
normalized descriptions, valid URLs, dates or explicit missing-date values,
and safe handling of missing fields. WWR links must retain the exact official
HTTPS origin; deceptive hosts, credentials, nonstandard ports and ambiguous
control characters produce an unavailable application link.

Optional live WWR and Remote OK checks run only when
`MJOBS_ENABLE_LIVE_TESTS=1`. Otherwise they are reported as skipped / NOT_RUN,
not as successful public-source checks. Provider failures must remain visible;
never bypass their rate limits or repeat them until they happen to pass.

## Executable verification

Development checks use the pinned Python environment and installed Playwright
Chromium. On this managed Windows session, SQLite tests require writable temp
paths under the project:

```powershell
$env:TEMP = Join-Path (Get-Location) 'outputs\test-tmp'
$env:TMP = $env:TEMP
New-Item -ItemType Directory -Force $env:TEMP | Out-Null
.venv\Scripts\python.exe -m pytest -q tests/unit tests/integration
.venv\Scripts\python.exe -m tools.verification.catalogue
.venv\Scripts\python.exe -m cli.ui_e2e --evidence outputs/ui-proof.json
# Recovery intentionally requires a separately launched mjobs-fixture-<12 hex>
# project and its explicit port; never target personal data.
```

The Compose image build runs frontend tests, strict TypeScript checking, and a
production Vite build under pinned Node 24. Host development checks also use
`npm --prefix apps/web test -- --run` and `npm --prefix apps/web run build`. Live source
verification is opt-in with `python -m cli.public_source_probe --tenant <token>
--evidence outputs/public-source.json`; it respects the persisted cooldown.
Browser readback can select that exact source/profile with
`python -m cli.ui_source_readback --baseline outputs/public-source.json --evidence outputs/public-browser.json`.

## Limits of this milestone

- Local single-user testing only; the API is bound to loopback and has no
  multi-user authentication or authorization. Personal data remains in ignored
  local database/document/browser volumes. Do not publish those volumes.
- Configured Greenhouse boards support live public read-only collection. Remotive,
  RemoteOK and We Work Remotely adapters also exist; each provider needs separate
  live verification. Company discovery, source enrollment, deduplication and
  recurring scheduling have implementation and controlled tests; their complete
  connected live-source acceptance remains open.
- Deterministic tailoring preserves approved facts, records provenance and supports
  explicit fact selection, contact headers, comparisons and reviewed adjustments.
  Resume import and additional document workflows exist. Full document-quality and
  AI-provider acceptance remains open; no paid AI call is required for the tested
  deterministic journey.
- Real applications support manual preparation and user-reported tracking. Live
  Greenhouse/Lever browser filling and submission are not verified. External
  submission stays OFF; mock confirmation proves only the controlled fixture.
- A normal generation failure/cancellation removes its uncommitted files. A
  process kill can leave unreferenced files in the local document volume; no
  automatic retention/garbage-collection policy is implemented yet.
- Public GitHub Actions run reviewed CI and synthetic checks independently. A missing,
  failing, or incomplete hosted check is not a PASS; local validation alone does not
  establish full release or catalogue acceptance. Paid hosted AI review is unavailable; DeepSeek Flash High is the accepted independent AI reviewer.

The full requirement catalogue is preserved. These limits are delivery scope,
not deleted requirements.

## Companies/Sources controls and activity retest
Once the normal local runtime is healthy, use the existing VS Code live-feedback task and open **Sources**. Learned company sources and manually configured public boards are separate sections. An empty learned-source section is not evidence that there are no jobs. Source counts reflect explicitly linked postings; Relevant Jobs counts current-version profile match records, not eligibility.

For an existing learned source, toggle Pin/Unpin, Disable/Enable and Watch/Unwatch, then reload and inspect the saved state. Review **Recent discovery** for recorded enrollment/import messages and **View Evidence** for the bounded underlying metadata. Missing history is not inferred. Run Now, Rediscover, Verify, Edit and next-check scheduling remain unavailable in this view.

The regression test `python -m unittest tests.browser.test_company_source_view -v` runs this flow with synthetic data after `npm run build --prefix apps/web`; it does not use a personal browser profile or submit applications. Private `outputs/live-feedback/**` files must remain outside Git history. The workstation Docker Linux engine was unavailable during the October 2 verification; hosted Compose success does not establish local runtime readiness.


## Activity notifications and browser session defaults

Set `MJOBS_NOTIFICATIONS_ENABLED=1` in the private Compose environment to display
in-app activity notifications; `0` (the default) hides them. Recreate the API
container after changing its environment. The signed-in workspace reads the
active profile's operations every 15 seconds, with one bounded request at a time.
Changing profiles or leaving the page cancels its pending read. The panel shows
at most five recent terminal outcomes, supports dismissal and muting for the
current visit, and uses fixed descriptions without raw errors, document text or
credentials. A failed read retains the last visible result and shows a retry
message. It does not use email, push delivery or browser notification permissions.

`MJOBS_BROWSER_PROFILE=default` selects the browser session label for new
application sessions. A label starts with a lowercase letter and contains up to
32 lowercase letters, digits or hyphens; Windows reserved device names are
rejected. Recreate application services to load a changed default. Each
application still has its own isolated cookie directory. Its first launch pins
the selected label in a small, nonsecret versioned manifest; later environment
changes cannot redirect its sign-in or retry to a different session. Existing
unlabelled browser directories retain their original location. Corrupt manifests
and path aliases fail closed. The current persistent sign-in consumer is the
controlled fixture browser; this configuration does not add real-provider
sign-in capability or enable external application submission.

`GET /settings` reports notification enablement and the browser label for new
sessions without revealing local paths or credentials. Portable search-settings
import does not change these deployment settings or existing session selections.

### Optional worker quiet hours

Set `MJOBS_DOCUMENT_WORKER_QUIET_HOURS`, `MJOBS_HIGH_CPU_QUIET_HOURS`, or
`MJOBS_BROWSER_COLLECTION_QUIET_HOURS` (scheduled browser discovery and queued
browser-collection diagnostic reruns) in `.env` to a
JSON object with `enabled`, `time_zone` (IANA name), `start_local` (`HH:MM`),
and `end_local` (`HH:MM`), for example
`{"enabled":true,"time_zone":"America/Chicago","start_local":"22:00","end_local":"07:00"}`.
Compose passes `MJOBS_BROWSER_COLLECTION_QUIET_HOURS` through unchanged when set
on the shared `x-runtime` environment anchor; when unset it remains absent, so
browser collection quiet hours are disabled. Compose sets
`MJOBS_DOCUMENT_WORKER_QUIET_HOURS`, `MJOBS_APPLICATION_BROWSER_QUIET_HOURS`,
and `MJOBS_HIGH_CPU_QUIET_HOURS` on the same anchor (`worker`, `source-worker`,
`ai-worker`, `document-worker`, and `scheduler`), defaulting omitted variables to
an empty string (`""`) so every outbox dispatcher and worker claimer shares each
policy.
Unset, empty (`""`), or `{"enabled":false}` keeps immediate dispatch for document
high-CPU, and application-browser policies; browser collection must be unset or
explicitly disabled with `{"enabled":false}`. An explicitly empty browser value
is passed through and fails closed. During an
active `MJOBS_BROWSER_COLLECTION_QUIET_HOURS` window configured scheduled browser
discovery and queued `BROWSER_COLLECTION_DIAGNOSTIC` reruns remain `QUEUED` without
spending an attempt or lease. A diagnostic rerun revalidates its parent and source
when claimed after the window; manual `DISCOVER` and interactive `MANUAL_AUTH` stay
eligible. During an active `MJOBS_DOCUMENT_WORKER_QUIET_HOURS` window `PREPARE`,
`RESUME_EXTRACT_QUEUED`, and `UPLOADED_RESUME_COMPARE_QUEUED` remain `QUEUED`
until the window ends, while during an active
`MJOBS_APPLICATION_BROWSER_QUIET_HOURS` window Chromium-backed
`APPLICATION_DRY_RUN` and `APPLY_MOCK` remain `QUEUED` (HTTP-only
`APPLICATION_FORM_REVIEW` stays eligible). During an active
`MJOBS_HIGH_CPU_QUIET_HOURS` window `PREPARE`, `RESUME_EXTRACT_QUEUED`,
`UPLOADED_RESUME_COMPARE_QUEUED`, and every `AI_EVALUATE_QUEUED` operation
remain `QUEUED` until the window ends, including remote-configured provider work,
not only local-model inference; the document policy stays an independent
deferral. Nonempty malformed values fail closed only for each option's own
queued kinds. Recreate `worker`, `source-worker`, `ai-worker`, and
`document-worker` after changing `.env`.

### Optional AI spend, rate and shared-admission controls

Compose forwards these optional settings through the shared `x-runtime`
environment anchor to the API, `ai-worker` and the other runtime workers, and
`.env.example` documents their safe defaults. Defaults reproduce current
behavior: empty budget maps and rate limits, warning threshold `0.8`, rate
window `60` seconds, and `MJOBS_AI_SHARED_ADMISSION_REQUIRED=false` (process-local
admission). They never enable a provider, authorize paid calls or enable
external application submission.

- `MJOBS_AI_TASK_BUDGETS_USD` and `MJOBS_AI_PROVIDER_BUDGETS_USD` are JSON
  objects mapping task or provider names to positive USD ceilings, for example
  `{"job_scoring": 5.00}` or `{"openai-compatible": 10.00}`. Leave unset or empty
  to disable the ceiling. `MJOBS_AI_BUDGET_WARNING_THRESHOLD` is a finite
  fraction strictly between `0` and `1`; crossing it emits an advisory
  `AI_BUDGET_WARNING` for the configured scope, and a ceiling stops the next
  call before transport. Unknown cost provenance stops the scoped process-local
  budget instead of counting as zero.
- `MJOBS_AI_RATE_LIMIT_GLOBAL`, `MJOBS_AI_RATE_LIMIT_OPENAI_COMPATIBLE` and
  `MJOBS_AI_RATE_LIMIT_AZURE_OPENAI` accept positive integer request counts per
  window; unset or empty leaves the corresponding limit unlimited.
  `MJOBS_AI_RATE_WINDOW_SECONDS` is the positive finite window length in
  seconds (default `60`). Without shared admission these limits apply
  independently in each process.
- Setting `MJOBS_AI_SHARED_ADMISSION_REQUIRED=true` enforces concurrency, rate
  and configured task/provider budgets through the migrated durable database
  ledger shared by API and worker processes. It requires the database URL
  supplied by the Compose runtime credential file and a fully migrated schema;
  an unavailable or unmigrated ledger fails closed. Otherwise leave it `false`.

Recreate the API, AI worker and other runtime services with
`docker compose up -d` after changing `.env`; restart native processes to reload
their environment. See the [provider area](../services/ai/providers/AREA.md) for
settlement, warning and blocked-hold semantics, including
`python -m cli.ai_budget_disposition` for explicit operator disposition.
