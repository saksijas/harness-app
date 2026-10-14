import { useRetryGitHubIssueOp } from "../api/queries";
import type { GitHubIssueLink, GitHubIssueOp } from "../api/types";
import { describeChanges } from "./LinearBadge";
import { useConfirm } from "./ConfirmDialog";
import { ErrorNotice } from "./Notice";
import { isHttpsUrl } from "./PrLink";

/** P2b Task 10: an issue's link, only for the API's own `https://github.com/...`
 * url (the server rebuilds it from the repo slug and number). Anything else,
 * and null, is no link. */
export function githubIssueUrl(url: string | null | undefined): string | null {
  if (!url || !url.startsWith("https://github.com/") || !isHttpsUrl(url)) return null;
  return new URL(url).host === "github.com" ? url : null;
}

/** The `owner/repo#N` reference, linked to the issue when its url is safe. */
export function GitHubIssueLink({
  reference,
  url,
  label,
}: {
  reference: string;
  url: string | null | undefined;
  label?: string;
}) {
  const href = githubIssueUrl(url);
  const text = label ?? reference;
  if (href === null) return <span>{text}</span>;
  return (
    <a href={href} rel="noreferrer noopener" target="_blank">
      {text}
    </a>
  );
}

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;
const words = (s: string) => s.replace(/_/g, " ");

/** "comment: plan approved". */
export const githubOpLabel = (op: GitHubIssueOp) => `${op.kind}: ${words(op.milestone)}`;

function OpRow({ op }: { op: GitHubIssueOp }) {
  const retry = useRetryGitHubIssueOp();
  const { confirm, dialog } = useConfirm(); // P2b Task 10 fix round 1
  const facts = [
    plural(op.attempts, "attempt"),
    op.adopted ? "found already on GitHub" : null,
    op.next_attempt_at ? `next try ${op.next_attempt_at.slice(0, 16).replace("T", " ")}` : null,
  ].filter(Boolean);
  return (
    <li>
      <span>
        {githubOpLabel(op)} · {op.state}
      </span>
      <div className="muted small">{facts.join(" · ")}</div>
      {op.error && <div className="small github-error">{op.error}</div>}
      {op.state === "failed" && (
        <button
          type="button"
          aria-label={`Retry ${githubOpLabel(op)}`}
          disabled={retry.isPending}
          onClick={() =>
            void confirm({
              title: "Post this comment again?",
              consequence: `Switchboard will check GitHub first and post "${githubOpLabel(op)}" only if it is not already there.`,
              confirmLabel: "Post it again",
              cancelLabel: "Not now",
            }).then((ok) => {
              if (ok) retry.mutate(op.id);
            })
          }
        >
          Retry
        </button>
      )}
      {retry.error && <ErrorNotice error={retry.error} />}
      {dialog}
    </li>
  );
}

/** A GitHub delivery on its task page (and, with `ops={false}`, its plan page):
 * "From GitHub acme/web#12", the banner when the issue changed after the brief
 * was captured or no longer matches (the delivery continues), and one row per
 * comment op with Retry when it failed. Everything from GitHub is React text. */
export function GitHubIssueBadge({
  link,
  ops = true,
}: {
  link: GitHubIssueLink;
  ops?: boolean;
}) {
  const changed = link.changes.length > 0;
  return (
    <section className="github-badge" aria-label="GitHub issue">
      <p className="small">
        From GitHub <GitHubIssueLink reference={link.ref} url={link.url} />
      </p>
      {changed && (
        <div className="banner" role="status">
          <p>
            The GitHub issue changed after the brief was captured ({describeChanges(link.changes)}).
          </p>
          <p className="small">
            <GitHubIssueLink reference={link.ref} url={link.url} label={`Open ${link.ref}`} />
            {" · "}Use Request changes to include it.
          </p>
        </div>
      )}
      {link.detached && (
        <div className="banner" role="status">
          <p>
            {link.ref}: {link.detached}. The delivery continues.
          </p>
        </div>
      )}
      {ops && link.ops.length > 0 && (
        <ul className="github-ops" aria-label="GitHub write-back">
          {link.ops.map((op) => (
            <OpRow key={op.id} op={op} />
          ))}
        </ul>
      )}
    </section>
  );
}
