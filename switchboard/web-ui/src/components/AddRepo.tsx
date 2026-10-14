import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import {
  keys,
  useAddRepo,
  useGithubRepos,
  useRefreshGithubRepos,
  useRepoAddStatus,
} from "../api/queries";
import type { AddRepoStatus } from "../api/types";
import { ErrorNotice } from "./Notice";
import { ListSkeleton } from "./Skeleton";

interface Props {
  /** How often the add status is polled while cloning (tests shorten it). */
  pollMs?: number;
}

/** Register a GitHub repo: pick from what the daemon's gh account can see, or
 * type owner/name. The clone runs on the server; this follows its status.
 * Every string from GitHub or the server is rendered as text. */
export function AddRepo({ pollMs = 1500 }: Props) {
  const [open, setOpen] = useState(false);
  const [filter, setFilter] = useState("");
  const [slug, setSlug] = useState("");
  const [alias, setAlias] = useState("");
  const [started, setStarted] = useState<string | null>(null);
  // A double click must post once: the form as last posted (slug + alias),
  // cleared only by a refusal; an accepted add is not sent again until the
  // form changes. The ref guards clicks before the next render.
  const sent = useRef<string | null>(null);
  const [posted, setPosted] = useState<string | null>(null);
  const picker = useGithubRepos(open);
  const refresh = useRefreshGithubRepos();
  const add = useAddRepo();
  const status = useRepoAddStatus(started, pollMs);
  const client = useQueryClient();
  const state = status.data?.state;

  useEffect(() => {
    if (state === "added" || state === "needs_root") {
      void client.invalidateQueries({ queryKey: keys.repos });
      void client.invalidateQueries({ queryKey: keys.githubRepos });
    }
  }, [state, client]);

  const wanted = slug.trim();
  const name = alias.trim();
  const form = `${wanted}\n${name}`;
  // A clone that failed may be tried again as it was.
  const again = state === "failed";
  const submit = () => {
    if (!wanted || (sent.current === form && !again)) return;
    sent.current = form;
    setPosted(form);
    setStarted(null);
    add.mutate(name ? { slug: wanted, alias: name } : { slug: wanted }, {
      onSuccess: (r) => setStarted(r.alias),
      onError: () => {
        sent.current = null;
        setPosted(null);
      },
    });
  };

  const toggle = (
    <button type="button" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
      Add repo
    </button>
  );
  if (!open) return toggle;

  const needle = filter.trim().toLowerCase();
  const shown = (picker.data?.repos ?? []).filter((r) => r.slug.toLowerCase().includes(needle));
  return (
    <>
      {toggle}
      <div className="add-repo">
        {picker.isError && <ErrorNotice error={picker.error} onRetry={() => void picker.refetch()} />}
        {picker.isPending && <ListSkeleton rows={3} label="Loading your GitHub repos" />}
        {picker.data && (
          <>
            <div className="row">
              <label className="grow">
                Filter
                <input value={filter} onChange={(e) => setFilter(e.target.value)} />
              </label>
              <button
                type="button"
                disabled={refresh.isPending}
                onClick={() => refresh.mutate()}
              >
                Refresh list
              </button>
            </div>
            {picker.data.stale && (
              <p className="muted small">
                GitHub could not be refreshed: this is an older list.
              </p>
            )}
            {refresh.isError && <ErrorNotice error={refresh.error} />}
            {shown.length === 0 ? (
              <p className="muted small">No repos match.</p>
            ) : (
              <ul className="picker" aria-label="GitHub repos">
                {shown.map((r) => (
                  <li key={r.slug}>
                    <button
                      type="button"
                      className={r.slug === wanted ? "selected" : undefined}
                      disabled={r.registered}
                      onClick={() => setSlug(r.slug)}
                    >
                      {r.slug}{" "}
                      <span className="muted small">
                        {r.visibility}
                        {r.registered ? `, added as ${r.alias ?? "?"}` : ""}
                      </span>
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
        <label>
          Repository (owner/name)
          <input
            value={slug}
            autoCapitalize="off"
            autoCorrect="off"
            spellCheck={false}
            onChange={(e) => setSlug(e.target.value)}
          />
        </label>
        <label>
          Alias (optional)
          <input
            value={alias}
            autoCapitalize="off"
            autoCorrect="off"
            spellCheck={false}
            onChange={(e) => setAlias(e.target.value)}
          />
        </label>
        {add.isError && <ErrorNotice error={add.error} />}
        <button
          type="button"
          className="primary"
          disabled={!wanted || add.isPending || (posted === form && !again)}
          onClick={submit}
        >
          {`Add ${wanted}`}
        </button>
        {started && <AddProgress alias={started} status={status.data} error={status.error} />}
      </div>
    </>
  );
}

function AddProgress({
  alias,
  status,
  error,
}: {
  alias: string;
  status: AddRepoStatus | undefined;
  error: Error | null;
}) {
  if (error) return <ErrorNotice error={error} />;
  switch (status?.state) {
    case undefined:
    case "cloning":
      return <p className="muted">cloning…</p>;
    case "added":
      return <p>added {alias}</p>;
    case "needs_root":
      return <RootSteps alias={alias} steps={status.root_steps ?? []} />;
    case "failed":
      return <p role="alert">{status.reason || `adding ${alias} failed`}</p>;
    default:
      return <p className="muted">The status of {alias} is unknown.</p>;
  }
}

/** Server mode: registered, but tasks start only after root hardens `.git`. */
function RootSteps({ alias, steps }: { alias: string; steps: string[] }) {
  const [copied, setCopied] = useState(false);
  const text = steps.join("\n");
  const clipboard = typeof navigator !== "undefined" ? navigator.clipboard : undefined;
  return (
    <div>
      <p>added {alias}, but no task starts on it until root runs:</p>
      <pre className="input" aria-label="Commands for root">
        {text}
      </pre>
      {clipboard && steps.length > 0 && (
        <button
          type="button"
          onClick={() =>
            void clipboard.writeText(text).then(
              () => setCopied(true),
              () => setCopied(false),
            )
          }
        >
          {copied ? "Copied" : "Copy commands"}
        </button>
      )}
    </div>
  );
}
