// P5a Task 8: the Improve page, written for a non-engineer. Lives in Settings
// (`/settings/improve`; `/improve` leads here). Four sections: the operator's
// bucket list, the ideas the helpers found, a box to paste ideas into, and the
// week's spend and last runs.
//
// Everything a helper wrote (titles, summaries, details) is untrusted text. It
// is rendered as plain text only: never markdown, never HTML.
//
// asks Task 5: ideas from what agents had to ask you come first. One with a
// grant offer (Core's, `idea.offer`) shows Make this grant instead of Start.
//
// 032 Task 4: the Research Scout's rated proposals (`idea.proposal`) have
// their own group, ranked for you first (033), with the stars, effort, risk,
// why, where it lands, the evidence links (as text) and the draft brief Start
// carries.
// "Research Scout" lists the studies and takes a link to study.
//
// 033 Task 4: "What Switchboard learned": the preferences memory planner and
// reviewer agents read (each line with its section, who wrote it and the
// rows it came from; edit, delete, Keep an Inbox line, add one), and the
// ladder of trust per kind of proposal. A proposal shows its ranked score.
import { useState } from "react";
import { Link } from "react-router";
import { toast } from "sonner";
import {
  dismissIdea,
  useBucket,
  useGrantIdea, // asks Task 5
  useImprove,
  usePasteIdeas,
  usePrefChange, // 033 Task 4
  useQueueStudy, // 032 Task 4
  useSaveBucket,
  useStartIdea,
} from "../api/queries";
import type { Idea, LadderRow, Pref, Proposal, Study } from "../api/types";
import { useConfirm } from "../components/ConfirmDialog";
import { EmptyState } from "../components/EmptyState";
import { ErrorNotice, Notice } from "../components/Notice";
import { CardSkeleton, ListSkeleton } from "../components/Skeleton";
import { ago } from "../lib/format";
import { plainError } from "../lib/plainError";
import { withUndo } from "../lib/undo";

const SOURCES: { id: string; label: string; intro?: string }[] = [
  // asks Task 5: first, as it is about your own time
  {
    id: "asks",
    label: "From what agents asked you",
    intro: "Things you had to allow, decide or finish by hand, more than once. Nothing changes until you tap.",
  },
  // end asks Task 5
  // 032 Task 4
  {
    id: "proposal",
    label: "Research Scout proposals",
    intro: "Upgrades from studying similar projects, ranked for you first. Nothing starts until you tap Start.",
  },
  // end 032 Task 4
  // 033 Task 4: rung 3's prompt and checklist proposals
  {
    id: "prefs",
    label: "From what Switchboard learned",
    intro: "Prompt and review checklist changes from your repeated corrections. Nothing changes until you tap Start.",
  },
  // end 033 Task 4
  { id: "miner", label: "From your past work" },
  { id: "scout", label: "From the web" },
  { id: "paste", label: "Pasted by you" },
  { id: "ux", label: "Found in the dashboard" },
  { id: "agent", label: "Reported by an agent" },
];

const HELPERS: Record<string, { label: string; note?: string }> = {
  miner: { label: "Past-work check" },
  scout: { label: "Web check" },
  ux: {
    label: "Dashboard check",
    note: "Right now it files only accessibility problems; the review by a model is not switched on yet.",
  },
  asks: { label: "Asks check" }, // asks Task 5
};

// 032 Task 4
const RISK: Record<string, string> = { low: "low risk", medium: "some risk", high: "high risk" };
const EFFORT: Record<string, string> = { S: "small", M: "medium", L: "large" };

// 033 Task 4: the score for you, then the rating, then the newest (spec §4,
// as the digest ranks). The API lists findings oldest first, so a later one
// is newer.
function byRank(all: Idea[]): (a: Idea, b: Idea) => number {
  const at = new Map(all.map((f, i) => [f.id, i]));
  const rank = (f: Idea) => f.proposal?.score ?? f.proposal?.rating ?? 0;
  return (a, b) =>
    rank(b) - rank(a) ||
    (b.proposal?.rating ?? 0) - (a.proposal?.rating ?? 0) ||
    (at.get(b.id) ?? 0) - (at.get(a.id) ?? 0);
}
// end 033 Task 4

