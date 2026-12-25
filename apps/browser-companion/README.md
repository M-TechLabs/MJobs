# MJobs Browser Companion (MV3 preview)

This separately built Chrome/Edge extension captures a bounded job listing only after the user presses **Capture current page**. It reads a page's `JobPosting` JSON-LD and, when that is absent, text the user selected. It displays fields for review, checks for a unique exact title/company match in saved MJobs jobs, and can save a reviewed capture through `POST /jobs/manual`. The manual capture API stores the page as user-entered, unverified source data and does not fetch the employer URL. After the user loads and reviews a selected profile's contact values, the companion can fill individually selected, blank standard contact fields on the active page. After an exact saved-job match, the user can also review/edit the saved resume workspace and preview a read-only cover letter from approved profile facts as described below.

The local connection is limited to `http://localhost` or `http://127.0.0.1`. On **Connect**, the browser asks for the chosen local host permission. The extension stores the backend origin and selected profile ID; it stores no API token, captured page text, documents, cookies, or employer credentials. Only after the user opts in to offline name fill (below) does it keep the allowed name fields, in the extension origin's own IndexedDB, never in chrome.storage. Contact details are requested only when the user presses **Load profile contact details**, reduced to an allowlist in memory, and displayed for editing and per-field selection before use. A pending capture retry uses only a temporary page-data fingerprint and request key in browser session storage. The companion reads only counts from the profile document library. Page text and URLs are untrusted and reviewed before a save; secret-like URL query keys and path values and fragments are removed before sending a page URL to MJobs.

## Build, test, and package

From the repository root:

```powershell
npm --prefix apps/browser-companion test
npm --prefix apps/browser-companion run build
& 'C:\Tools\Dev\MJobs\.venv\Scripts\python.exe' 'apps/browser-companion/package.py'
```

The build creates `apps/browser-companion/dist/`, an unpacked extension containing only the runtime manifest and assets. Packaging creates `dist/mjobs-browser-companion.zip`. No dependency install or web app build is needed.

## Local install and update

1. Run the build command above.
2. In Chrome, open `chrome://extensions`; in Edge, open `edge://extensions`.
3. Turn on **Developer mode**, choose **Load unpacked**, and select `apps/browser-companion/dist`.
4. Pin the MJobs Browser Companion toolbar action. Click it on each page you want to capture or assist with to grant temporary active-tab access; then press **Capture current page** in the panel. Connect to the local MJobs API and select a profile only when you want to use those features.
5. For assisted contact fill, press **Load profile contact details**, review the values, select the fields you want, then press **Fill selected blank fields on this page**. The companion uses standard `autocomplete` tokens and associated accessible labels. It fills blank text, email, and telephone contact inputs only; it skips sensitive/legal prompts and unsupported controls, and never overwrites a value.
6. To update, rebuild in place and click **Reload** on the extension card. The browser does not auto-update this local unpacked install.

## Permissions

- `sidePanel`: host the companion UI in the browser's side panel.
- `activeTab`: temporary access to the active page after the user opens the extension.
- `scripting`: run the bounded capture function only after **Capture current page**, or fill selected blank contact fields only after **Fill selected blank fields on this page**.
- `storage`: remember the user's loopback API origin and selected profile ID. Offline consent and names use the extension origin's IndexedDB, which needs no permission.
- Optional `http://localhost/*` and `http://127.0.0.1/*` host access: requested only after the user presses **Connect**. It is used for explicit requests to the local MJobs API.

## Scope and safety boundary

This is a user-directed capture and contact-assist slice. It does not read the full page body, run scheduled scans, follow page links, answer application questions, upload documents, prepare applications, click employer controls, or submit applications. Offline use fills only cached, contract-approved name fields. It fills only fields the user selects and only when the page advertises a supported standard contact `autocomplete` token and its accessible field context is not sensitive or legally significant. It creates no MJobs application attempt and never calls a form submission method or clicks employer controls. A page can react to field events and save entered values immediately, just as it can with typed input, so the user must trust the destination and review the page before continuing through MJobs' guarded workflow. A unique existing MJobs job is displayed as a match; ambiguous exact matches block saving so the extension cannot silently create a duplicate.

## Offline name fill (opt-in) and post-fill rescanning

The build embeds the shared `contracts/semantic_field_taxonomy.v1.json` contract read-only at the top of the built `core.js`, so no runtime asset is added. Offline eligibility and limits come only from that contract's `offline_policy` and `offline_allowed` standard fields. Today that means full, first, middle and last name. Email, phone, address, location and every sensitive field are never cached.

