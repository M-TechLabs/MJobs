# Automation Global Switches Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add six profile-scoped, persisted automation switches with a prominent settings surface and fail-closed workflow admission.

**Architecture:** Store strict booleans in profile preferences with legacy-safe defaults and optimistic version checks. Gate the existing API admissions for discovery, company discovery, AI evaluation, document generation, and application preparation; require an explicit known profile for company discovery so its profile switch cannot be bypassed. Auto Submit remains subordinate to the existing external-submission hard gate. Add the controls to the existing Automation screen.

**Tech Stack:** Python, Pydantic, FastAPI, SQLAlchemy profile store, React, Vitest, pytest.

**Spec:** `docs/spec/areas/application_automation.md` (MJ-REQ-152), GitHub issue #153, and `planning/REQUIREMENT_INDEX.json`.

## Global Constraints

- Discovery, Company Discovery, Document Generation, and Application Prep default ON; AI Processing and Auto Submit default OFF.
- External application submission remains disabled by existing safety gates, regardless of the Auto Submit preference.
- Switches are profile-scoped, strictly boolean, persisted with profile-version concurrency, and readable after reload.
- OFF refuses new work without deleting existing application, document, or queue state.
- Preserve `company_discovery_enabled`, disabled AI providers, privacy boundaries, and source/application controls.

## Review Focus

- Legacy profiles without the new property retain safe defaults and stable profile versions.
- Older profile clients omitting the new property cannot reset a saved switch.
- Stale writes and foreign profiles cannot overwrite another profile's settings.
- Global ON cannot override a disabled per-feature control or external-submission gate.
- OFF admission rejects before creating work or changing preserved state.

---

### Task 1: Persist and enforce profile-scoped switches

**Files:**
- Modify: `packages/domain/profile.py`
- Modify: `packages/persistence/store.py`
- Modify: `apps/api/main.py`
- Create: `apps/api/automation_global_switches.py`
- Test: `tests/unit/test_automation_global_switches_152.py`
- Test: `tests/integration/test_automation_global_switches_152.py`

**Interfaces:**
- `JobPreferences.automation_switches` contains six strict boolean fields: `discovery_enabled`, `company_discovery_enabled`, `ai_processing_enabled`, `document_generation_enabled`, `application_prep_enabled`, and `auto_submit_enabled`.
- The profile API exposes `GET` and `PUT /profiles/{profile_id}/automation-switches`; PUT requires the expected profile version and returns the saved switches and new version.
- A shared admission guard reads the selected profile's switch and raises a stable 409 refusal before queue/work side effects.

- [x] Write tests for defaults, strict validation, omitted-field preservation, profile-scoped read/write/reload, stale revision refusal, and no work side effects when each applicable switch is OFF.
- [x] Run the focused tests and verify failure due to missing switch model, API, or admission behavior.
- [x] Implement the profile model, legacy preservation, switch router, and admission checks for `/discovery`, `/sources/{source_id}/collect`, `/companies/discovery`, AI evaluation, `/applications`, and reprepare. Require a known profile for company discovery. Keep Auto Submit subordinate to the existing external-submission-disabled gate.
- [x] Run the focused tests and relevant existing profile, discovery, AI, application, and external-submission tests.

### Task 2: Add the prominent Automation screen controls

**Files:**
- Modify: `apps/web/src/navigation.tsx`
- Modify: `apps/web/src/main.tsx`
- Create: `apps/web/src/automation-global-switches.tsx`
- Create: `apps/web/src/automation-global-switches.test.tsx`

**Interfaces:**
- The Automation screen receives the active `profileId` and renders all six labeled switches with current ON/OFF state, an explicit save action, loading/error/readback states, and a visible note that Auto Submit cannot bypass external-submission safety controls.

- [x] Write UI tests for all six states, profile reload, saving, disabled controls without a selected profile, and Auto Submit safety messaging.
- [x] Run the focused Vitest test and verify it fails because the panel is missing.
- [x] Implement the panel using the profile-scoped API and mount it in the existing Automation screen.
- [x] Run the focused UI test and frontend build; run adjacent navigation tests.

### Task 3: Record delivery state and verify

**Files:**
- Modify: `planning/IMPLEMENTATION_STATE.json`
- Modify: `planning/PR_QUEUE.json`

- [x] Record MJ-REQ-152 as in progress without changing canonical acceptance matrices or the status of other grouped requirements.
- [ ] Run relevant Python and web checks, `git diff --check`, and inspect the final diff.
- [ ] Record exact tested revision and results; leave unavailable hosted/deployment checks NOT_RUN.
