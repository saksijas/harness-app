---
name: switchboard-ui
description: Workflow, golden files and checklist for Switchboard web-ui changes. The rules themselves are in switchboard/web-ui/DESIGN.md. Use when editing anything under switchboard/web-ui.
---
# switchboard-ui

Read `switchboard/web-ui/DESIGN.md` first (the source of every rule), then `switchboard/web-ui/docs/components.md`. Wording is in `switchboard/web-ui/src/COPY.md`. Values are in `src/styles/tokens.css` (listed in `docs/tokens.md`, generated; never edit it by hand).

## Golden files (copy, do not write from memory)
- `src/components/Tile.tsx` (T3), a titled panel.
- `src/components/StatCard.tsx` (T3), one number with a label.
- `src/components/Badge.tsx` (T3), tone plus icon plus word.
- `src/components/Button.tsx`, `Row.tsx`, `Stepper.tsx`, `EmptyState.tsx` (all T3).
- `src/components/DecisionCard.tsx`, a question or approval.
- `src/pages/Worktrees.tsx`, a table page.

## Workflow
1. Find the closest component in `docs/components.md`. Climb the ladder only as far as needed (DESIGN §6).
2. Build with tokens and existing classes. Never restyle a component from outside.
3. Add the new states (empty, error, loading, stale) to the gallery page. Available after T3 (`/_dev/gallery`); until then, skip this step.
4. Run `.agents/skills/switchboard-ui/scripts/shoot.sh <route>` from the repo root (needs `pnpm install` done). It writes 390x844 and 1280x800 shots, dark and light, to `/tmp/shoot/<route>-<pid>/` and lists the `/api` paths that had no fixture (they answered 404). Look at the shots. An error state in a shot usually means a missing fixture, not a bug: put the bodies in a JSON file mapping an `/api` path to its response and run `SHOOT_API=file.json shoot.sh <route>`.
5. From `switchboard/web-ui`: `pnpm exec stylelint <files you touched>` must show 0 findings in your files (the repo still has old findings elsewhere), and `pnpm typecheck` must pass.

## Checklist
- Colors, spacing, radii, type sizes are tokens only. (DESIGN §2)
- One primary button; visible labels; rows before cards. (DESIGN §6)
- Status is an icon plus a word. (DESIGN §7)
- `:focus-visible` on everything interactive; touch targets sized by the tap token. (DESIGN §11)
- Skeleton on first load only; empty and error states offer one next action. (DESIGN §6)
- Toasts only for confirmations and Undo. (DESIGN §6)
- Counts, costs, durations use tabular numbers. (DESIGN §8)
- Phone width: one column, no sideways scroll. (DESIGN §11)

## Banned (DESIGN §6)
- Gradients, blur or glass, shadows on in-flow elements.
- New accent hues, hex colors outside `tokens.css`.
- Emoji as icons; placeholder-only labels; `div onClick` (use `button` or a link).
- `!important`; styling a component from the page that uses it.
