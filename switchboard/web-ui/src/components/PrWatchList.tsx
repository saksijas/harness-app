import { usePrWatches } from "../api/queries";
import { PrRow } from "./PrRow"; // P2e Task 4: one PR row everywhere (UI review U11)

/** The PRs Switchboard is watching (live watches). Nothing renders while there
 * are none. Each is a PrRow: its state, checks in counts, open comments, and
 * Re-watch, Stop (with Undo) and Open on GitHub. Titles and numbers are React
 * text; the link is the PR's own URL, and only when it is https. */
export function PrWatchList() {
  const watches = usePrWatches();
  const rows = watches.data ?? [];
  if (rows.length === 0) return null;
  return (
    <section className="pr-watches" aria-labelledby="pr-watches-heading">
      <h3 id="pr-watches-heading">Watching</h3>
      <ul aria-label="Watched pull requests">
        {rows.map((w) => (
          <li key={w.id}>
            <PrRow number={w.number} url={w.url} slug={w.slug} title={w.slug} watch={w} />
          </li>
        ))}
      </ul>
    </section>
  );
}
