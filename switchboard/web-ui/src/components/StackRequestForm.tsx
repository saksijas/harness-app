import { useState } from "react";
import { useNavigate } from "react-router";
import { ApiError } from "../api/client";
import { useCreateStackReview, usePersonas, useRepos } from "../api/queries";
import type { NewStackReview, StackRefusal, StackReview } from "../api/types";
import { personasForMode } from "../lib/modes";
import { previewLabel, reorder, splitUrls } from "../lib/stack";
import { plainError } from "./Notice";

/** A stack refusal's detail ({kind, reason, fix, suggested_order}), if the
 * error carries one. */
export function stackRefusalOf(error: unknown): StackRefusal | null {
  if (!(error instanceof ApiError) || !error.detail || typeof error.detail !== "object") return null;
  const d = error.detail as Partial<StackRefusal>;
  if (typeof d.kind !== "string" || typeof d.reason !== "string") return null;
  return {
    kind: d.kind,
    reason: d.reason,
    fix: typeof d.fix === "string" ? d.fix : "",
    suggested_order: Array.isArray(d.suggested_order) ? d.suggested_order : null,
  };
}

/** M4b Task 16: "Review stack". The operator pastes the PR links bottom
 * first; the server checks the order against GitHub. A refusal shows its
 * reason and fix; a suggested order is a button that only rewrites the
 * links (never sends). The repo choice appears only when the server could
 * not tell which registered repo is meant. */
/** The `owner/repo` of a GitHub PR link, or null. */
function slugOf(word: string | undefined): string | null {
  const m = word ? /^https:\/\/github\.com\/([^/]+)\/([^/]+)\/pull\//.exec(word) : null;
  return m ? `${m[1]}/${m[2]}`.toLowerCase() : null;
}

export function StackRequestForm({
  onCreated,
  initialText = "",
}: {
  onCreated?: (review: StackReview) => void;
  /** M4b final fix 7: links to start from (a refused start's way out). */
  initialText?: string;
}) {
  const navigate = useNavigate();
  const personas = usePersonas(false);
  const repos = useRepos();
  const create = useCreateStackReview();
  const [text, setText] = useState(initialText);
  const [picks, setPicks] = useState<{ pr: string; stack: string }>({ pr: "", stack: "" });
  const [repo, setRepo] = useState("");
  const words = splitUrls(text);
  const choices = personasForMode(personas.data ?? [], "review_stack");
  const refusal = stackRefusalOf(create.error);
  const [askRepo, setAskRepo] = useState(false);
  const suggested = refusal?.suggested_order ?? null;
  // M4b final fix 13: a picked persona that is no longer available is
  // shown and blocks Review; it is never swapped for the default. Cooling
  // accounts do not make a persona unavailable (capacity, not config).
  const lost = (["pr", "stack"] as const).flatMap((slot) => {
    const id = picks[slot];
    if (!id || personas.data === undefined) return [];
    if (choices.some((p) => p.id === id && p.available)) return [];
    const name = personas.data.find((p) => p.id === id)?.name ?? "The persona you picked";
    return [{ slot, name }];
  });
  // M4b final fix 13: only repos registered for the links' repository.
  const slug = slugOf(words[0]);
  const repoChoices = (repos.data ?? []).filter(
    (r) => slug !== null && (r.github ?? "").toLowerCase() === slug,
  );

  const submit = () => {
    if (words.length === 0 || create.isPending || lost.length > 0) return;
    const body: NewStackReview = { prs: words, start: true };
    const chosen = Object.fromEntries(
      (["pr", "stack"] as const).flatMap((slot) => {
        const id = picks[slot];
        return id ? [[slot, id]] : [];
      }),
    );
    if (Object.keys(chosen).length) body.personas = chosen;
    if (askRepo && repo) body.repo = repo;
    create.mutate(body, {
      onSuccess: (review) => {
        onCreated?.(review);
        void navigate(`/stack-reviews/${review.id}`);
      },
      onError: (error) => {
        if (stackRefusalOf(error)?.kind === "ambiguous_repo") setAskRepo(true);
      },
    });
  };

  return (
    <form
      className="stack-request"
      onSubmit={(event) => {
        event.preventDefault();
        submit();
      }}
    >
      <label>
        Pull request links, bottom of the stack first
        <textarea
          rows={5}
          maxLength={32000}
          value={text}
          placeholder="https://github.com/owner/repo/pull/11"
          autoComplete="off"
          spellCheck={false}
          onChange={(event) => setText(event.target.value)}
        />
      </label>
      {words.length > 0 && (
        <p className="muted small plain" aria-label="Order">
          {previewLabel(words)}
        </p>
      )}
      {(["pr", "stack"] as const).map((slot) => (
        <div key={slot}>
          <label htmlFor={`stack-persona-${slot}`}>
            {slot === "pr" ? "Per-PR reviewer" : "Whole-stack reviewer"}
          </label>
          <select
            id={`stack-persona-${slot}`}
            value={picks[slot]}
            onChange={(event) => setPicks((p) => ({ ...p, [slot]: event.target.value }))}
          >
            <option value="">Default stack reviewer</option>
            {choices.map((p) => (
              <option key={p.id} value={p.id} disabled={!p.available}>
                {p.name} ({p.runtime})
                {p.available ? "" : ` - unavailable: ${p.unavailable_reason ?? ""}`}
              </option>
            ))}
            {/* Kept on screen (disabled) so the pick is not silently lost. */}
            {lost.some((l) => l.slot === slot) && !choices.some((p) => p.id === picks[slot]) && (
              <option value={picks[slot]} disabled>
                {lost.find((l) => l.slot === slot)?.name} (no longer available)
              </option>
            )}
          </select>
        </div>
      ))}
      {lost.map((l) => (
        <p key={l.slot} role="status" className="warn">
          {l.name} is no longer available; pick another reviewer (or the default) before Review.
        </p>
      ))}
      {askRepo && (
        <>
          <label htmlFor="stack-repo">Repository</label>
          <select id="stack-repo" value={repo} onChange={(event) => setRepo(event.target.value)}>
            <option value="">Pick the repository</option>
            {repoChoices.map((r) => (
              <option key={r.alias} value={r.alias}>
                {r.alias}
              </option>
            ))}
          </select>
        </>
      )}
      <div className="actions">
        <button
          type="submit"
          className="primary"
          disabled={words.length === 0 || create.isPending || (askRepo && !repo) || lost.length > 0}
        >
          Review
        </button>
      </div>
      {create.isPending && (
        <p className="muted" role="status">
          Reading the stack from GitHub…
        </p>
      )}
      {create.error && (
        <div role="alert" className="plain">
          <p>{refusal ? refusal.reason : plainError(create.error)}</p>
          {refusal?.fix && <p>Fix: {refusal.fix}</p>}
          {suggested && suggested.length > 0 && (
            <button
              type="button"
              onClick={() => {
                setText(reorder(text, suggested));
                create.reset();
              }}
            >
              Use {suggested.map((n) => `#${n}`).join(", ")}
            </button>
          )}
        </div>
      )}
    </form>
  );
}
