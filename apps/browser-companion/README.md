# MJobs Browser Companion (MV3 preview)

This separately built Chrome/Edge extension captures a bounded job listing only after the user presses **Capture current page**. It reads a page's `JobPosting` JSON-LD and, when that is absent, text the user selected. It displays fields for review, checks for a unique exact title/company match in saved MJobs jobs, and can save a reviewed capture through `POST /jobs/manual`. The manual capture API stores the page as user-entered, unverified source data and does not fetch the employer URL. After the user loads and reviews a selected profile's contact values, the companion can fill individually selected, blank standard contact fields on the active page.

The local connection is limited to `http://localhost` or `http://127.0.0.1`. On **Connect**, the browser asks for the chosen local host permission. The extension stores the backend origin and selected profile ID; it stores no API token, captured page text, documents, cookies, or employer credentials. It stores profile contact values only when the user opts in to offline name fill (below), and then only the allowed name fields. Contact details are requested only when the user presses **Load profile contact details**, reduced to an allowlist in memory, and displayed for editing and per-field selection before use. A pending capture retry uses only a temporary page-data fingerprint and request key in browser session storage. The companion reads only counts from the profile document library. Page text and URLs are untrusted and reviewed before a save; secret-like URL query keys and path values and fragments are removed before sending a page URL to MJobs.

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
- `storage`: remember the user's loopback API origin and selected profile ID, and, only after opt-in, the bounded offline name-field cache.
- Optional `http://localhost/*` and `http://127.0.0.1/*` host access: requested only after the user presses **Connect**. It is used for explicit requests to the local MJobs API.

## Scope and safety boundary

This is a user-directed capture and contact-assist slice. It does not read the full page body, run scheduled scans, follow page links, answer application questions, upload documents, prepare applications, click employer controls, or submit applications. Offline use fills only cached, contract-approved name fields. It fills only fields the user selects and only when the page advertises a supported standard contact `autocomplete` token and its accessible field context is not sensitive or legally significant. It creates no MJobs application attempt and never calls a form submission method or clicks employer controls. A page can react to field events and save entered values immediately, just as it can with typed input, so the user must trust the destination and review the page before continuing through MJobs' guarded workflow. A unique existing MJobs job is displayed as a match; ambiguous exact matches block saving so the extension cannot silently create a duplicate.

## Offline name fill (opt-in) and post-fill rescanning

The build embeds the shared `contracts/semantic_field_taxonomy.v1.json` contract read-only at the top of the built `core.js`, so no runtime asset is added. Offline eligibility and limits come only from that contract's `offline_policy` and `offline_allowed` standard fields. Today that means full, first, middle and last name. Email, phone, address, location and every sensitive field are never cached.

Offline fill is off by default. After the user checks **Allow offline name fill on this device**, **Save selected reviewed name fields for offline use** stores only the name fields that are selected and still unedited from the loaded MJobs profile. They are stored in the shared mapper's cache shape, `{contract, contract_version, entries[{field_id, value, verified, captured_at_ms}]}`, within the contract's entry, byte, value-length and age limits (24 hours). **Use offline name fields** works without a backend connection. It shows the cached values read-only, and the normal selected-only blank-field fill sends only those cached values. A cache that is not opted in, absent, or missing the contract is reported as unavailable. An expired cache is reported, removed and never partly used. A cache that is malformed, oversized, unverified, duplicated, future-dated, or holds a field the contract does not allow offline is reported as review required, removed, and fills nothing. Turning the opt-in off or pressing **Remove offline values** deletes the cache.

The opt-in, the stored cache and the active offline values are bound to one exact, nonempty MJobs profile ID: the selected profile once profiles are loaded, otherwise the last profile the user chose. Each opt-in also gets a fresh random `opt_in_id` that is never reused. The opt-in is stored under `offlineNameFillOptIn` as `{profile_id, opt_in_id}`, and its cache only under the key `offlineNameFillCache:<opt_in_id>` as `{profile_id, opt_in_id, cache}` around the shared mapper shape. A cache is used only when its key, profile and `opt_in_id` all match the current opt-in for the active profile.