function stars(rating: number): string {
  const n = Math.max(0, Math.min(5, Math.round(rating)));
  return "\u2605".repeat(n) + "\u2606".repeat(5 - n);
}

function ProposalDetail({ p }: { p: Proposal }) {
  return (
    <>
      <p className="improve-stars">
        <span aria-label={`Rated ${p.rating} of 5`}>{stars(p.rating)}</span>{" "}
        {/* 033 Task 4 */}
        {p.score != null && p.score !== p.rating && (
          <span className="muted small">ranked {p.score.toFixed(1)} for you · </span>
        )}
        <span className="muted small">
          {EFFORT[p.effort] ?? p.effort} job · {RISK[p.risk] ?? p.risk}
          {p.fit && p.fit !== "new" ? ` · extends roadmap item ${p.fit}` : " · new to the roadmap"}
        </span>
      </p>
      {p.value && <p>{p.value}</p>}
      {p.lands && <p className="small">Lands in: {p.lands}</p>}
      {p.study_url && <p className="muted small">Studied: {p.study_url}</p>}
      <details className="manual">
        <summary>Why, evidence and the draft brief</summary>
        {p.why && <p className="small">{p.why}</p>}
        {p.links.length > 0 && (
          <ul className="improve-links small" aria-label="Evidence">
            {p.links.map((link) => (
              <li key={link}>
                <code>{link}</code>
              </li>
            ))}
          </ul>
        )}
        {p.brief && <pre className="improve-detail">{p.brief}</pre>}
      </details>
    </>
  );
}
// end 032 Task 4

function savings(idea: Idea): string | null {
  const parts: string[] = [];
  if (idea.est_minutes_saved) parts.push(`${Math.round(idea.est_minutes_saved)} min`);
  if (idea.est_usd_saved) parts.push(`$${idea.est_usd_saved.toFixed(2)}`);
  return parts.length ? `Could save about ${parts.join(" and ")} a week` : null;
}

function BucketList() {
  const bucket = useBucket();
  const save = useSaveBucket();
  const [draft, setDraft] = useState<string | null>(null);
  const [saved, setSaved] = useState<{ added: number; refused: string[] } | null>(null);
  const text = draft ?? bucket.data?.text ?? "";
  const dirty = draft !== null && draft !== bucket.data?.text;
  return (
    <section className="card" aria-labelledby="bucket-heading">
      <h2 id="bucket-heading">Your bucket list</h2>
      <p className="muted small">
        Things you want improved, one per line, like <code>- [ ] Make the home page faster</code>. Add{" "}
        <code>repo:name</code> to pick the project. A line starting <code>- [x]</code> is done. Spare time is used to
        work through the list.
      </p>
      {bucket.isError && <ErrorNotice error={bucket.error} onRetry={() => void bucket.refetch()} />}
      {bucket.isPending && <CardSkeleton label="Loading your bucket list" />}
      {bucket.data && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            if (!bucket.data || !dirty) return;
            setSaved(null);
            save.mutate(
              { text, etag: bucket.data.etag },
              {
                onSuccess: (res) => {
                  setDraft(null);
                  setSaved({ added: res.added.length, refused: res.refused });
                },
              },
            );
          }}
        >
          <label htmlFor="bucket-text" className="sr-only">
            Bucket list
          </label>
          <textarea
            id="bucket-text"
            className="improve-box"
            rows={8}
            value={text}
            onChange={(event) => setDraft(event.target.value)}
          />
          <div className="actions">
            <button type="submit" className="primary" disabled={!dirty || save.isPending}>
              {save.isPending ? "Saving…" : "Save"}
            </button>
          </div>
          {save.isError && (
            <ErrorNotice
              error={save.error}
              onRetry={undefined}
              title="Not saved. Your text is still here."
            />
          )}
          {saved && (
            <Notice tone="success">
              Saved. {saved.added} new item{saved.added === 1 ? "" : "s"} added.
              {saved.refused.map((r) => (
                <span key={r} className="improve-refused">
                  {" "}
                  {r}
                </span>
              ))}
            </Notice>
          )}
        </form>
      )}
    </section>
  );
}

