# #1846 Companies (Career Ledger) screenshots

Before and after captures for the Companies screen redesign on the shared Career Ledger design system. The fixture uses fictional profile Morgan Example and synthetic company records only.

## Captures

- `before/` comes from baseline `2d933329d70057c9fcc43e17e81668d6d2da4170` and the campaign UX audit at `H:\DEV\MJobs-campaign\design\screens\1846\audit.md`.
- `after/` was captured on 2026-12-20 from this worktree after the screen changes. The isolated local app was served at `http://127.0.0.1:18824`; desktop captures are 1440×900 and mobile captures are 390×844, device scale 1.
- Light and dark pairs show the Companies view. `expanded-light-desktop.png` shows a company record with monitoring disclosure open; `empty-light-desktop.png` shows the empty source state.
- Browser requests outside loopback were blocked. No real resume, job application, account, token, or personal data was used.

## Accessibility and responsive observations

The local capture report recorded no console or page errors, no horizontal overflow at either viewport size, no unnamed Companies buttons or unlabeled Companies controls, and no detected controls below the report's contrast thresholds in light or dark mode. The skip link is present; the capture confirmed that `Edit` moved focus to the monitoring interval control. The focused test suite also checks that opening the collapsed monitoring disclosure focuses that input.

These captures document the Companies surface's current states. They do not claim whole-product WCAG certification or external submission behavior.
