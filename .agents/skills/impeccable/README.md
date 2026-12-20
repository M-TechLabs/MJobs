# Source and audit notes

- Source: https://github.com/pbakaus/impeccable
- Exact upstream commit: `46fe6de8d5e75961bf8c950f2b6126ca9044c7a6` (default branch `main` at import)
- Upstream skill path: `.agents/skills/impeccable/SKILL.md`
- Included upstream references: `.agents/skills/impeccable/reference/craft-floor.md` and `operate.md`
- License: Apache-2.0; the complete upstream `LICENSE` is included here.
- Attribution: Copyright 2025 Paul Bakaus. The installed skill and selected references are adapted; modified files identify that fact.

## Included files

`SKILL.md`, `LICENSE`, `README.md`, `reference/craft-floor.md`, and `reference/operate.md`.

## Exclusions and review

- This is an instructions-only adaptation. All engine binaries, shell/batch launchers, engine checksums, installer/update and package metadata, browser automation scripts, hook configuration, agent profiles, and font datasets are excluded. No engine was downloaded or installed.
- The upstream skill directs users to run the Impeccable context/command engine, use browser network inspection, optionally generate or fetch imagery, and spawn a finish-review sub-agent. These capabilities were removed or constrained in the adapted `SKILL.md`; network-capable tools, generated/fetched assets, background processes, and delegation require explicit current-user authorization and project-policy approval.
- Command-specific and native-platform playbooks are excluded. The installed workflow retains the local product-UI guidance in `craft-floor.md` and `operate.md`; all their relative skill links resolve within this folder.
- The included skill and references are text only. They contain no executable network calls, telemetry/analytics, environment-variable or credential reads, or background-process code. The included references were read in full before installation; no upstream script or agent file was included.
