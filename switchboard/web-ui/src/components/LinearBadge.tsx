import { useRetryLinearOp } from "../api/queries";
import type { LinearLink, LinearOp } from "../api/types";
import { isHttpsUrl } from "./PrLink";
import { ErrorNotice } from "./Notice";

/** M4L Task 12: an issue's link, only for the API's own
 * `https://linear.app/...` url (the server rebuilds it from the workspace
 * and identifier). Anything else, and null, is no link. */
export function linearIssueUrl(url: string | null | undefined): string | null {
  if (!url || !url.startsWith("https://linear.app/") || !isHttpsUrl(url)) return null;
  return new URL(url).host === "linear.app" ? url : null;
}

/** The identifier, linked to the issue when its url is safe. */
export function LinearIssueLink({
  identifier,
  url,
  label,
}: {
  identifier: string;
  url: string | null | undefined;
  label?: string;
}) {
  const href = linearIssueUrl(url);
  const text = label ?? identifier;
  if (href === null) return <span>{text}</span>;
  return (
    <a href={href} rel="noreferrer noopener" target="_blank">
      {text}
    </a>
  );
}

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

/** The server's change list (`title`, `description`, `comments: +2 -1, 1
 * edited`, `content`) as words: "description, 2 new comments". Anything
 * else is shown as it came. */
export function describeChanges(changes: readonly string[]): string {
  return changes
    .map((change) => {
      const m = /^comments: (?:\+(\d+))? ?(?:-(\d+))?(?:,? ?(\d+) edited)?$/.exec(change);
      if (!m || (!m[1] && !m[2] && !m[3])) return change;
      const [, added, removed, edited] = m;
      return [
        added && plural(Number(added), "new comment"),
        removed && plural(Number(removed), "removed comment"),
        edited && plural(Number(edited), "edited comment"),
      ]
        .filter(Boolean)
        .join(", ");
    })
    .join(", ");
}

const words = (s: string) => s.replace(/_/g, " ");

/** "comment: plan approved". */
export const opLabel = (op: LinearOp) => `${op.kind}: ${words(op.milestone)}`;

function OpRow({ op }: { op: LinearOp }) {
  const retry = useRetryLinearOp();
  const facts = [
    plural(op.attempts, "attempt"),
    op.adopted ? "found already in Linear" : null,
    op.next_attempt_at ? `next try ${op.next_attempt_at.slice(0, 16).replace("T", " ")}` : null,
  ].filter(Boolean);
  return (
    <li>
      <span>
        {opLabel(op)} · {op.state}
      </span>
      <div className="muted small">{facts.join(" · ")}</div>
      {op.error && <div className="small linear-error">{op.error}</div>}
      {op.state === "failed" && (
        <button
          type="button"
          aria-label={`Retry ${opLabel(op)}`}
          disabled={retry.isPending}
          onClick={() => retry.mutate(op.id)}
        >
          Retry
        </button>
      )}
      {retry.error && <ErrorNotice error={retry.error} />}
    </li>
  );
}

/** A Linear delivery on its task page (and, with `ops={false}`, its plan
 * page): "From Linear ENG-1", the banner when the issue changed after the
 * brief was captured or no longer matches (the delivery continues: U20),
 * and one row per write-back op with Retry when it failed. Everything from
 * Linear is React text. */
export function LinearBadge({ link, ops = true }: { link: LinearLink; ops?: boolean }) {
  const changed = link.changes.length > 0;
  return (
    <section className="linear-badge" aria-label="Linear">
      <p className="small">
        From Linear <LinearIssueLink identifier={link.identifier} url={link.url} />
      </p>
      {changed && (
        <div className="banner" role="status">
          <p>
            The Linear issue changed after the brief was captured ({describeChanges(link.changes)}).
          </p>
          <p className="small">
            <LinearIssueLink
              identifier={link.identifier}
              url={link.url}
              label={`Open ${link.identifier}`}
            />
            {" · "}Use Request changes to include it.
          </p>
        </div>
      )}
      {link.detached && (
        <div className="banner" role="status">
          <p>
            {link.identifier}: {link.detached}. The delivery continues.
          </p>
        </div>
      )}
      {ops && link.ops.length > 0 && (
        <ul className="linear-ops" aria-label="Linear write-back">
          {link.ops.map((op) => (
            <OpRow key={op.id} op={op} />
          ))}
        </ul>
      )}
    </section>
  );
}
