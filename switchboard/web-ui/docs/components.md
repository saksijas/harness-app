# Components inventory

Every UI primitive, its variants and states, and the golden file to copy. Rules for choosing are in `../DESIGN.md` section 5. Paths are under `src/`. "(T3)" means 083 T3 creates it; until it merges, the file does not exist.
Hand-written. When a component gains a variant or state, change its row here in the same PR.

| Component | Variants / props | States it must show | Golden file |
|---|---|---|---|
| `Tile` | `title`, `actions`, children | rest; loading (skeleton); empty (EmptyState inside) | `components/Tile.tsx` (T3) |
| `StatCard` | `label`, `value`, `tone`, `hint` | rest; loading; stale (refreshing chip) | `components/StatCard.tsx` (T3) |
| `Board` (T3 grid) | 1, 2 or 4 columns at the 640 and 1024 breakpoints | one column on a phone | `components/Board.tsx` (today: the Home task board; T3 adds the grid) |
| `Badge` | tone (neutral, working, attention, success, danger, info) + icon + word | rest | `components/Badge.tsx` (T3) |
| `Button` | primary, secondary, ghost; `danger` modifier; sizes | rest, hover, active, `:focus-visible`, disabled, busy | `components/Button.tsx` (T3) |
| `Row` | lead, title, meta, trailing action | rest, hover, selected, focus | `components/Row.tsx` (T3) |
| `Stepper` | steps: done, current, waiting, failed, skipped | each step state | `components/Stepper.tsx` (T3); today `StageStepper.tsx` |
| `EmptyState` | `size` compact or page; `title`, `body`, one `action` | empty; error (one next action) | `components/EmptyState.tsx` |
| `DecisionCard` | one question or approval with its actions | pending, answering, answered, failed | `components/DecisionCard.tsx` |
| `StatusPill` | `status` from `lib/status.ts`; `size` sm or md; `showWord` | every tone, with pulse for working | `components/StatusPill.tsx` |
| `PageHeader` | `title`, `pill`, `meta`, `back`, `sentence` | with and without pill | `components/PageHeader.tsx` |
| `Skeleton`, `ListSkeleton` | block, list of rows | first load only (200 ms delay, 400 ms minimum) | `components/Skeleton.tsx` |
| `SnapshotStatus` | `asOf`, `refreshing`, `refreshError` | fresh, refreshing, stale, error | `components/SnapshotStatus.tsx` |
| `Sheet` | `direction` bottom or right | open, closing | `components/Sheet.tsx` |
| `ConfirmDialog` | `title`, `consequence`, `confirmLabel`; danger confirm | open, busy | `components/ConfirmDialog.tsx` |
| `Notice` | tone info, success, warning, error | each tone | `components/Notice.tsx` |
| `VirtualList` | `items`, `estimate`, `render` | for lists past 100 rows | `components/VirtualList.tsx` |
| `RowMenu` | `items` (label, onSelect, disabled) | closed, open, item disabled | `components/RowMenu.tsx` |
| `StickyActionBar` | `label`, actions | phone bottom bar | `components/StickyActionBar.tsx` |
| `SectionTabs` | `tabs` (to, label, active) | active, inactive | `components/SectionTabs.tsx` |
| Table | 5+ rows and 3+ columns only | loading, empty, sorted, row hover | `pages/Worktrees.tsx` |
| `PlanGateBar` | `taskId`, `questionId`, `end` (the sentinel after the plan) | Approve disabled until the end was on screen ("Read to the end to approve"), armed, busy, refused (409/422 line above the buttons), Request changes sheet, gone once answered | `components/PlanGateBar.tsx` (086 T1) | <!-- 086 T9 -->
| `PermissionPrompt`, `PermissionActions` | Core's card (`GET /api/approvals/{id}`); `destructive`; `offer` | loading ("Loading the exact command…"), fallback (card read failed), closed, More options open, destructive (danger, no disclosure), answered meanwhile | `components/PermissionPrompt.tsx` (086 T2) | <!-- 086 T9 -->
| `DiffView` | `diff`, `mode` unified or split, `label` | unified, split, capped; long lines scroll inside the block | `components/DiffView.tsx` (086 T3) | <!-- 086 T9 -->
| `SpendBar` | `label`, `used`, `cap`, `format`, `note`, `incomplete` | no cap, ok (neutral), near cap (≥ 80 %), over cap (≥ 100 %), unknown used (no bar), incomplete | `components/ui/SpendBar.tsx` (086 T6) | <!-- 086 T9 -->
| `NotifyBanner` | none (reads `GET /api/notify/health`) | hidden on ok, warn and info; shown on fail with "Check them" | `components/NotifyBanner.tsx` (086 T7) | <!-- 086 T9 -->
| `PushToggle` | none (reads `GET /api/push/config`) | push off, unsupported, iOS not installed, off, on, error | `components/PushToggle.tsx` (086 T8) | <!-- 086 T9 -->

