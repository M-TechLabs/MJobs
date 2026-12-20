---
name: impeccable
description: "Instructions-only design and UX guidance for designing, refining, critiquing, or auditing user interfaces."
metadata:
  version: "4.13.16-adapted"
---
# Impeccable

Use this installed, instructions-only adaptation when a task asks to design, redesign, refine, critique, or otherwise improve a user interface. Start with the user's brief and existing product truth. The brief controls; do not invent product claims, alter established identity during a narrow refinement, or expand scope without authorization.

## Choose the surface mode

- **Persuade:** visitors decide and act; make the value and next action clear.
- **Operate:** users complete tasks; prioritize scanability, consistency, familiar controls, and real usage conditions.
- **Read:** readers understand information; prioritize structure, typography, and wayfinding.
- **Experience:** the artifact leads and interface chrome recedes.

Choose by the particular surface, not the product as a whole.

## Workflow

1. Inspect the affected routes, source, existing design tokens, representative states, and relevant product/design guidance. Preserve behavior, truthful content, accessibility, and constraints.
2. For a new surface, settle its purpose, audience, key action, required content, important states, and what must remain. Derive visual direction from the brief and existing product. Do not start a replacement identity exercise for a local component or feature.
3. For a refinement, keep the incumbent identity, behavior, copy, and all work outside scope. Ask before replacing factual copy or adding claims.
4. For Operate and Read surfaces, load [operate.md](reference/operate.md). Immediately before any UI edit, load [craft-floor.md](reference/craft-floor.md).
5. Build the requested complete slice, including responsive behavior, visible keyboard focus, reduced-motion support, and relevant empty, loading, disabled, and error states.
6. Review rendered output at the affected sizes with an approved local browser or screenshot workflow. Fix visible defects and record before/after screenshots in the pull request as required by MJobs delivery guidance.

## Quality principles

- Make deliberate choices grounded in the product and brief; avoid default templates and decorative elements without a job.
- Spend visual emphasis where it helps users understand or act. Keep other elements disciplined.
- Use clear hierarchy, readable type, purposeful color, consistent interaction patterns, and direct user-facing copy.
- Preserve native affordances and accessibility. Motion should explain a state change, respect reduced-motion preferences, and never obstruct work.
- Verify appearance and behavior at relevant breakpoints. A source-only review does not establish that the rendered interface works.

## Scope and tool boundaries

This installation contains instructions only. It has no Impeccable engine, launcher, installer, hook, or agent profile. Do not attempt to install or run the upstream engine. Do not start background work, delegate to sub-agents, or use network-based browser, asset, or image tools unless the current user explicitly authorizes that action and project policy allows it. Prefer the repository's local development server and approved local browser tools.