function IdeaCard({
  idea,
  onStart,
  onGrant,
  onDismiss,
  busy,
}: {
  idea: Idea;
  onStart: (idea: Idea) => void;
  onGrant: (idea: Idea) => void; // asks Task 5
  onDismiss: (idea: Idea) => void;
  busy: boolean;
}) {
  const worth = savings(idea);
  return (
    <article className="improve-card" aria-label={idea.title}>
      <h4>{idea.title}</h4>
      {idea.proposal ? <ProposalDetail p={idea.proposal} /> : idea.summary && <p>{idea.summary}</p>}
      <p className="muted small">
        {worth}
        {worth && idea.needs_confirmation && " · "}
        {idea.needs_confirmation && <strong>Not measured yet</strong>}
      </p>
      {idea.detail && (
        <details className="manual">
          <summary>More detail</summary>
          <pre className="improve-detail">{idea.detail}</pre>
        </details>
      )}
      {idea.state === "new" ? (
        <div className="actions">
          {/* asks Task 5: a grant idea is applied by your tap, never built */}
          {idea.offer ? (
            <button
              type="button"
              className="primary"
              disabled={busy}
              aria-label={`Make this grant: ${idea.title}`}
              onClick={() => onGrant(idea)}
            >
              {busy ? "Granting…" : "Make this grant"}
            </button>
          ) : (
            <button
              type="button"
              className="primary"
              disabled={busy}
              aria-label={`Start: ${idea.title}`}
              onClick={() => onStart(idea)}
            >
              {busy ? "Starting…" : "Start"}
            </button>
          )}
          {/* end asks Task 5 */}
          <button type="button" disabled={busy} aria-label={`Dismiss: ${idea.title}`} onClick={() => onDismiss(idea)}>
            Dismiss
          </button>
        </div>
      ) : idea.state === "starting" ? (
        <p className="muted small">Starting…</p>
      ) : (
        <p className="small">
          {idea.state === "done" ? "Done." : "Started."}{" "}
          {idea.task_id && <Link to={`/tasks/${idea.task_id}`}>See the task</Link>}
        </p>
      )}
    </article>
  );
}

