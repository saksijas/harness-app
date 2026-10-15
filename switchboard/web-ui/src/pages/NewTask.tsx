import { useMutation, useQueryClient } from "@tanstack/react-query";
import { type Dispatch, type SetStateAction, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { api, refusalOf, unwrap } from "../api/client";
import { TEMPLATES } from "../lib/templates"; // repolish Task 24
import { keys, usePersonas, useRepoSetup, useRepos } from "../api/queries";
import { linearOn, useDeliverLinear, useLinearStatus } from "../api/queries"; // M4L Task 12
import { githubIssuesOn, useDeliverGitHubIssue, useGitHubIssuesStatus } from "../api/queries"; // P2b Task 10
import type { CreatedTask, Persona } from "../api/types";
import { StackRequestForm } from "../components/StackRequestForm"; // M4b Task 16
import {
  DELIVERY_ROLES,
  type DeliveryRole,
  MODES,
  type Mode,
  READ_ONLY_MODES,
  modeRole,
  personasForMode,
  personasForRole,
} from "../lib/modes";
import { ErrorNotice, plainError } from "../components/Notice";

/** Exactly one of these is sent: start and queue are never both true. */
type Then = "start" | "queue" | "draft";

const RUNTIME_NAME: Record<string, string> = { claude: "Claude", codex: "Codex" };

/** The rest of the repo-skill sentence: whether the skill replaces the
 * persona's defaults depends on whether its runtime can see it. With the
 * mode's default persona the server picks the runtime, so say both. */
function skillHint(
  runtime: string | undefined,
  found: { found_claude: boolean; found_codex: boolean } | undefined,
): string {
  if (found === undefined) {
    return "; it is used instead of the persona's default skills when the persona's runtime can see it.";
  }
  const sees = { claude: found.found_claude, codex: found.found_codex } as Record<string, boolean>;
  if (runtime === undefined) {
    const can = (r: string) => `${RUNTIME_NAME[r]} personas ${sees[r] ? "can" : "cannot"} see it`;
    return `. Claude and Codex look in different skill folders: ${can("claude")}; ${can("codex")}. It replaces the default persona's skills only if that persona can see it.`;
  }
  const name = RUNTIME_NAME[runtime] ?? runtime;
  return sees[runtime]
    ? "; it is used instead of the persona's default skills."
    : `, but ${name} cannot see it, so the persona's own skills are used.`;
}

// repolish Task 6: the form's fields can live in the sheet's provider, so a
// closed sheet keeps the half-written task.
export interface NewTaskDraft {
  title: string;
  repo: string;
  body: string;
  mode: Mode | null; // null: the ?mode= link, else Deliver (P2e Task 5)
  personaId: string;
  draftId?: string; // repolish Task 24: an orchestrator draft this task replaces
}
// P2e Task 5: what each mode is called in the form (UI review §3.2).
export const MODE_CHOICES: { value: Mode; label: string }[] = [
  { value: "deliver", label: "Plan, build and open a PR" },
  { value: "code", label: "Just make the change" },
  { value: "plan", label: "Investigate" },
  { value: "review", label: "Review a PR" },
  { value: "review_stack", label: "Review a stack" },
];
// end P2e Task 5

export const EMPTY_DRAFT: NewTaskDraft = { title: "", repo: "", body: "", mode: null, personaId: "" };
// end repolish Task 6

export function NewTask({
  onDone,
  draft: sharedDraft,
  setDraft: setSharedDraft,
}: {
  onDone?: (taskId: string) => void; // repolish Task 6
  draft?: NewTaskDraft;
  setDraft?: Dispatch<SetStateAction<NewTaskDraft>>;
} = {}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient(); // repolish Task 24
  const repos = useRepos();
  const personas = usePersonas(false);
  // repolish Task 6
  const local = useState<NewTaskDraft>(EMPTY_DRAFT);
  const [draft, setDraft] = sharedDraft && setSharedDraft ? [sharedDraft, setSharedDraft] : local;
  const { title, repo, body, personaId } = draft;
  const setTitle = (title: string) => setDraft((d) => ({ ...d, title }));
  const setRepo = (repo: string) => setDraft((d) => ({ ...d, repo }));
  const setBody = (body: string) => setDraft((d) => ({ ...d, body }));
  const setPersonaId = (personaId: string) => setDraft((d) => ({ ...d, personaId }));
  const setMode = (mode: Mode) => setDraft((d) => ({ ...d, mode }));
  // end repolish Task 6
  // M4b final fix 7: `?mode=review_stack&prs=...` opens a prefilled stack request.
  const [params] = useSearchParams();
  const mode: Mode =
    draft.mode ??
    (MODES.some((m) => m.value === params.get("mode")) ? (params.get("mode") as Mode) : "deliver"); // P2e Task 5: Deliver first
  const choices = personasForMode(personas.data ?? [], mode);
  // A persona that left the list (archived, or another mode) is never sent;
  // the form says so (`lost`) instead of falling back silently.
  const chosen = choices.find((p) => p.id === personaId && p.available);
  const lost =
    personaId !== "" && personas.data !== undefined && chosen === undefined
      ? (personas.data.find((p) => p.id === personaId)?.name ?? "The persona you picked")
      : null;
  const repoAlias = repo || repos.data?.[0]?.alias || "";
  const role = chosen?.role ?? modeRole(mode);
  // Older servers send no `roles`.
  const mappedSkill = repos.data?.find((r) => r.alias === repoAlias)?.roles?.[role];
  // Whether each runtime can see the mapped skill (undefined until known).
  const mapped = useRepoSetup(mappedSkill ? repoAlias : "").data?.roles.find(
    (r) => r.role === role && r.skill === mappedSkill,
  );
  const noPersona =
    READ_ONLY_MODES.includes(mode) && personas.data !== undefined && choices.length === 0;
  // M4 Task 19: Deliver takes one persona per role (runtime from each).
  const deliver = mode === "deliver";
  const stack = mode === "review_stack"; // M4b Task 16
  const [rolePicks, setRolePicks] = useState<Record<DeliveryRole, string | null>>({
    plan: null,
    build: null,
    review: null,
  });
  const roleChoices = (role: DeliveryRole) => personasForRole(personas.data ?? [], role);
  /** The operator's pick, else the role's first available persona. */
  const rolePersona = (role: DeliveryRole): Persona | undefined => {
    const list = roleChoices(role);
    const picked = rolePicks[role];
    if (picked !== null) return list.find((p) => p.id === picked && p.available);
    return list.find((p) => p.available);
  };
  const deliveryPersonas = Object.fromEntries(
    DELIVERY_ROLES.flatMap((r) => {
      const p = rolePersona(r.role);
      return p ? [[r.role, p.id]] : [];
    }),
  );
  const [refused, setRefused] = useState<CreatedTask | null>(null);
  // end M4 Task 19
  // repolish Task 24
  const keptNote = useRef<string | null>(null);
  const [draftNote, setDraftNote] = useState<{ text: string; taskId: string } | null>(null);
  // end repolish Task 24
  const create = useMutation({
    mutationFn: async (then: Then) => {
      const made = await unwrap(
        api.POST("/api/tasks", {
          body: {
            title: title.trim(),
            repo: repoAlias,
            body,
            // No runtime: the server derives it from the persona, so a
            // Codex persona never meets a hard-coded "claude".
            mode,
            // M4 Task 19: a delivery names its three personas instead.
            ...(deliver
              ? Object.keys(deliveryPersonas).length > 0
                ? { personas: deliveryPersonas }
                : {}
              : chosen
                ? { persona_id: chosen.id }
                : {}),
            start: then === "start",
            queue: !deliver && then === "queue",
          },
        }),
      );
      // repolish Task 24: there is no update endpoint, so editing an
      // orchestrator's draft creates the edited task and closes the old one.
      // It closes the original only if it is still a draft (it may have been
      // started since), and the edit is spent either way: the id is dropped,
      // so a later save can never cancel anything.
      const original = draft.draftId;
      if (original) {
        setDraft((d) => ({ ...d, draftId: undefined }));
        keptNote.current = null;
        try {
          const old = await unwrap(
            api.GET("/api/tasks/{task_id}", { params: { path: { task_id: original } } }),
          );
          if (old.status === "draft") {
            await unwrap(
              api.POST("/api/tasks/{task_id}/close", {
                params: { path: { task_id: original } },
                body: { status: "cancelled" },
              }),
            );
          } else {
            keptNote.current = "The original draft was already started, so it was kept.";
          }
        } catch (error) {
          keptNote.current = `The edited task was created, but the original draft could not be cancelled (${plainError(error)}).`;
        }
        void queryClient.invalidateQueries({ queryKey: keys.overview });
      }
      return made;
      // end repolish Task 24
    },
    onSuccess: (task: CreatedTask) => {
      // M4 Task 19: created, but its start was refused: say so here, with
      // the task's link (creating it again would duplicate it).
      if (task.refused) {
        setRefused(task);
        return;
      }
      // repolish Task 24: say what happened to the original, without closing the sheet.
      if (keptNote.current) {
        setDraftNote({ text: keptNote.current, taskId: task.id });
        setDraft(EMPTY_DRAFT);
        return;
      }
      if (onDone) onDone(task.id); // repolish Task 6: only after the request resolved
      else void navigate(`/tasks/${task.id}`);
    },
  });
  const ready = title.trim() !== "" && repoAlias !== "" && !noPersona;
  const refusal = refusalOf(create.error); // M4 Task 19

  return (
    <section aria-labelledby={onDone ? undefined : "new-heading"} aria-label={onDone ? "New task" : undefined}>
      {/* repolish Task 6 follow-up: in the sheet the Drawer.Title is the one heading */}
      {!onDone && <h2 id="new-heading">New task</h2>}
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (ready) create.mutate("start");
        }}
        // P2e final fix: Enter in a one-line field or on a mode choice never starts a
        // delivery (the browser's implicit submit); only the Start button does.
        onKeyDown={(event) => {
          if (event.key === "Enter" && event.target instanceof HTMLInputElement) event.preventDefault();
        }}
      >
        {/* repolish Task 24: templates, only while nothing is typed (R15). */}
        {!stack && title === "" && body === "" && (
          <div className="templates" role="group" aria-label="Templates">
            {TEMPLATES.map((t) => (
              <button
                key={t.label}
                type="button"
                className="template-chip"
                onClick={() => setDraft((d) => ({ ...d, title: t.title, body: t.body }))}
              >
                {t.label}
              </button>
            ))}
          </div>
        )}
        {draft.draftId && (
          <p className="muted small">
            Saving replaces the orchestrator's draft: it is closed as cancelled and this one is
            created.
          </p>
        )}
        {/* end repolish Task 24 */}
        {/* M4b Task 16: Review stack takes PR links instead (below). */}
        {!stack && (
          <>
        {/* end M4b Task 16 */}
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
        {repos.isError && <ErrorNotice error={repos.error} onRetry={() => void repos.refetch()} />}
        {repos.data?.length === 0 && <p className="muted">No repositories configured.</p>}
        {/* M4b Task 16 */}
          </>
        )}
        {/* end M4b Task 16 */}
        {/* P2e Task 5: the modes as a segmented choice in plain words, Deliver first */}
        <fieldset className="segmented">
          <legend>Mode</legend>
          {MODE_CHOICES.map((m) => (
            <label key={m.value} className="segment">
              <input
                type="radio"
                name="new-mode"
                value={m.value}
                checked={mode === m.value}
                onChange={() => {
                  setMode(m.value);
                  setPersonaId(""); // a persona for another mode would be refused
                }}
              />
              <span>{m.label}</span>
            </label>
          ))}
        </fieldset>
        {/* end P2e Task 5 */}
        <p className="muted small">{MODES.find((m) => m.value === mode)?.help}</p>
        {/* M4b Task 16 */}
        {!stack && (
          <>
        {/* end M4b Task 16 */}
        {/* M4 Task 19: one picker per role; each runtime comes from its persona. */}
        {deliver &&
          DELIVERY_ROLES.map(({ role, label }) => {
            const list = roleChoices(role);
            const current = rolePersona(role);
            return (
              <div key={role}>
                <label htmlFor={`new-persona-${role}`}>{label}</label>
                <select
                  id={`new-persona-${role}`}
                  value={current?.id ?? ""}
                  onChange={(event) =>
                    setRolePicks((picks) => ({ ...picks, [role]: event.target.value }))
                  }
                >
                  {!current && <option value="">No available {role} persona</option>}
                  {list.map((p) => (
                    <option key={p.id} value={p.id} disabled={!p.available}>
                      {p.name} ({p.runtime})
                      {p.available ? "" : ` - unavailable: ${p.unavailable_reason ?? ""}`}
                    </option>
                  ))}
                </select>
                {current && (
                  <p className="muted small">Runs on {RUNTIME_NAME[current.runtime] ?? current.runtime}.</p>
                )}
              </div>
            );
          })}
        {!deliver && (
          <>
        {/* end M4 Task 19 */}
        <label htmlFor="new-persona">Persona</label>
        <select
          id="new-persona"
          value={chosen || lost ? personaId : ""}
          onChange={(event) => setPersonaId(event.target.value)}
        >
          <option value="">Default for this mode</option>
          {/* Kept on screen (disabled) so picking the default is a real change. */}
          {lost && !choices.some((p) => p.id === personaId) && (
            <option value={personaId} disabled>
              {lost} (no longer available)
            </option>
          )}
          {choices.map((p) => (
            <option key={p.id} value={p.id} disabled={!p.available}>
              {p.name} ({p.runtime})
              {p.available ? "" : ` - unavailable: ${p.unavailable_reason ?? ""}`}
            </option>
          ))}
        </select>
        {lost && (
          <p className="muted" role="status">
            {lost} is no longer available (archived or unavailable); the default persona for this
            mode will be used unless you pick another.
          </p>
        )}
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
            This repository maps the {role} role to its own skill <code>{mappedSkill}</code>
            {skillHint(chosen?.runtime, mapped)}
          </p>
        )}
          </>
        )}
        <label>
          What should the agent do?
          <textarea
            rows={8}
            placeholder="Describe what you want done — the more context, the better" /* repolish Task 7 */
            maxLength={32000}
            value={body} onChange={(event) => setBody(event.target.value)} />
        </label>
        <div className="actions">
          <button type="submit" className="primary" disabled={!ready || create.isPending}>
            Start now
          </button>
          {/* M4 Task 19: a delivery starts or stays a draft; it is never queued. */}
          {!deliver && (
            <button
              type="button"
              disabled={!ready || create.isPending}
              onClick={() => create.mutate("queue")}
            >
              Add to queue
            </button>
          )}
          <button
            type="button"
            disabled={!ready || create.isPending}
            onClick={() => create.mutate("draft")}
          >
            Save as draft
          </button>
        </div>
        {/* M4b Task 16 */}
          </>
        )}
        {/* end M4b Task 16 */}
        {/* M4 Task 19: an admission refusal says why and what fixes it. */}
        {create.error && (
          <p role="alert">
            {refusal ? refusal.reason : plainError(create.error)}
            {refusal?.fix && (
              <>
                <br />
                Fix: {refusal.fix}
              </>
            )}
          </p>
        )}
        {draftNote && (
          <p role="status">
            {draftNote.text} <Link to={`/tasks/${draftNote.taskId}`}>Open the new task</Link>
          </p>
        )}
        {refused?.refused && (
          <p role="alert">
            Created, but not started: {refused.refused.error}.{" "}
            <Link to={`/tasks/${refused.id}`}>Open the task</Link> to start it again.
          </p>
        )}
        {/* end M4 Task 19 */}
      </form>
      {stack && <StackRequestForm initialText={params.get("prs") ?? ""} />} {/* M4b Task 16 */}
      {/* M4L Task 12 */}
      <FromLinear />
      {/* end M4L Task 12 */}
      {/* P2b Task 10 */}
      <FromGitHubIssue />
      {/* end P2b Task 10 */}
    </section>
  );
}