Offline fill is off by default. After the user checks **Allow offline name fill on this device**, **Save selected reviewed name fields for offline use** stores only the name fields that are selected and still unedited from the loaded MJobs profile, in the shared mapper's cache shape `{contract, contract_version, entries[{field_id, value, verified, captured_at_ms}]}`, within the contract's entry, byte, value-length and age limits (24 hours). **Use offline name fields** works without a backend connection. It shows the cached values read-only, and the normal selected-only blank-field fill sends only those values. Values that are not opted in, absent, or without the contract are reported as unavailable. Expired values are reported, never partly used, and removed as described below. Values that are malformed, oversized, unverified, duplicated, future-dated, or hold a field the contract does not allow offline are reported as review required and fill nothing.

### One consent authority

Offline consent and the optional cached names live only in the extension origin's IndexedDB database `mjobs-offline-name-fill`: one `consent` record `{schema, version, revision, opted_in, profile_id, generation, updated_at_ms}` and at most one `names` record bound to a `profile_id`, `generation`, `revision` and random `write_id`. Every opt-in gets a fresh random generation and starts with no names. Every committed change (opt-in, opt-out, save, Remove, cleanup) advances the revision, and names are usable only while their profile, generation and revision equal the current consent. Older chrome.storage.local offline keys (`offlineOptIn`, `offlineFieldCache`, `offlineNameFillOptIn` and `offlineNameFillCache:<id>`) are never read as consent or values. They are removed when the panel opens and after opt-out or Remove, and then read back; if any remains, the general status says older offline data is pending deletion. The backend origin, selected profile and unrelated keys are untouched.

Each change is one short readwrite transaction that reads both records and applies a deterministic plan from `core.js`. Each intent is bound to what the panel displayed when the user acted, and the plan compares that inside the same transaction:

- **Opt-in** is bound to the displayed revision; if consent changed elsewhere it changes nothing. After this panel's own opt-out or Remove could not be confirmed, re-enabling always creates a new generation, so old names are never reused.
- **Opt-out** revokes only the generation the panel displayed or itself created, and deletes the current names in the same transaction, with strict durability requested. A stale retry cannot revoke a newer explicit opt-in made elsewhere.
- **Save** stores names only for the exact profile, generation and revision captured; an opt-out, opt-in, Remove, cleanup or other save since then means nothing is stored.
- **Remove offline values** keeps the opt-in, deletes the names and advances the revision. It never deletes names saved after the revision it captured.
- **Expired or invalid names** found on load are removed only if they are still exactly the record that was judged; a newer save is kept.

The panel reports success only after a transaction commits. Opt-out and Remove first fence the panel synchronously: loaded values and any pending fill or rescan end before any await, and a delayed opt-in completion cannot clear that fence. If the transaction aborts or the store fails, the fence stays and the status says the durable cross-panel opt-out or deletion could not be confirmed; other panels and a reloaded panel follow the durable store until a change commits.

Profile identity, consent, bound revision, record, expiry and values are checked on load and again immediately before the first fill and every rescan, outside any write and without Web Locks. No transaction touches a web page, and the existing tab, document, URL, explicit-action and sensitive-field checks are unchanged.

Offline use is refused in private browsing. The panel checks the browser-owned `tabs.Tab.incognito` flag of its window's active tab (which needs no new permission) before every offline read, display, change and fill, and `extension.inIncognitoContext` as well; a private or unknown answer fails closed. Online contact fill is unchanged.

After a fill changes at least one field, the companion rescans the same pinned document up to two more times. A rescan only offers selected values that had no matching input before, rechecks the active tab, URL and visibility, and applies the same blank-field, label and sensitive-prompt rules. Dependent fields that appear after a fill can therefore be completed, while revealed sensitive prompts stay skipped.

## Contact review and page freshness

