import { useState } from "react";
import { useNavigate } from "react-router";
import { ApiError } from "../api/client";
import { useCreateStackReview, usePersonas, useRepos } from "../api/queries";
import type { NewStackReview, StackRefusal, StackReview } from "../api/types";
import { personasForMode } from "../lib/modes";
import { previewLabel, reorder, splitUrls } from "../lib/stack";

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
export function StackRequestForm({ onCreated }: { onCreated?: (review: StackReview) => void }) {
  const navigate = useNavigate();
  const personas = usePersonas(false);
  const repos = useRepos();
  const create = useCreateStackReview();
  const [text, setText] = useState("");
  const [picks, setPicks] = useState<{ pr: string; stack: string }>({ pr: "", stack: "" });
  const [repo, setRepo] = useState("");
  const words = splitUrls(text);
  const choices = personasForMode(personas.data ?? [], "review_stack");
  const refusal = stackRefusalOf(create.error);
  const [askRepo, setAskRepo] = useState(false);
  const suggested = refusal?.suggested_order ?? null;

  const submit = () => {
    if (words.length === 0 || create.isPending) return;
    const body: NewStackReview = { prs: words, start: true };
    const chosen = Object.fromEntries(
      (["pr", "stack"] as const).flatMap((slot) => {
        const id = picks[slot];
        return id && choices.some((p) => p.id === id && p.available) ? [[slot, id]] : [];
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
          </select>
        </div>
      ))}
      {askRepo && (
        <>
          <label htmlFor="stack-repo">Repository</label>
          <select id="stack-repo" value={repo} onChange={(event) => setRepo(event.target.value)}>
            <option value="">Pick the repository</option>
            {(repos.data ?? []).map((r) => (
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
          disabled={words.length === 0 || create.isPending || (askRepo && !repo)}
        >
          Review
        </button>
      </div>
      {create.error && (
        <div role="alert" className="plain">
          <p>{refusal ? refusal.reason : create.error.message}</p>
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
