---
paths:
  - "switchboard/web-ui/src/**/*.css"
---
# CSS rules

Read `switchboard/web-ui/DESIGN.md` first (sections 2 to 4 and 8 to 9 are the CSS ones).

- Tokens only: colors, spacing, radii, type sizes come from `var(--*)` defined in `src/styles/tokens.css`; hex colors live there only. A missing value is a new token (both light blocks identical), then `pnpm tokens:doc`.
- Flat: no gradients, no `backdrop-filter`, no `box-shadow` except `--shadow-overlay` and the focus ring. Never a shadow on an in-flow element.
- No `!important`. Never restyle a component from the page that uses it; add a variant to the component.
- Signifiers: interactive things look interactive; keep hover, active, disabled and `:focus-visible` distinct.
- Status is never color alone: pair every status color with an icon and a word.
- Spacing follows the rhythm: `--s1` inside a group, `--s3` between rows, `--s4` tile padding, `--s5` between sections.
- Motion: opacity and transform only, 120, 180 or 280 ms, off under `prefers-reduced-motion`.
- Breakpoints are 640 and 1024 only. A new file goes in `src/styles/areas/` and into the ownership map in `src/styles/index.css`.
- Stylelint (`pnpm lint:css`) enforces the token rules; the after-edit hook runs it on each edit.
