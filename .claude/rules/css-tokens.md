---
paths:
  - "switchboard/web-ui/src/**/*.css"
---
# CSS rules

Read `switchboard/web-ui/DESIGN.md` first; this file only points at it.

- Tokens only: colors, spacing, radii and type sizes are `var(--*)` from `src/styles/tokens.css`; hex lives there only. A missing value is a new token, then `pnpm tokens:doc`. (DESIGN §2)
- Flat: no gradients, no `backdrop-filter`, no `box-shadow` except `--shadow-overlay` and the focus ring. (DESIGN §1)
- No `!important`; never restyle a component from the page that uses it, add a variant. (DESIGN §6)
- Signifiers: interactive things look interactive; hover, active, disabled and `:focus-visible` stay distinct. (DESIGN §1)
- Status is never color alone: an icon and a word. (DESIGN §7)
- Spacing follows the rhythm tokens, closer things get the smaller gap. (DESIGN §4)
- Motion: duration tokens, opacity and transform only, off under reduced motion. (DESIGN §9)
- Stay on the type scale; tabular numbers for counts. (DESIGN §8)
- A new file goes in `src/styles/areas/` and into the ownership map in `src/styles/index.css`. Stylelint (`pnpm lint:css`) and the after-edit hook enforce the token rules. (DESIGN §11)
