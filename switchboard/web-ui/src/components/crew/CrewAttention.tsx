// 089: the "Needs attention" list of the Supervisor tab and of an agent
// page: one row per item (a badge with its word, crew's text), each a link to
// where it is handled (the ask's group on Asks, the agent's page).
// `loading`: a skeleton until every read it derives from has come (never a
// false "Nothing needs you"); `here`: the agent whose page this is (its rows
// do not link to the page they are on).
import type { Attention } from "../../api/crewDesk";
import { ListSkeleton } from "../Skeleton";
import { Badge, EmptyState, Row } from "../ui";

export function CrewAttention({
  items,
  id,
  emptyBody,
  loading = false,
  here,
}: {
  items: Attention[];
  id: string;
  emptyBody: string;
  loading?: boolean;
  here?: string;
}) {
  return (
    <section className="crew-group" aria-labelledby={id}>
      <h2 id={id}>
        Needs attention {!loading && <span className="muted crew-num">{items.length}</span>}
      </h2>
      {loading ? (
        <ListSkeleton label="Loading what needs you" />
      ) : items.length === 0 ? (
        <EmptyState title="Nothing needs you" body={emptyBody} />
      ) : (
        <ul className="crew-attention" aria-label="Needs attention">
          {items.map((a) => (
            <li key={a.key}>
              <Row status={<Badge tone={a.tone}>{a.word}</Badge>} title={a.text} to={here && a.loop === here ? undefined : a.to} />
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
