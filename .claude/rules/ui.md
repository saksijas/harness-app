---
paths:
  - "switchboard/web-ui/src/**/*.{ts,tsx}"
---
# UI rules (TS/TSX)

Read `switchboard/web-ui/DESIGN.md` once it exists (083 T2 fills this file in).

- Tokens only: style through CSS classes and `var(--*)` tokens, never literal colors or spacing in components.
- Flat: no shadows except the overlay shadow and the focus ring; no gradients; no backdrop blur.
- Use signifiers: a control looks like what it does (buttons look pressable, links look like links).
- Focus: every interactive element shows `:focus-visible`; never remove the outline without a replacement.
- Status is never color alone: always an icon plus a word.
