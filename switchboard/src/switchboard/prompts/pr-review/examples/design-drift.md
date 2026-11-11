# Worked example: design drift on a settings page

This shows how the jo-loans `design-drift` pass reviews UI. It shows the *method*; it is not a rule. The rules are jo-loans' `packages/gui/CLAUDE.md` and `docs/review/ui-patterns.md`, read at the merge base. The PR below is made up and condensed.

## The PR under review (condensed)

> **Title:** Settings: let admins set default lender fees
>
> Adds a "Default fees" section to Settings → Organization → Loan products, with an origination fee and a processing fee per product.

```tsx
// apps/lender-portal/components/settings/loan-products/default-fees-card.tsx (new)
export function DefaultFeesCard({ product }: DefaultFeesCardProps) {
  const [fees, setFees] = useState(product.defaultFees);
  const { execute, isPending } = useAction(saveDefaultFeesAction);

  return (
    <div className="rounded-lg border bg-white p-6 shadow-sm">
      <h2 className="mb-4 text-lg font-semibold text-gray-900">Default fees</h2>
      <FeeInput label="Origination" value={fees.origination} onChange={...} />
      <FeeInput label="Processing" value={fees.processing} onChange={...} />
      <button
        className="mt-4 rounded-md bg-blue-600 px-4 py-2 text-white"
        disabled={isPending}
        onClick={() => execute({ productId: product.id, fees })}
      >
        Save fees
      </button>
    </div>
  );
}
```

The other sections on the page are `Item variant="outline"` rows under `ContentHeader titleVariant="h3"`, saved through the page's `SaveBar`.

## Step 1: find the screen's own pattern

- The page is a settings page, so the reference is the Alerts layout (`packages/gui/CLAUDE.md` § Settings pages): `Item` rows in an `ItemGroup`, and one `SaveBar` for the page.
- Its siblings on the same page already follow that pattern, so the new section should too. "Adding to an existing screen" applies.

## Step 2: walk the drift table against the added lines only

| Added line | Table row | Severity |
|---|---|---|
| `div` with `rounded-lg border bg-white p-6 shadow-sm` | hand-rolled card | BLOCK |
| `<button className="… bg-blue-600 …">` | raw `<button>` styled as a button | BLOCK |
| `Save fees` inside the card | settings page with its own Save button | BLOCK |
| `text-gray-900`, `bg-blue-600`, `bg-white` | palette colours (3 in the file, under 5) | CONCERN |
| `h2 … text-lg font-semibold` heading unlike its siblings' `ContentHeader` | content styled unlike its siblings | CONCERN |

Count first. The palette colours are one finding listing all three sites, not three findings. The raw button and the per-card save are the same lines, but they break different rules and need different fixes, so they are two findings.

## Step 3: check the escalation triggers

- New visual pattern with no `@jo/gui` match? No: `BentoBox`, `Item` and `SaveBar` all fit.
- A deliberate departure from the reference layout, explained in the PR? No: the description doesn't argue for a different layout.
- A change to a shared component's look? No.
- Five or more drift findings? Five candidate findings, so if all five survive verification, Harness escalates on the count. The review doesn't write that line itself.

So `escalations` stays empty. If the count holds, the status becomes `needs-human` anyway, and the owner sees the whole list.

## The findings to post

> **[blocking] design-drift · F1: The fees section is a hand-drawn card, unlike the rows around it**
>
> The new Default fees section is a bordered white box with its own heading. Every other section on this page is a list of outlined rows. Admins will see one section that looks unlike the rest of Settings.
>
> - **Saw:** `default-fees-card.tsx:6`, a `div` with `rounded-lg border bg-white p-6 shadow-sm` used as a panel.
> - **Expected:** settings rows are `Item variant="outline"` in an `ItemGroup`, under `ContentHeader titleVariant="h3" textSize="sm"` (`packages/gui/CLAUDE.md` § Settings pages; drift table: hand-rolled card).
> - **Fix:** render each fee as an `Item` (`ItemTitle` "Origination fee", control in `ItemActions`) under a `ContentHeader` titled "Default fees". Delete the wrapper `div` and the `h2`.

> **[blocking] design-drift · F2: The section saves on its own, outside the page's save bar**
>
> The page saves everything through the save bar at the bottom, but this section has its own Save button. An admin who edits a fee and another setting has to save twice. Leaving the page then only warns about one of them.
>
> - **Saw:** `default-fees-card.tsx:10-16`, a `Save fees` button calling `saveDefaultFeesAction` directly.
> - **Expected:** one `SaveBar` per settings page, fed by `useFormSaveBar` (`packages/gui/CLAUDE.md` § Settings pages; drift table: settings page with inline Save buttons).
> - **Fix:** register the fee fields with the page form and let the existing `SaveBar` submit them. Drop the local `useState` and the button.

> **[blocking] design-drift · F3: A raw `<button>` painted blue instead of the shared Button**

> **[non-blocking] design-drift · F4: Palette colours (`text-gray-900`, `bg-blue-600`, `bg-white`) at lines 6, 7 and 12**

> **[non-blocking] design-drift · F5: The section heading is larger and heavier than its siblings' headings**

F3–F5 follow the same shape: what was seen with `file:line`, the expected component or token from the guidance, and the fix. They are condensed here.

## The other common case: nothing to report

Most UI PRs carry no new drift, and the pass should say so in a line rather than invent findings. Two shapes come up often:

- **Mostly moved code.** A PR wraps an existing tab strip in drag-and-drop. The diff shows the strip's old `className`s and a palette colour as added lines, because the block was re-indented. Pair each `+` line with its `-` line, ignoring whitespace: they're the same tokens, so the strip's legacy drift stays out of this review. The new lines are a sortable wrapper with layout classes and a drag opacity that matches the other drag sites. Result: no design-drift finding. It is also not a new visual pattern, because the wrapper adds behaviour, not a look.
- **Logic behind a screen.** A PR changes which board lanes render. Its `.tsx` changes are a prop rename and a comment. There is nothing to check, and the hidden lanes are data, not a layout change.

## What makes this review good

- It finds the screen's own pattern before judging the new code.
- It only judges lines the PR writes. The page's older drift, and drift the PR merely moves or re-indents, are not this PR's findings.
- Each finding names the guidance section that sets the rule, so the author can check it, and nothing depends on taste.
- The plain paragraph says what an admin sees, not which class is wrong.
- It counts before writing, so it gives one finding per pattern and lists every site.
- It doesn't escalate on its own judgment when the count trigger already covers the case.
