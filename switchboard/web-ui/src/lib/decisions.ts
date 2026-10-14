// P2e Task 6: the decision dock's ordering. Chat and RunDetail dock the
// OLDEST open decision above the input, with a "1 of N" counter.

export interface DockEntry {
  key: string;
  /** ISO time the decision was asked. */
  at: string;
  /** Still waiting on the operator. */
  open: boolean;
}

/** The open entries, oldest first (equal times keep their arrival order). */
export function openDecisions<T extends DockEntry>(entries: T[]): T[] {
  return entries
    .map((entry, index) => ({ entry, index }))
    .filter(({ entry }) => entry.open)
    .sort((a, b) => (a.entry.at < b.entry.at ? -1 : a.entry.at > b.entry.at ? 1 : a.index - b.index))
    .map(({ entry }) => entry);
}

/** What docks now and how many are open (the "N" of "1 of N"). */
export function dockOf<T extends DockEntry>(entries: T[]): { current: T | null; total: number } {
  const open = openDecisions(entries);
  return { current: open[0] ?? null, total: open.length };
}
