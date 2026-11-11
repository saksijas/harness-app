# Web UI rules (Codex and any agent working here)

These are the same essentials as `.claude/rules/ui.md`; DESIGN.md has the reasons and the full rules.

Read `switchboard/web-ui/DESIGN.md` first (rules), then `switchboard/web-ui/docs/components.md` (which component to use).
Golden files to copy: `Tile`, `StatCard`, `Badge`, `DecisionCard`, and `src/pages/Worktrees.tsx` for a table page. Wording: `src/COPY.md`.

- Tokens only: every color, space, radius and type size is a `var(--*)` from `src/styles/tokens.css`. Hex lives there only. A missing value is a new token, not a literal.
- Flat: no gradients, no blur or glass, no `box-shadow` except `--shadow-overlay` (floating things) and the focus ring.
- Never restyle a component from outside. Climb the ladder: as-is, variant, extend, compose, build new.
- One primary button per view. Visible labels, never placeholder-only. Rows before cards.
- Status is an icon plus a word, never color alone.
- Use `button` or a link, never `div onClick`. Every interactive element shows `:focus-visible`; 44px targets on a phone.
- Toasts only for confirmations and Undo. Empty and error states offer one next action. Skeletons only on first load (200 ms delay, 400 ms minimum).
- Motion is 120, 180 or 280 ms and respects `prefers-reduced-motion`. Counts, costs and durations use tabular numbers.
- Two weights, five sizes. No `!important`, no emoji icons, no new accent hues.
- Check: `pnpm lint:css` and `pnpm typecheck`; screenshots with `.agents/skills/switchboard-ui/scripts/shoot.sh <route>`. `docs/tokens.md` is generated (`pnpm tokens:doc`); never edit it.

The skill with the workflow and checklist is `.agents/skills/switchboard-ui/SKILL.md`. Repo-wide rules are in the root `AGENTS.md`.
