# fix-m4-scroll report

## Root cause
Not the connection banner. The phone ChatPage renders `<CrewRow/>` (100 px) above `<Chat/>` in `.chat-page`
(gap 12 px), but `.chat` has a fixed `height: calc(100dvh - 96px - 24px)` (724 px at 844) that ignores its
siblings. When the overview already lists agents at the time of the check, the document grows by the row:
main = 12 + 100 + 12 + 724 + 72 = 920 vs 808 (36 px of slack in `min-height: 100dvh`) => diff 76.
When the overview is still loading there is no crew row and diff is 0. That is the intermittence.

## Evidence
- Temporary logging at the failing check in m4.spec.ts: every failing run logged
  `{"diff":76,"crew":100,"banner":null,"chat":724,"mainH":920,"sh":920}`; a passing run logged
  `{"diff":0,"banner":null,"mainH":808,"sh":844}`.
- `banner` was null in every failing run: hypothesis rejected. Forcing the banner on (blocked SSE stream, probe)
  gave banner 37 px and diff 1 only (absorbed by the 36 px slack): not the cause.
- `.top` no longer exists, so `--top-h` always falls back to 96.

## RED
`src/pages/ChatPageFit.test.tsx` (jsdom has no layout, so it pins the stylesheet contract for phones).
Before the fix both tests failed: `AssertionError: expected '' to match /height:\s*calc\(100dvh/`. After: 2 passed.

## Fix
`src/styles.css` (fenced `repolish fix-m4-scroll`): on phones `.chat-page` is a flex column of fixed height
`calc(100dvh - 120px)` (identical to the old chat height); `.chat` is `flex: 1; height: auto; min-height: 0`.
Desktop untouched. Banner left as is (not the cause).

## Results
- `pnpm e2e:m4` x3: 2 passed (23.1s), 2 passed (10.8s), 2 passed (20.0s). Before the fix it failed with a crew row.
- `pnpm check`: tsc clean; vitest 66 files / 662 tests passed; 1 unhandled error from
  `src/pages/settings/SettingsLayout.test.tsx` ("Cannot read properties of undefined (reading 'map')"), from
  Task 21 on the integration branch, unrelated to this change (that file alone: 11 passed + the same error).
