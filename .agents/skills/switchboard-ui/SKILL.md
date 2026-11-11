---
name: switchboard-ui
description: Rules and checklist for Switchboard web-ui changes (tokens, flat surfaces, signifiers, focus, status). Use when editing anything under switchboard/web-ui.
---
# switchboard-ui

Stub. 083 T2 fills this in from `switchboard/web-ui/DESIGN.md`.

Checklist until then:
- Tokens only (no literal colors or spacing outside `src/styles/tokens.css`).
- Flat: no shadows except overlay and focus ring, no gradients, no backdrop blur.
- Signifiers: controls look like what they do.
- `:focus-visible` on every interactive element.
- Status is an icon plus a word, never color alone.