The 086 states are in the gallery at `/_dev/gallery?set=086` (086 T9).

<!-- 087 T9 -->
087 (doc pages) adds no component. The docs page (`pages/DocPages.tsx`) composes `PageHeader`, `Row` with a `StatusPill` per page, a `Badge` per finding kind, `Notice`, `Button` and `EmptyState`; "Open" is an `<a class="ui-btn">` (the Button primitive's look on a link, since it opens a new tab). Its states are shot by `e2e/docpages-087.spec.ts` (`pnpm e2e:docpages`), not in the gallery.
<!-- end 087 T9 -->

<!-- 088 T10 -->
088 adds `DecisionCard` kind `crew_ask` ("Crew ask"). The Crew desk (`pages/CrewDesk.tsx`, `components/crew/*`) composes `PageHeader`, `SectionTabs`, `SnapshotStatus`, `DecisionCard`, `Row`, `Notice`, `StickyActionBar`, `Button`, `EmptyState` and `ConfirmDialog` (the verdict confirm). Its states are shot by `e2e/look-crew-desk.spec.ts`, not in the gallery.
<!-- end 088 T10 -->

<!-- 088 T18 -->
088 T18 adds no component. The Loops, Fleet and Tick log tabs and the loop detail (`components/crew/CrewLoops.tsx`, `CrewFleet.tsx`, `CrewTickLog.tsx`, `CrewLoopDetail.tsx`) compose `Row` (a table at five loops or more, the `Worktrees` table), `Badge`, `SpendBar` (the context bar against crew's ceiling), `Button`, `ConfirmDialog` (Stop my crew now), `EmptyState`, `Notice` and the Workspace `Transcript` (no `AgentComposer`). The Asks card's Skip is now a third choice on the buttons' row. Shot by `e2e/look-crew-desk.spec.ts`.
<!-- end 088 T18 -->

<!-- 089 -->
089 adds no component. The Supervisor tab and the agent page (`components/crew/CrewSupervisor.tsx`, `CrewAgent.tsx`, which replace 088's `CrewLoops`, `CrewLoopDetail` and `CrewTickLog`) compose `Row` + `Badge` (Needs attention, `CrewAttention.tsx`), `Tile` on a `Board` (a card per agent: several facts, the whole card a link), `EmptyState`, the 088 host controls (`CrewHostControls.tsx`) and tick lines (`CrewTickLines.tsx`). Shot by `e2e/look-crew-desk.spec.ts`.
<!-- end 089 -->

<!-- 090 -->
090 adds no component. My PRs (`pages/MyPrs.tsx`, `components/my-prs/PrCard.tsx`, `PingDialog.tsx`) composes `PageHeader`, `SnapshotStatus`, `Tile` (a card per PR), `Badge` (kind, review, CI, base chips; failures), `StatusPill` (the agent's task), `Button`, `Notice`, `Sheet` (the Ping dialog), `EmptyState`. Shot by `e2e/look-my-prs.spec.ts`.
<!-- end 090 -->
