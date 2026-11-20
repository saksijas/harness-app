// 088 T10 (spec §3, §6): one crew ask as a DecisionCard. Another person's ask
// has no choices ("Theirs to rule."). Take recommendation, Forward and Reverse
// are dropped (088 R2), whatever the API still lists.
// Ask cards (2026-11-20): the card says what is being decided.
// - A verdict ask shows the PR as the refresh job last read it (its title,
//   author, diff stat, description, files, a link) above Approve verdict.
// - Any other ask shows its options (crew's `· options: A | B` tail, and the
//   default) as radios and a text box that is always there; one "Submit
//   answer" sends the picked option or the typed words. Skip stays beside it.
import { useState } from "react";
import { ageText, askTitle, type CrewAsk, type CrewGroup, type CrewVerdict } from "../../api/crewDesk";
import type { Status } from "../../lib/status";
import { DecisionCard, type DecisionChoice } from "../DecisionCard";
import { ErrorNotice, Notice } from "../Notice";
import { Badge, Button } from "../ui";

const STATUS: Record<CrewGroup, Status> = {
  t2: "needs_you",
  past_due: "needs_you",
  open: "waiting",
  alarms: "stuck",
  decided: "done",
};

/** Files listed on the card before "and N more". */
const FILES_SHOWN = 10;
/** A description longer than this starts cut, with "Show more". */
const BODY_LONG = 600;

const same = (a: string, b: string) => a.trim().toLowerCase() === b.trim().toLowerCase();

/** The radios: crew's options, with the default first when it is not one of them. */
export function askOptions(ask: CrewAsk, withDefault: boolean): string[] {
  const options = ask.options ?? [];
  const def = withDefault ? ask.default : null;
  return def && !options.some((o) => same(o, def)) ? [def, ...options] : options;
}