function Ideas() {
  const improve = useImprove();
  const start = useStartIdea();
  const grantIdea = useGrantIdea(); // asks Task 5
  const { confirm, dialog } = useConfirm();
  const [hidden, setHidden] = useState<ReadonlySet<string>>(new Set());
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set());
  const [error, setError] = useState<unknown>(null);
  const flag = (set: (f: (s: ReadonlySet<string>) => ReadonlySet<string>) => void, id: string, on: boolean) =>
    set((s) => {
      const next = new Set(s);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });

  const onStart = async (idea: Idea) => {
    setError(null);
    // The second yes is its own question and its own request field. Without
    // it the server refuses a not-yet-measured idea.
    if (idea.needs_confirmation) {
      const yes = await confirm({
        title: "Start an idea that isn't measured yet?",
        consequence: idea.confirm_text ?? "This change isn't measured yet. Start anyway?",
        confirmLabel: "Start anyway",
        cancelLabel: "Not now",
      });
      if (!yes) return;
    }
    flag(setBusy, idea.id, true);
    try {
      await start.mutateAsync({ id: idea.id, confirmUnmeasured: idea.needs_confirmation });
      toast.success("Started. It will show up in Tasks.");
    } catch (e) {
      setError(e);
    } finally {
      flag(setBusy, idea.id, false);
    }
  };

  // asks Task 5: the confirm names Core's offer (its scope), and where to undo it.
  const onGrant = async (idea: Idea) => {
    if (!idea.offer) return;
    setError(null);
    const yes = await confirm({
      title: "Make this grant?",
      consequence: `${idea.offer.label}. Agents will no longer ask you for this. You can revoke it in Settings → Permission grants.`,
      confirmLabel: "Make this grant",
      cancelLabel: "Not now",
    });
    if (!yes) return;
    flag(setBusy, idea.id, true);
    try {
      await grantIdea.mutateAsync(idea.id);
      toast.success("Granted. You can revoke it in Settings → Permission grants.");
    } catch (e) {
      setError(e);
    } finally {
      flag(setBusy, idea.id, false);
    }
  };
  // end asks Task 5

  const onDismiss = (idea: Idea) => {
    flag(setHidden, idea.id, true);
    withUndo(
      "Idea dismissed",
      async () => {
        try {
          await dismissIdea(idea.id);
        } catch (e) {
          flag(setHidden, idea.id, false);
          throw e;
        }
      },
      () => flag(setHidden, idea.id, false),
      { deferred: true },
    );
  };

  const shown = (improve.data?.findings ?? []).filter((f) => !hidden.has(f.id));
  return (
    <section className="card" aria-labelledby="ideas-heading">
      <h2 id="ideas-heading">Ideas found</h2>
      {dialog}
      {improve.isError && <ErrorNotice error={improve.error} onRetry={() => void improve.refetch()} />}
      {improve.isPending && <ListSkeleton rows={2} label="Loading ideas" />}
      {error !== null && <Notice tone="error">{plainError(error)}</Notice>}
      {improve.data && shown.length === 0 && (
        <EmptyState
          title="No ideas yet"
          body="Ideas appear here after the weekly checks run, or you can paste some below."
        />
      )}
      {SOURCES.map(({ id, label, intro }) => {
        // 032 Task 4: proposals in their own group, best ranked first
        const group =
          id === "proposal"
            ? shown.filter((f) => f.proposal).sort(byRank(shown))
            : shown.filter((f) => f.source === id && !f.proposal);
        if (group.length === 0) return null;
        return (
          <div key={id} className="improve-group">
            <h3>{label}</h3>
            {intro && <p className="muted small">{intro}</p>}
            <ul className="improve-list">
              {group.map((idea) => (
                <li key={idea.id}>
                  <IdeaCard
                    idea={idea}
                    busy={busy.has(idea.id)}
                    onStart={(i) => void onStart(i)}
                    onGrant={(i) => void onGrant(i)}
                    onDismiss={onDismiss}
                  />
                </li>
              ))}
            </ul>
          </div>
        );
      })}
    </section>
  );
}

function PasteIdeas() {
  const paste = usePasteIdeas();
  const [text, setText] = useState("");
  const added = paste.data?.added;
  return (
    <section className="card" aria-labelledby="paste-heading">
      <h2 id="paste-heading">Paste ideas</h2>
      <p className="muted small">Paste a list from Grok or anywhere else, one idea per line. They show up above to start or dismiss.</p>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (text.trim()) paste.mutate(text, { onSuccess: () => setText("") });
        }}
      >
        <label htmlFor="paste-text" className="sr-only">
          Paste a list of ideas
        </label>
        <textarea id="paste-text" className="improve-box" rows={5} value={text} onChange={(e) => setText(e.target.value)} />
        <div className="actions">
          <button type="submit" disabled={!text.trim() || paste.isPending}>
            {paste.isPending ? "Adding…" : "Add ideas"}
          </button>
        </div>
      </form>
      {paste.isError && <ErrorNotice error={paste.error} />}
      {added !== undefined && (
        <Notice tone="info">{added === 0 ? "No new ideas in that text." : `Added ${added} idea${added === 1 ? "" : "s"}.`}</Notice>
      )}
    </section>
  );
}

// 032 Task 4
const STUDY_STATE: Record<string, string> = {
  queued: "waiting",
  studying: "being studied",
  studied: "studied",
  failed: "could not be studied",
};
const STUDY_SOURCE: Record<string, string> = {
  chat: "you asked",
  discovery: "found on GitHub",
  followup: "a follow-up",
};

