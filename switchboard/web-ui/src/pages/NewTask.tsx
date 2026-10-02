import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import { useNavigate } from "react-router";
import { api, unwrap } from "../api/client";
import { usePersonas, useRepos } from "../api/queries";
import { MODES, type Mode, READ_ONLY_MODES, modeRole, personasForMode } from "../lib/modes";

/** Exactly one of these is sent: start and queue are never both true. */
type Then = "start" | "queue" | "draft";

export function NewTask() {
  const navigate = useNavigate();
  const repos = useRepos();
  const personas = usePersonas(false);
  const [title, setTitle] = useState("");
  const [repo, setRepo] = useState("");
  const [body, setBody] = useState("");
  const [mode, setMode] = useState<Mode>("code");
  const [personaId, setPersonaId] = useState("");
  const choices = personasForMode(personas.data ?? [], mode);
  // A persona that left the list (archived, or another mode) is never sent.
  const chosen = choices.find((p) => p.id === personaId && p.available);
  const repoAlias = repo || repos.data?.[0]?.alias || "";
  const role = chosen?.role ?? modeRole(mode);
  // Older servers send no `roles`.
  const mappedSkill = repos.data?.find((r) => r.alias === repoAlias)?.roles?.[role];
  const noPersona =
    READ_ONLY_MODES.includes(mode) && personas.data !== undefined && choices.length === 0;
  const create = useMutation({
    mutationFn: (then: Then) =>
      unwrap(
        api.POST("/api/tasks", {
          body: {
            title: title.trim(),
            repo: repoAlias,
            body,
            // No runtime: the server derives it from the persona, so a
            // Codex persona never meets a hard-coded "claude".
            mode,
            ...(chosen ? { persona_id: chosen.id } : {}),
            start: then === "start",
            queue: then === "queue",
          },
        }),
      ),
    onSuccess: (task) => void navigate(`/tasks/${task.id}`),
  });
  const ready = title.trim() !== "" && repoAlias !== "" && !noPersona;

  return (
    <section aria-labelledby="new-heading">
      <h2 id="new-heading">New task</h2>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (ready) create.mutate("start");
        }}
      >
        <label>
          Title
          <input
            value={title}
            maxLength={200}
            required
            onChange={(event) => setTitle(event.target.value)}
          />
        </label>
        <label>
          Repository
          <select value={repo} onChange={(event) => setRepo(event.target.value)}>
            {(repos.data ?? []).map((r) => (
              <option key={r.alias} value={r.alias}>
                {r.alias} ({r.default_branch})
              </option>
            ))}
          </select>
        </label>
        {repos.isError && <p role="alert">{repos.error.message}</p>}
        {repos.data?.length === 0 && <p className="muted">No repositories configured.</p>}
        <label>
          Mode
          <select
            value={mode}
            onChange={(event) => {
              setMode(event.target.value as Mode);
              setPersonaId(""); // a persona for another mode would be refused
            }}
          >
            {MODES.map((m) => (
              <option key={m.value} value={m.value}>
                {m.label}
              </option>
            ))}
          </select>
        </label>
        <p className="muted small">{MODES.find((m) => m.value === mode)?.help}</p>
        <label>
          Persona
          <select
            value={chosen ? chosen.id : ""}
            onChange={(event) => setPersonaId(event.target.value)}
          >
            <option value="">Default for this mode</option>
            {choices.map((p) => (
              <option key={p.id} value={p.id} disabled={!p.available}>
                {p.name} ({p.runtime})
                {p.available ? "" : ` - unavailable: ${p.unavailable_reason ?? ""}`}
              </option>
            ))}
          </select>
        </label>
        {personas.isError && (
          <p className="muted small">
            Personas could not be loaded; the default persona for this mode will be used.
          </p>
        )}
        {noPersona && (
          <p className="muted" role="status">
            No persona for this mode. Create or restore one on the Personas page.
          </p>
        )}
        {mappedSkill && (
          <p className="muted small">
            This repository maps the {role} role to its own skill <code>{mappedSkill}</code>; it is
            used instead of the persona&apos;s default skills.
          </p>
        )}
        <label>
          What should the agent do?
          <textarea
            rows={8}
            maxLength={32000}
            value={body} onChange={(event) => setBody(event.target.value)} />
        </label>
        <div className="actions">
          <button type="submit" className="primary" disabled={!ready || create.isPending}>
            Start now
          </button>
          <button
            type="button"
            disabled={!ready || create.isPending}
            onClick={() => create.mutate("queue")}
          >
            Add to queue
          </button>
          <button
            type="button"
            disabled={!ready || create.isPending}
            onClick={() => create.mutate("draft")}
          >
            Save as draft
          </button>
        </div>
        {create.error && <p role="alert">{create.error.message}</p>}
      </form>
    </section>
  );
}