// M4L Task 12
/** "From Linear": the manual pick. One field (an identifier such as ENG-123,
 * an issue URL or its id), Start now, and the API's refusal as returned
 * (422 "<reason>; fix: <fix>", 409 already delivered or no free slot). The
 * server checks the workspace, routing and slots; nothing is fetched here.
 * Shown only while Linear is on. */
function FromLinear() {
  const navigate = useNavigate();
  const status = useLinearStatus();
  const deliver = useDeliverLinear();
  const [issue, setIssue] = useState("");
  const [start, setStart] = useState(true);
  const [refused, setRefused] = useState<CreatedTask | null>(null);
  if (!linearOn(status.data)) return null;
  const ref = issue.trim();
  return (
    <section className="from-linear" aria-labelledby="from-linear-heading">
      <h3 id="from-linear-heading">From Linear</h3>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (ref === "" || deliver.isPending) return;
          setRefused(null);
          deliver.mutate(
            { issue: ref, start },
            {
              onSuccess: (task) => {
                if (task.refused) setRefused(task);
                else void navigate(`/tasks/${task.id}`);
              },
            },
          );
        }}
      >
        <label>
          Linear issue
          <input
            value={issue}
            maxLength={300}
            placeholder="ENG-123 or the issue URL"
            autoComplete="off"
            onChange={(event) => setIssue(event.target.value)}
          />
        </label>
        <label className="option">
          <input
            type="checkbox"
            checked={start}
            onChange={(event) => setStart(event.target.checked)}
          />
          Start now
        </label>
        <div className="actions">
          <button type="submit" className="primary" disabled={ref === "" || deliver.isPending}>
            Deliver from Linear
          </button>
        </div>
        {deliver.error && <ErrorNotice error={deliver.error} />}
        {refused?.refused && (
          <p role="alert">
            Created, but not started: {refused.refused.error}.{" "}
            <Link to={`/tasks/${refused.id}`}>Open the task</Link> to start it again.
          </p>
        )}
      </form>
    </section>
  );
}
// end M4L Task 12