Earlier candidate keys (`offlineOptIn`, including a boolean `true`, and `offlineFieldCache`) are never read as valid and are removed whenever the panel opens and whenever the user opts in, opts out, loads offline values or removes them. The same cleanup removes every cache whose `opt_in_id` is not the current opt-in's. Because ids are never reused, such a cache can never become usable again, and this cleanup cannot remove a cache of the current opt-in: it lists storage before it reads the opt-in, and a cache is written only after its opt-in exists.

Opting in starts with no cache. Opting out removes the opt-in, the legacy keys and every offline cache. If another panel opts out or opts in again while a save is still being written, the save re-reads the opt-in after its write and removes its own cache key when the opt-in it was bound to is gone or replaced; a newer opt-in's cache is under a different key and is kept. **Remove offline values** removes the current opt-in's cache and the legacy and inert keys, and keeps the opt-in. Changing the profile, opting out or removing values immediately ends any loaded offline values in that panel, including a pending fill or rescan. Before each offline page write, including each rescan, the companion re-reads the stored opt-in and cache, so an opt-out from another panel or an expiry since loading stops the write.

Known limitation: browser extension storage has no compare-and-delete. When **Use offline name fields** finds the current opt-in's cache expired, invalid or bound to another profile, it re-reads that key and removes it only if it is unchanged. If another panel saves new values for the same opt-in after that re-read and before the removal, those new values are also removed and must be saved again. They are never made usable by this; the failure only loses data.

After a fill changes at least one field, the companion rescans the same pinned document up to two more times. A rescan only offers selected values that had no matching input before, rechecks the active tab, URL and visibility, and applies the same blank-field, label and sensitive-prompt rules. Dependent fields that appear after a fill can therefore be completed, while revealed sensitive prompts stay skipped.

## Contact review and page freshness

Changing the backend or selected profile clears contact values and selections. Contact responses must match the selected profile and the current connection/review revision; stale results are discarded. A fill action rechecks that scope after each asynchronous browser step. It probes the top-level page without contact data, confirms the active tab is still the same, then targets the exact returned document ID in the isolated extension world. The injected function checks the page URL and visibility before changing any input. Chrome [documents documentId and documentIds support from version 106](https://developer.chrome.com/docs/extensions/reference/api/scripting#type-InjectionTarget), below this extension's version 114 minimum. No extra browser permissions are added.

Inputs need a supported standard contact token and a real associated label or ARIA label. Existing values, disabled/read-only/invisible inputs, unsupported controls, unlabeled fields, oversized prompt contexts, and recognized sensitive/legal or third-party-contact prompts are skipped. Unknown custom widgets remain manual.

Canonical lookup results are also tied to the capture, backend, and profile revision. Editing or replacing a capture, reconnecting, or changing the profile invalidates the prior lookup. Capture save retains the reviewed payload and destination across its hash/session-storage awaits; a changed scope cancels the pending write before the POST. Retry fingerprints include the backend origin.

## Qualification scope

The Node tests cover delayed profile responses, reconnects, profile changes during tab lookup, page navigation, active-tab changes, and sensitive or ambiguous field contexts. The Chromium browser fixture exercises the actual side-panel DOM and native input setters with synthetic profiles and an owned form; its extension permission APIs are explicitly mocked. It proves selected-only values, no form submit or external request in the fixture, and no contact persistence. Synthetic Node tests also cover offline opt-in, eligibility from the shared contract, the absent/expired/unsafe/not-approved states, exact profile and opt-in binding (legacy, unbound, foreign and replaced-opt-in records and their removal, profile switches and opt-out during loading, fill and rescan, a cross-panel opt-out or re-opt-in during a pending save, with the bound profile still working), disconnected fill without network access, and bounded post-fill rescanning with tab-change cancellation. Live Chrome/Edge unpacked-install permissions and real employer pages remain separate NOT_RUN checks; these automated checks do not promote canonical acceptance.