/** The PR a verdict ask approves, as the refresh job last read it. */
function VerdictPr({ v }: { v: CrewVerdict }) {
  const [all, setAll] = useState(false);
  const read = v.head_sha !== null && v.head_sha !== undefined;
  const moved = read && !v.head_sha!.toLowerCase().startsWith(v.sha.toLowerCase());
  const files = v.files ?? [];
  const total = v.changed_files ?? files.length;
  const body = v.body ?? "";
  const long = body.length > BODY_LONG;
  const stat =
    read && v.additions !== null && v.deletions !== null
      ? `+${v.additions} −${v.deletions} · ${total} ${total === 1 ? "file" : "files"}`
      : null;
  return (
    <div className="crew-pr">
      <p className="muted small crew-num">
        {[v.author && `by ${v.author}`, stat, `asked at ${v.sha}`, read && `head ${v.head_sha!.slice(0, 7)}`]
          .filter(Boolean)
          .join(" · ")}
      </p>
      {!read && <Notice tone="info">The PR's details are not read yet. Refresh to read them.</Notice>}
      {moved && <Notice tone="warning">The PR changed since this ask, so the approval will be refused.</Notice>}
      {body && (
        <div className="crew-pr-part">
          <h4>Description</h4>
          <p className={`crew-pr-body${long && !all ? " cut" : ""}`}>{body}</p>
          {long && (
            <Button variant="ghost" aria-expanded={all} onClick={() => setAll((on) => !on)}>
              {all ? "Show less" : "Show more"}
            </Button>
          )}
        </div>
      )}
      {read && !body && <p className="muted small">The PR has no description.</p>}
      {files.length > 0 && (
        <div className="crew-pr-part">
          <h4>Files</h4>
          <ul className="crew-pr-files">
            {files.slice(0, FILES_SHOWN).map((f) => (
              <li key={f.path}>
                <code>{f.path}</code>
                {f.additions != null && f.deletions != null && (
                  <span className="muted crew-num">
                    +{f.additions} −{f.deletions}
                  </span>
                )}
              </li>
            ))}
          </ul>
          {total > FILES_SHOWN && <p className="muted small crew-num">and {total - Math.min(files.length, FILES_SHOWN)} more</p>}
        </div>
      )}
    </div>
  );
}

export function CrewAskCard({
  ask,
  group,
  mine,
  busy,
  error,
  picked: picked_,
  onPick,
  onDefault,
  onAnswer,
  onSkip,
  onVerdict,
}: {
  ask: CrewAsk;
  group: CrewGroup;
  mine: boolean;
  busy: boolean;
  /** A refusal in crew's words, or a failed call. */
  error: unknown;
  /** Set when the ask may join a bulk Apply defaults. */
  picked?: boolean;
  onPick?: (on: boolean) => void;
  onDefault: () => void;
  /** Resolves true once ruled; the text is kept when it was refused or failed. */
  onAnswer: (text: string) => Promise<boolean>;
  onSkip: () => void;
  onVerdict: () => void;
}) {
  const [text, setText] = useState("");
  const [choice, setChoice] = useState<string | null>(null);
  // an ask crew cannot name (no ask id, issue or subject) gets no action
  const named = !!(ask.ask_id ?? ask.issue ?? ask.subject);
  const can = (a: string) => mine && named && (ask.actions as string[]).includes(a);
  const v = ask.verdict ?? null;
  const verdict = can("verdict") && v;
  const answers = can("answer");
  const options = askOptions(ask, can("default"));
  const isDefault = (o: string) => can("default") && !!ask.default && same(o, ask.default);
  // the default starts picked (Submit then applies it), until you pick or type
  const picked = choice ?? (text.trim() ? null : (options.find(isDefault) ?? null));
  const typed = text.trim();
  const choices: DecisionChoice[] = [];
  if (verdict) choices.push({ label: "Approve verdict", tone: "primary", onChoose: onVerdict });
  // Skip sits beside Submit answer; alone, it is the card's one choice
  else if (can("skip") && !answers) choices.push({ label: "Skip", onChoose: onSkip });
  const age = ageText(ask.age_hours);
  const id = ask.ask_id ?? ask.issue ?? "ask";
  const issue = ask.issue ?? ask.subject ?? "";
  // a verdict ask with no name of its own takes the PR's title
  const title = !ask.title && v?.title ? (issue ? `${v.title} (${issue})` : v.title) : askTitle(ask);
  const submit = () => {
    if (typed) {
      void onAnswer(typed).then((ok) => {
        if (ok) setText("");
      });
    } else if (picked && isDefault(picked)) onDefault();
    else if (picked) void onAnswer(picked);
  };
  return (
    <DecisionCard
      kind="crew_ask"
      avatar={{ role: ask.person, status: STATUS[group] }}
      title={title}
      choices={choices}
      busy={busy}
      body={
        <div className="crew-ask-body">
          {v ? (
            <>
              <p>
                Approve PR #{v.pr} for the {v.cls} class.
              </p>
              <p className="muted small">{ask.question}</p>
            </>
          ) : (
            <p>{ask.question}</p>
          )}
          {!answers && ask.default && <p className="muted small">Default: {ask.default}</p>}
          {!answers && !v && options.length > 0 && <p className="muted small">Options: {(ask.options ?? []).join(" · ")}</p>}
          {(age || ask.by_date) && (
            <p className="muted small crew-num">{[age, ask.by_date && `due ${ask.by_date}`].filter(Boolean).join(" · ")}</p>
          )}
          {v && <VerdictPr v={v} />}
          {(v?.url || ask.url) && (
            <p className="small crew-ask-links">
              {v?.url && (
                <a href={v.url} target="_blank" rel="noreferrer noopener">
                  Open PR #{v.pr} on GitHub<span className="sr-only"> (opens in a new tab)</span>
                </a>
              )}
              {ask.url && (
                <a href={ask.url} target="_blank" rel="noreferrer noopener">
                  Open {ask.issue ?? "the ask"} in Linear<span className="sr-only"> (opens in a new tab)</span>
                </a>
              )}
            </p>
          )}
          {!mine && <p className="muted small">Theirs to rule.</p>}
          {answers && !verdict && (
            <form
              className="crew-ask-answer"
              onSubmit={(event) => {
                event.preventDefault();
                submit();
              }}
            >
              {options.length > 0 && (
                <fieldset className="crew-ask-options" disabled={busy}>
                  <legend>Options</legend>
                  {options.map((o) => (
                    <label key={o} className="crew-ask-option">
                      <input
                        type="radio"
                        name={`crew-option-${id}`}
                        checked={picked === o}
                        onChange={() => {
                          setChoice(o);
                          setText("");
                        }}
                      />
                      <span className="crew-ask-option-text">{o}</span>
                      {isDefault(o) && <Badge tone="neutral">Default</Badge>}
                    </label>
                  ))}
                </fieldset>
              )}
              <label htmlFor={`crew-answer-${id}`}>{options.length > 0 ? "Or write your own answer" : "Your answer"}</label>
              <textarea
                id={`crew-answer-${id}`}
                name="answer"
                autoComplete="off"
                rows={2}
                maxLength={8000}
                value={text}
                disabled={busy}
                onChange={(event) => {
                  setText(event.target.value);
                  if (event.target.value.trim()) setChoice(null);
                }}
              />
              <div className="crew-ask-answer-actions">
                <Button type="submit" variant="primary" loading={busy} disabled={busy || (!typed && !picked)}>
                  Submit answer
                </Button>
                {can("skip") && (
                  <Button onClick={onSkip} disabled={busy}>
                    Skip
                  </Button>
                )}
              </div>
            </form>
          )}
          {onPick && (
            <label className="crew-ask-pick">
              <input type="checkbox" checked={!!picked_} onChange={(e) => onPick(e.target.checked)} disabled={busy} />
              Pick for Apply defaults
            </label>
          )}
          {typeof error === "string" ? (
            <Notice tone="error" title="Crew refused">
              {error}
            </Notice>
          ) : error ? (
            <ErrorNotice error={error} title="Could not rule" />
          ) : null}
        </div>
      }
    />
  );
}