// P2b Task 10
/** "From GitHub issue": the manual pick. One field (owner/repo#N, alias#N or the
 * issue URL), Start now, and the API's refusal as returned (422 reason and fix,
 * 409 already delivered or no free slot). The server checks the repo and the
 * slots; nothing is fetched here. Shown only while GitHub issues are on. */
function FromGitHubIssue() {
  const navigate = useNavigate();
  const status = useGitHubIssuesStatus();
  const deliver = useDeliverGitHubIssue();
  const [issue, setIssue] = useState("");
  const [start, setStart] = useState(true);
  const [refused, setRefused] = useState<CreatedTask | null>(null);
  if (!githubIssuesOn(status.data)) return null;
  const ref = issue.trim();
  return (
    <section className="from-github" aria-labelledby="from-github-heading">
      <h3 id="from-github-heading">From GitHub issue</h3>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (ref === "" || deliver.isPending) return;
          setRefused(null);
          deliver.mutate(
            { issue: ref, start },
            {
              onSuccess: (task) => {
                if (task.refused) setRefused(task);
                else void navigate(`/tasks/${task.id}`);
              },
            },
          );
        }}
      >
        <label>
          GitHub issue
          <input
            value={issue}
            maxLength={300}
            placeholder="owner/repo#12 or the issue URL"
            autoComplete="off"
            onChange={(event) => setIssue(event.target.value)}
          />
        </label>
        <label className="option">
          <input
            type="checkbox"
            checked={start}
            onChange={(event) => setStart(event.target.checked)}
          />
          Start now
        </label>
        <div className="actions">
          <button type="submit" className="primary" disabled={ref === "" || deliver.isPending}>
            Deliver from GitHub
          </button>
        </div>
        {deliver.error && <ErrorNotice error={deliver.error} />}
        {refused?.refused && (
          <p role="alert">
            Created, but not started: {refused.refused.error}.{" "}
            <Link to={`/tasks/${refused.id}`}>Open the task</Link> to start it again.
          </p>
        )}
      </form>
    </section>
  );
}
// end P2b Task 10
