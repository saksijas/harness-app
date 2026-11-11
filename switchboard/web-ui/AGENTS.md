# Web UI rules (Codex and any agent working here)

The same essentials as `.claude/rules/ui.md`; DESIGN.md is the source and has the reasons.

Read `switchboard/web-ui/DESIGN.md` first (the rules; this file only points at them), then `switchboard/web-ui/docs/components.md` (which component to use).
Golden files to copy: `Tile`, `StatCard`, `Badge`, `DecisionCard`, and `src/pages/Worktrees.tsx` for a table page. Wording: `src/COPY.md`.

- Tokens only: every color, space, radius and type size is a `var(--*)` from `src/styles/tokens.css`; a missing value is a new token, not a literal. (DESIGN §2)
- Flat: no gradients, no blur or glass, no `box-shadow` except `--shadow-overlay` and the focus ring. (DESIGN §1)
- Never restyle a component from outside; climb the ladder: as-is, variant, extend, compose, build new. (DESIGN §6)
- One primary button per view; visible labels, never placeholder-only; rows before cards. (DESIGN §6)
- Pick the component by the table. (DESIGN §5)
- Status is an icon plus a word, never color alone. (DESIGN §7)
- Use `button` or a link, never `div onClick`; every interactive element shows `:focus-visible`. (DESIGN §1, §6)
- Toasts only for confirmations and Undo; empty and error states offer one next action; skeletons only on first load. (DESIGN §6)
- Motion uses the duration tokens and respects `prefers-reduced-motion`. (DESIGN §9)
- Counts, costs and durations use tabular numbers; stay on the type scale. (DESIGN §8)
- Check with `pnpm lint:css` and `pnpm typecheck`; screenshot with `shoot.sh <route>`; `docs/tokens.md` is generated, never edited. (DESIGN §11)

The skill with the workflow is `.agents/skills/switchboard-ui/SKILL.md`. Repo-wide rules are in the root `AGENTS.md`.