function StudyRow({ s }: { s: Study }) {
  return (
    <li>
      <code>{s.url}</code>{" "}
      <span className="muted small">
        {STUDY_STATE[s.state] ?? s.state} · {STUDY_SOURCE[s.source] ?? s.source}
        {s.reason ? ` · ${s.reason}` : ""}
      </span>
    </li>
  );
}

function ResearchScout() {
  const improve = useImprove();
  const queue = useQueueStudy();
  const [url, setUrl] = useState("");
  const studies = improve.data?.studies ?? [];
  return (
    <section className="card" aria-labelledby="scout-heading">
      <h2 id="scout-heading">Research Scout</h2>
      <p className="muted small">
        Studies a project or page like Switchboard, Monday to Thursday on spare quota, and adds rated proposals above.
        On Friday you get one Upgrade list. It never starts work by itself.
      </p>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (url.trim()) queue.mutate(url.trim(), { onSuccess: () => setUrl("") });
        }}
      >
        <label htmlFor="study-url">Study a link</label>
        <input
          id="study-url"
          type="url"
          inputMode="url"
          placeholder="https://github.com/owner/repo"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
        />
        <div className="actions">
          <button type="submit" disabled={!url.trim() || queue.isPending}>
            {queue.isPending ? "Adding…" : "Add to the study list"}
          </button>
        </div>
      </form>
      {queue.isError && <ErrorNotice error={queue.error} />}
      {queue.data && (
        <Notice tone="info">{queue.data.queued ? "Added to the study list." : "That link is already on the list."}</Notice>
      )}
      {studies.length > 0 && (
        <ul className="improve-studies" aria-label="Studies">
          {studies.map((s) => (
            <StudyRow key={s.id} s={s} />
          ))}
        </ul>
      )}
    </section>
  );
}
// end 032 Task 4

function ThisWeek() {
  const improve = useImprove();
  const data = improve.data;
  return (
    <section className="card" aria-labelledby="week-heading">
      <h2 id="week-heading">This week</h2>
      {improve.isPending && <CardSkeleton label="Loading this week" />}
      {data && (
        <>
          <p>
            Spent ${data.spend.week_usd.toFixed(2)} of ${data.spend.cap_usd.toFixed(2)} on improving Switchboard.
          </p>
          <progress
            className="improve-meter"
            aria-label="Spent this week"
            value={Math.min(data.spend.week_usd, data.spend.cap_usd)}
            max={data.spend.cap_usd || 1}
          />
          {!data.enabled && <Notice tone="info">The helpers are switched off in the config file.</Notice>}
          <ul className="improve-helpers">
            {data.helpers.map((h) => {
              const info = HELPERS[h.name] ?? { label: h.name };
              return (
                <li key={h.name}>
                  <strong>{info.label}</strong>{" "}
                  <span className="muted">{h.last_run ? `ran ${ago(h.last_run)}` : "has not run yet"}</span>
                  {info.note && <span className="muted small improve-note"> {info.note}</span>}
                </li>
              );
            })}
          </ul>
        </>
      )}
    </section>
  );
}

// 033 Task 4
const SECTIONS: Record<string, string> = {
  rules: "Rules",
  facts: "Facts",
  patterns: "Patterns",
  inbox: "Inbox (agents don't read it until you keep a line)",
};
const PROVENANCE: Record<string, string> = {
  operator: "your words",
  core: "from your actions",
  untrusted: "written by an agent or a PR",
};

