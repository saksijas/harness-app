# Worked example: design mode on a spec that adds a link table

This shows how design mode (spec §4.8) reviews a spec or plan. It is an example of the *method*, not a rule. The artifacts are real (example-repo offer versioning). Evidence and PR references live in `data/human-feedback/`, never here.

## The spec under review (condensed)

> The event row `OfferVersion` records only `intentKind` + `changedChildren` (string kind names).
> Add a product-agnostic join table + receipt FK:
> `OfferVersionChild(offerVersionId, childKind, childVersionId)`, PK `(offerVersionId, childKind)`.
> Chosen over per-kind FK columns: product-agnostic (a new child kind adds a row, not a column).
> The mint writes one `OfferVersionChild` per touched child. `changedChildren` stays for back-compat.

The ticket, and the reviewer comment that prompted the spec: *"`OfferVersion` does not link to the exact child versions or receipt produced by the mint. After the head pointer advances, an older state cannot be resolved exactly."*

## Step 1: intent alignment

- **Ticket asks:** exact replay. Given an event, resolve the exact child version rows and receipt it produced.
- **Spec delivers:** a join table plus a receipt FK. That covers the ask, and nothing is missing.
- **Extra:** "product-agnostic" extensibility for child kinds that don't exist yet. Four child kinds are fixed today, and the ticket doesn't mention new kinds, so this is YAGNI.

## Step 2: impact map (traced in the current code)

| Area | What changes | Who is affected | Evidence |
|---|---|---|---|
| Mint primitive | writes one link row per touched child, in the mint transaction | every runtime mint caller | `mint-offer-child-version.ts`, `mint-v1-heads.ts` |
| History reader | may join events to versions through the links | offer history UI | `get-offer-version-history.ts` |
| Receipt resolution | resolves receipts through `children.childVersionId` | receipt/audit views | `sizer-receipt.ts` |
| Backfills / verification | must create and reconcile links for historical events | migration gates | `offer-versioning-backfill/*`, `verify-preservation.ts` |

## Step 3: design challenge

- **Requirement vs mechanism.** The requirement is a *link* from an event to the versions it minted. The mechanism is a *new polymorphic join table*, and the spec never justifies that jump.
- **Alternatives audit.** The spec compares only per-kind FK columns on the event, a strawman it easily beats. It doesn't consider the simplest options:
  - **Back-reference FK.** Each child version is minted by exactly one event, so a nullable `offerVersionId` FK on each of the four version tables is a plain 1:N with a real FK. The version rows already carry `parentId` and `mintingIntentKind`; this is the missing column.
  - **Keep it on the existing row.** Typed per-kind version-id columns on the event. With four fixed kinds, that's fine.
- **Consumer trace.** Readers would read the link as an *annotation* (history) or a *lookup key* (receipt resolution). Neither can use it for *structure*, because the id is polymorphic, so no reader can trust it for structure.
- **Integrity.**
  - `childVersionId` points into one of four tables depending on `childKind`, so there can be no FK and nothing enforces that it's valid.
  - The same fact would live in three places: `changedChildren`, the link rows, and `mintingIntentKind` on the versions.
  - Verification then has to reconcile the three copies, which is extra code whose only purpose is keeping copies in agreement.
- **Normalized weakness.** If code or reviewers are already writing "we don't trust `childVersionId` for structure because it has no FK", report the flaw, not the workaround.

## Step 4: risks and unknowns

- A backfill must create links for every historical event. Events that predate the writer will have no links, so a repair job becomes necessary.
- Reconstruction scripts that delete or replace versions have to keep the links consistent, or the links dangle, because there's no FK to cascade or block.
- Unknown: can one child version end up pinned by two events, for example through a repair? Resolve it with a query on a prod dump, not by assuming.

## Step 5: assumptions

| Assumption in the spec | Status |
|---|---|
| New child kinds will appear, so a product-agnostic design is needed | **Confirm with product**; the ticket doesn't mention any |
| Each child version is minted by exactly one event | **Verified** in the mint primitive; **unverified** for repair scripts; needs a data check |
| Readers will use the link for structure | **Contradicted**: the id is polymorphic with no FK, so readers can't |

## The finding to post

> **[non-blocking] design · D1: A polymorphic join table where a back-reference FK does the same job**
>
> - **The problem:** the requirement is a link from each event to the child versions it minted. The spec adds `OfferVersionChild`, where `childVersionId` is polymorphic with no FK. It is also a third copy of the same fact, next to `changedChildren` and `mintingIntentKind`.
> - **The comparison:** the only alternative weighed is per-kind FK columns on the event. The simplest option, a nullable `offerVersionId` FK on each version table, isn't considered, even though each child version is minted by exactly one event.
> - **In plain terms:** we'd add a table that nothing can trust for structure, plus reconciliation code to keep three copies of one fact in agreement.
> - **Fix:** add `offerVersionId` FKs on the four version tables and drop the join table. Or state which requirement a join table satisfies that a back-reference FK can't.

## What makes this review good

- Every claim is traced to the ticket, the spec, or the code (`file:line`).
- It states the requirement before judging the mechanism.
- It names the missing *simple* alternatives, not just the strawman.
- It separates "who reads this, and how" from "what is stored".
- It raises assumptions for product to confirm rather than guessing.
