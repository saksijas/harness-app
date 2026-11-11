---
paths:
  - "switchboard/web-ui/src/**/*.css"
---
# CSS rules

Read `switchboard/web-ui/DESIGN.md` once it exists (083 T2 fills this file in).

- Tokens only: colors, spacing, radii come from `var(--*)` defined in `src/styles/tokens.css`; hex colors live there only.
- Flat: no `box-shadow` except `--shadow-overlay` and the focus ring; no gradients; no `backdrop-filter`.
- No `!important`.
- Signifiers: interactive things look interactive; keep hover, active and disabled states distinct.
- Focus: use `:focus-visible` with the focus ring token.
- Status is never color alone: pair every status color with an icon and a word.
- Stylelint (`pnpm lint:css`) enforces the token rules; the after-edit hook runs it on each edit.