function PrefRow({ p }: { p: Pref }) {
  const change = usePrefChange();
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(p.text);
  return (
    <li>
      {editing ? (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            change.mutate({ op: "edit", id: p.id, text }, { onSuccess: () => setEditing(false) });
          }}
        >
          <label htmlFor={`pref-${p.id}`}>Edit this line</label>
          <input id={`pref-${p.id}`} value={text} maxLength={300} onChange={(e) => setText(e.target.value)} />
          <div className="actions">
            <button type="submit" disabled={!text.trim() || change.isPending}>
              Save
            </button>
            <button type="button" className="secondary" onClick={() => setEditing(false)}>
              Cancel
            </button>
          </div>
        </form>
      ) : (
        <span>{p.text}</span>
      )}{" "}
      <span className="muted small">
        {PROVENANCE[p.provenance] ?? p.provenance}
        {p.sources.length > 0 ? ` · from ${p.sources.join(", ")}` : ""}
      </span>
      {!editing && (
        <div className="actions">
          {p.section === "inbox" && (
            <button type="button" disabled={change.isPending} onClick={() => change.mutate({ op: "keep", id: p.id })}>
              Keep
            </button>
          )}
          <button type="button" className="secondary" onClick={() => setEditing(true)}>
            Edit
          </button>
          <button
            type="button"
            className="secondary"
            disabled={change.isPending}
            onClick={() => change.mutate({ op: "delete", id: p.id })}
          >
            Delete
          </button>
        </div>
      )}
      {change.isError && <ErrorNotice error={change.error} />}
    </li>
  );
}

function LadderLine({ row }: { row: LadderRow }) {
  return (
    <li>
      <strong>{row.category}</strong>{" "}
      <span className="muted small">
        step {row.rung} of 4 ({row.rung_name}) · {row.decisions} decided · {row.clean} clean in the current run
      </span>
    </li>
  );
}

function Learned() {
  const improve = useImprove();
  const add = usePrefChange();
  const [text, setText] = useState("");
  const data = improve.data;
  const prefs = data?.prefs ?? [];
  const ladder = data?.ladder ?? [];
  return (
    <section className="card" aria-labelledby="learned-heading">
      <h2 id="learned-heading">What Switchboard learned</h2>
      <p className="muted small">
        From what you started, dismissed, merged and wrote. Planning and review agents read these lines. A line never
        widens a permission or skips a gate: those live in Settings → Permission grants and the repo config.
      </p>
      {improve.isPending && <ListSkeleton label="Loading what was learned" />}
      {data?.prefs_cap ? (
        <p className="muted small">
          {data.prefs_chars ?? 0} of {data.prefs_cap} characters used.
        </p>
      ) : null}
      {Object.entries(SECTIONS).map(([id, label]) => {
        const lines = prefs.filter((p) => p.section === id);
        if (lines.length === 0) return null;
        return (
          <div key={id}>
            <h3>{label}</h3>
            <ul className="improve-prefs" aria-label={label}>
              {lines.map((p) => (
                <PrefRow key={p.id} p={p} />
              ))}
            </ul>
          </div>
        );
      })}
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (text.trim())
            add.mutate({ op: "add", section: "rules", text: text.trim() }, { onSuccess: () => setText("") });
        }}
      >
        <label htmlFor="pref-new">Add a preference</label>
        <input
          id="pref-new"
          value={text}
          maxLength={300}
          placeholder="Plans list the risks first"
          onChange={(e) => setText(e.target.value)}
        />
        <div className="actions">
          <button type="submit" disabled={!text.trim() || add.isPending}>
            Add
          </button>
        </div>
      </form>
      {add.isError && <ErrorNotice error={add.error} />}
      {data && ladder.length > 0 && (
        <>
          <h3>Trust by kind of proposal</h3>
          <p className="muted small">
            {data.auto_start
              ? "A kind that earned it (9 of its last 10 started and merged as-is) may be started by Switchboard. You still approve the plan and merge. One dismissal steps it back."
              : "Auto-start is off: nothing starts until you tap Start."}
          </p>
          <ul className="improve-ladder" aria-label="Trust by kind">
            {ladder.map((row) => (
              <LadderLine key={row.category} row={row} />
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
// end 033 Task 4

export function Improve() {
  return (
    <>
      <BucketList />
      <Ideas />
      <PasteIdeas />
      <ResearchScout /> {/* 032 Task 4 */}
      <Learned /> {/* 033 Task 4 */}
      <ThisWeek />
    </>
  );
}
