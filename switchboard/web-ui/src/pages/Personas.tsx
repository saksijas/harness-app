import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router"; // repolish Task 5
import { useIsDesktop } from "../components/AppShell"; // repolish Task 5
import { api, unwrap } from "../api/client";
import { personaKeys, usePersonas } from "../api/queries";
import type { Persona } from "../api/types";
import { PersonaForm } from "../components/PersonaForm";

function status(p: Persona): string {
  if (p.archived) return "archived";
  return p.available ? "available" : (p.unavailable_reason ?? "unavailable");
}

/** Create, edit, archive and restore personas. Edits apply to runs that
 * start afterwards. Personas are cards rather than a table so the page
 * works at phone width; the form replaces the list while it is open. */
export function Personas() {
  const desktop = useIsDesktop(); // repolish Task 5
  const client = useQueryClient();
  const [showArchived, setShowArchived] = useState(false);
  const [editing, setEditing] = useState<Persona | "new" | null>(null);
  const personas = usePersonas(showArchived);
  const archive = useMutation({
    mutationFn: ({ id, archived }: { id: string; archived: boolean }) =>
      unwrap(
        api.PATCH("/api/personas/{persona_id}", {
          params: { path: { persona_id: id } },
          body: { archived },
        }),
      ),
    onSuccess: () => void client.invalidateQueries({ queryKey: personaKeys.personasAll }),
  });

  return (
    <section aria-labelledby="personas-heading">
      {/* repolish Task 5 */}
      {!desktop && (
        <Link className="back-link" to="/settings">
          Settings
        </Link>
      )}
      <h2 id="personas-heading">Agents &amp; personas</h2>
      {/* end repolish Task 5 */}
      <p className="muted small">
        A persona is a role (plan, build, review) with its own runtime, model and instructions.
        Edits apply to runs that start afterwards.
      </p>
      {editing !== null ? (
        <PersonaForm
          key={editing === "new" ? "new" : editing.id}
          persona={editing === "new" ? null : editing}
          onDone={() => setEditing(null)}
        />
      ) : (
        <>
          <div className="actions">
            <button type="button" className="primary" onClick={() => setEditing("new")}>
              New persona
            </button>
            <label className="option">
              <input
                type="checkbox"
                checked={showArchived}
                onChange={(e) => setShowArchived(e.target.checked)}
              />
              Show archived
            </label>
          </div>
          {personas.isError && <p role="alert">{personas.error.message}</p>}
          {archive.error && <p role="alert">{archive.error.message}</p>}
          {personas.data &&
            (personas.data.length === 0 ? (
              <p className="muted">No personas.</p>
            ) : (
              <ul className="personas" aria-label="Personas">
                {personas.data.map((p) => (
                  <li key={p.id} className={`card${p.archived ? " archived" : ""}`}>
                    <h3>
                      {p.name} {p.preset && <span className="badge">preset</span>}
                    </h3>
                    {p.description && <p className="muted small">{p.description}</p>}
                    <dl className="facts">
                      <div>
                        <dt>Role</dt>
                        <dd>{p.role}</dd>
                      </div>
                      <div>
                        <dt>Runtime</dt>
                        <dd>{p.runtime}</dd>
                      </div>
                      <div>
                        <dt>Model</dt>
                        <dd>{p.model ?? "runtime default"}</dd>
                      </div>
                      <div>
                        <dt>Effort</dt>
                        <dd>{p.effort ?? "default"}</dd>
                      </div>
                      <div>
                        <dt>Capability</dt>
                        <dd>{p.capability}</dd>
                      </div>
                    </dl>
                    <p
                      className={
                        p.archived || p.available ? "muted small" : "small status-failed"
                      }
                    >
                      {status(p)}
                    </p>
                    {p.warnings.length > 0 && (
                      <ul className="small status-waiting">
                        {p.warnings.map((w) => (
                          <li key={w}>{w}</li>
                        ))}
                      </ul>
                    )}
                    <div className="actions">
                      <button
                        type="button"
                        aria-label={`Edit ${p.name}`}
                        onClick={() => setEditing(p)}
                      >
                        Edit
                      </button>
                      <button
                        type="button"
                        aria-label={`${p.archived ? "Restore" : "Archive"} ${p.name}`}
                        disabled={archive.isPending}
                        onClick={() => archive.mutate({ id: p.id, archived: !p.archived })}
                      >
                        {p.archived ? "Restore" : "Archive"}
                      </button>
                    </div>
                  </li>
                ))}
              </ul>
            ))}
        </>
      )}
    </section>
  );
}