Changing the backend or selected profile clears contact values and selections. Contact responses must match the selected profile and the current connection/review revision; stale results are discarded. A fill action rechecks that scope after each asynchronous browser step. It probes the top-level page without contact data, confirms the active tab is still the same, then targets the exact returned document ID in the isolated extension world. The injected function checks the page URL and visibility before changing any input. Chrome [documents documentId and documentIds support from version 106](https://developer.chrome.com/docs/extensions/reference/api/scripting#type-InjectionTarget), below this extension's version 114 minimum. No extra browser permissions are added.

Inputs need a supported standard contact token and a real associated label or ARIA label. Existing values, disabled/read-only/invisible inputs, unsupported controls, unlabeled fields, oversized prompt contexts, and recognized sensitive/legal or third-party-contact prompts are skipped. Unknown custom widgets remain manual.

Canonical lookup results are also tied to the capture, backend, and profile revision. Editing or replacing a capture, reconnecting, or changing the profile invalidates the prior lookup. Capture save retains the reviewed payload and destination across its hash/session-storage awaits; a changed scope cancels the pending write before the POST. Retry fingerprints include the backend origin.

## In-page resume draft editing and cover-letter preview

These controls stay disabled until the page has an exact canonical `MATCH` for the selected profile and are available only after an explicit button press. They read only the local MJobs API and the selected profile's approved facts; page content, page titles and page URLs are never used for tailoring text.

- **Edit resume draft** loads the latest saved resume workspace or starts a first layout from the current approved profile facts grouped by kind. The user can change the template, section visibility, section order and approved fact selections. **Preview edited resume** posts the exact layout with `expected_profile_version`, `expected_job_fingerprint`, `expected_template_version` and the saved `expected_workspace_version` (when a saved revision exists), then independently recomputes the canonical-JSON `preview_fingerprint` and verifies every cited fact fingerprint and approval flag from a fresh `GET /profiles/{profile_id}`. The panel shows the previously saved text, the edited preview, a changed-lines diff and verified-fact provenance. **Save reviewed resume revision** requires an explicit review checkbox and sends `PUT .../resume-workspace` with `reviewed: true`, `expected_version`, the verified `preview_fingerprint` and a stable `request_id` for retries. Success is reported only after the returned revision and `GET .../resume-workspace` history readback match the job, profile, template, sections, version and preview fingerprint. Saved workspace revisions are local tailoring records; nothing is submitted to an employer.
- **Edit cover letter draft** builds from `POST .../cover-letter-preview` using the saved job's `cover_letter_preview_fingerprint`. Every `source_fact` and `source_fact_fingerprints` entry must match a current approved profile fact recomputed from `GET /profiles/{profile_id}`; malformed, stale, duplicated, unapproved or tampered claims fail closed and are not shown. Edits must retain every source-grounded company claim, and every added or changed sentence must quote whole words from an approved profile fact or a cited company source sentence. The user reviews a before/after diff and fact provenance, then explicitly selects an existing eligible application and confirms saving. `POST .../cover-letter-reviews` binds the exact edited text hash to the current profile, job, company identity, application version and source-fact fingerprints; durable document readback validates the saved text and provenance. A capture, profile or connection change clears the draft. Page content is never used as document content, extension storage receives no draft text, and nothing is submitted.

The preview/save adapters live in `draft-review.js` and treat the API envelope as untrusted until identity, bounds, fact approval, fingerprints and canonical preview fingerprints match. The Node and Chromium fixture tests cover stale/tampered previews, fact provenance rejection, local API isolation, unsupported pages, permission denial and version-preserving save readback with mocked extension/HTTP surfaces; live Chrome/Edge extension install, real employer pages and real application submission remain separate NOT_RUN checks. External application submission remains OFF.

## Qualification scope

The Node tests cover delayed profile responses, reconnects, profile changes during tab lookup, page navigation, active-tab changes, and sensitive or ambiguous field contexts, plus verified saved resume review, cover letter preview/diff provenance and resume edit/preview/save identity. The Chromium browser fixture exercises the actual side-panel DOM and native input setters with synthetic profiles and an owned form; its extension permission APIs are explicitly mocked. It proves selected-only values, no form submit or external request in the fixture, and no contact persistence; the tailoring fixture proves the cover preview and resume edit/review/save journey against an untrusted page without external requests, document persistence or extra page injection. Synthetic Node tests also cover offline opt-in, eligibility from the shared contract, the absent/expired/unsafe/not-approved states, the IndexedDB consent plans and a synthetic shared IndexedDB across two panels (stale opt-in and opt-out retries, saves racing opt-out and Remove, expiry cleanup racing a fresh save, delayed opt-in completion after a local opt-out, failed opt-out and save commits, reload, legacy key removal with pending readback, private and unknown tab refusal, profile switches, and opt-out during loading, fill and rescan, with the bound profile still working), disconnected fill without network access, and bounded post-fill rescanning with tab-change cancellation. Real IndexedDB transaction ordering, durability and abort behaviour across two real side panels, the private-window signals in an installed extension, live Chrome/Edge unpacked-install permissions and real employer pages remain separate NOT_RUN checks; these automated checks do not promote canonical acceptance.
