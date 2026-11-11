---
name: switchboard-ui
description: Rules, golden files and checklist for Switchboard web-ui changes (tokens, flat surfaces, components, status, motion). Use when editing anything under switchboard/web-ui.
---
# switchboard-ui

Read `switchboard/web-ui/DESIGN.md` first, then `switchboard/web-ui/docs/components.md`. Wording rules are in `switchboard/web-ui/src/COPY.md`. Values are in `src/styles/tokens.css` (listed in `docs/tokens.md`, generated; never edit it by hand).

## Golden files (copy, do not write from memory)
- `src/components/Tile.tsx` (T3), a titled panel.
- `src/components/StatCard.tsx` (T3), one number with a label.
- `src/components/Badge.tsx` (T3), tone plus icon plus word.
- `src/components/Button.tsx`, `Row.tsx`, `Stepper.tsx`, `EmptyState.tsx` (all T3).
- `src/components/DecisionCard.tsx`, a question or approval.
- `src/pages/Worktrees.tsx`, a table page (5+ rows, 3+ columns).

## Workflow
1. Find the closest component in `docs/components.md`. Climb the ladder only as far as needed: as-is, variant, extend, compose, build new.
2. Build with tokens and existing classes. Never restyle a component from outside.
3. Add the new states (empty, error, loading, stale) to the gallery page.
4. `.agents/skills/switchboard-ui/scripts/shoot.sh <route>` (from the repo root; needs `pnpm install` done) writes 390x844 and 1280x800 screenshots, light and dark, to `/tmp/shoot/`. Look at them.
5. From `switchboard/web-ui`, run `pnpm lint:css` and `pnpm typecheck`. Fix every finding; the after-edit hook already runs them per edit.

## Checklist
- Colors, spacing, radii, type sizes: `var(--*)` only.
- One primary button per view; visible labels; rows before cards.
- Status is an icon plus a word.
- `:focus-visible` on everything interactive; 44px targets on a phone.
- Skeleton on first load only; empty and error states offer one next action.
- Toasts only for confirmations and Undo.
- Counts, costs, durations use tabular numbers.
- 390px wide: one column, no sideways scroll.

## Banned
- Gradients, blur or glass, shadows on in-flow elements (only `--shadow-overlay` and the focus ring).
- New accent hues, hex colors outside `tokens.css`.
- Emoji as icons; placeholder-only labels; `div onClick` (use `button` or a link).
- `!important`; styling a component from the page that uses it.
