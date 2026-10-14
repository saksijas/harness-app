import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import { ApiError, api, unwrap } from "../api/client";
import { personaKeys, useAccounts, usePlugins } from "../api/queries";
import type { Persona, PersonaSpec } from "../api/types";
import { plainError } from "./Notice";

type Role = PersonaSpec["role"];
type Runtime = PersonaSpec["runtime"];
type Capability = PersonaSpec["capability"];
type Field = keyof PersonaSpec;

const ROLES: Role[] = ["plan", "build", "review", "review_stack", "qa"];
const READ_ONLY_ROLES: Role[] = ["plan", "review", "review_stack"];
// Mirrors core/personas.py EFFORTS: Codex has no `max`.
const EFFORTS: Record<Runtime, string[]> = {
  claude: ["low", "medium", "high", "xhigh", "max"],
  codex: ["low", "medium", "high", "xhigh"],
};
const FIELDS: readonly Field[] = [
  "name",
  "description",
  "role",
  "runtime",
  "capability",
  "model",
  "effort",
  "instructions",
  "skills",
  "plugins",
  "preferred_accounts",
];

/** plan/review roles can never write product source; build always can. */
function capabilityFor(role: Role, chosen: Capability): Capability {
  if (READ_ONLY_ROLES.includes(role)) return "read_only";
  if (role === "build") return "build";
  return chosen;
}

function toggle(list: string[], value: string): string[] {
  return list.includes(value) ? list.filter((v) => v !== value) : [...list, value];
}

/** pydantic prefixes validator messages with their kind; the operator only
 * needs the sentence. */
function clean(msg: string): string {
  return msg.replace(/^(Value error|Assertion failed), /, "");
}

interface Problems {
  fields: Partial<Record<Field, string[]>>;
  general: string[];
}

/** Split a save error into messages per form field (422 `loc` = ["body",
 * field, ...]; 409 = the name clash) and the rest (model-level checks such as
 * an unknown account arrive with `loc` = ["body"]). */
function problemsOf(error: Error | null): Problems {
  const problems: Problems = { fields: {}, general: [] };
  if (!error) return problems;
  const add = (field: Field, msg: string) => {
    problems.fields[field] = [...(problems.fields[field] ?? []), msg];
  };
  if (error instanceof ApiError && error.status === 409 && typeof error.detail === "string") {
    add("name", error.detail);
  } else if (error instanceof ApiError && Array.isArray(error.detail)) {
    for (const item of error.detail as unknown[]) {
      if (!item || typeof item !== "object" || !("msg" in item)) continue;
      const msg = clean(String(item.msg));
      const loc = "loc" in item && Array.isArray(item.loc) ? item.loc : [];
      const field = loc[0] === "body" ? (loc[1] as Field | undefined) : undefined;
      if (field !== undefined && FIELDS.includes(field)) add(field, msg);
      else problems.general.push(msg);
    }
  } else {
    problems.general.push(plainError(error));
  }
  if (problems.general.length === 0 && Object.keys(problems.fields).length === 0) {
    problems.general.push(plainError(error));
  }
  return problems;
}

/** Create (persona = null) or edit a persona. The server stays the
 * authority; the form only avoids offering combinations it would refuse. */
export function PersonaForm({ persona, onDone }: { persona: Persona | null; onDone: () => void }) {
  const client = useQueryClient();
  const plugins = usePlugins();
  const accounts = useAccounts();
  const id = useId();
  const [name, setName] = useState(persona?.name ?? "");
  const [description, setDescription] = useState(persona?.description ?? "");
  const [role, setRole] = useState<Role>((persona?.role as Role | undefined) ?? "build");
  const [runtime, setRuntime] = useState<Runtime>(
    (persona?.runtime as Runtime | undefined) ?? "claude",
  );
  const [chosen, setChosen] = useState<Capability>(
    (persona?.capability as Capability | undefined) ?? "build",
  );
  const [model, setModel] = useState(persona?.model ?? "");
  const [effort, setEffort] = useState(persona?.effort ?? "");
  const [instructions, setInstructions] = useState(persona?.instructions ?? "");
  const [skills, setSkills] = useState((persona?.skills ?? []).join("\n"));
  const [pluginNames, setPluginNames] = useState<string[]>(persona?.plugins ?? []);
  const [aliases, setAliases] = useState<string[]>(persona?.preferred_accounts ?? []);

  const capability = capabilityFor(role, chosen);
  const usable = (plugins.data ?? []).filter((p) => p.usable).map((p) => p.name);
  // Plugins the persona lists but the operator no longer provides stay
  // visible so they can be unticked.
  const pluginChoices = [...usable, ...pluginNames.filter((n) => !usable.includes(n))];
  const allAccounts = accounts.data?.accounts ?? [];
  const accountChoices = allAccounts.filter((a) => a.provider === runtime).map((a) => a.alias);
  // Likewise accounts that are gone or belong to the other runtime.
  const strayAccounts = aliases.filter((a) => !accountChoices.includes(a));

  function changeRuntime(next: Runtime) {
    setRuntime(next);
    if (effort && !EFFORTS[next].includes(effort)) setEffort("");
    if (next === "codex") setPluginNames([]);
    setAliases([]);
  }

  const save = useMutation({
    mutationFn: () => {
      const body: PersonaSpec = {
        name: name.trim(),
        description: description.trim(),
        role,
        runtime,
        model: model.trim() || null,
        effort: effort || null,
        instructions,
        skills: skills
          .split("\n")
          .map((s) => s.trim())
          .filter(Boolean),
        plugins: runtime === "codex" ? [] : pluginNames,
        capability,
        preferred_accounts: aliases,
      };
      return persona
        ? unwrap(
            api.PATCH("/api/personas/{persona_id}", {
              params: { path: { persona_id: persona.id } },
              body,
            }),
          )
        : unwrap(api.POST("/api/personas", { body }));
    },
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: personaKeys.personasAll });
      onDone();
    },
  });

  const problems = problemsOf(save.error);
  const errorId = (field: Field) => `${id}-${field}-error`;
  /** aria wiring for a control whose field may carry server errors. */
  const described = (field: Field) =>
    problems.fields[field]
      ? { "aria-invalid": true as const, "aria-describedby": errorId(field) }
      : {};
  /** For a fieldset of checkboxes: the group is described by the error, and
   * aria-invalid (not allowed on role group) goes on each checkbox. */
  const groupDescribed = (field: Field) =>
    problems.fields[field] ? { "aria-describedby": errorId(field) } : {};
  const boxInvalid = (field: Field) =>
    problems.fields[field] ? { "aria-invalid": true as const } : {};
  const fieldError = (field: Field) =>
    problems.fields[field] && (
      <span id={errorId(field)} className="field-error">
        {problems.fields[field].join(" ")}
      </span>
    );
  const hasFieldErrors = Object.keys(problems.fields).length > 0;

  return (
    <form
      className="persona-form"
      aria-label={persona ? `Edit ${persona.name}` : "New persona"}
      onSubmit={(event) => {
        event.preventDefault();
        if (name.trim() !== "") save.mutate();
      }}
    >
      <h3>{persona ? `Edit ${persona.name}` : "New persona"}</h3>
      <div className="form-grid">
        <div className="field">
          <label>
            Name
            <input
              value={name}
              maxLength={60}
              required
              autoComplete="off"
              onChange={(e) => setName(e.target.value)}
              {...described("name")}
            />
          </label>
          {fieldError("name")}
        </div>
        <div className="field">
          <label>
            Description
            <input
              value={description}
              maxLength={500}
              autoComplete="off"
              onChange={(e) => setDescription(e.target.value)}
              {...described("description")}
            />
          </label>
          {fieldError("description")}
        </div>
        <div className="field">
          <label>
            Role
            <select
              value={role}
              onChange={(e) => setRole(e.target.value as Role)}
              {...described("role")}
            >
              {ROLES.map((r) => (
                <option key={r} value={r}>
                  {r}
                </option>
              ))}
            </select>
          </label>
          {fieldError("role")}
        </div>
        <div className="field">
          <label>
            Capability
            <select
              value={capability}
              disabled={role !== "qa"}
              onChange={(e) => setChosen(e.target.value as Capability)}
              {...described("capability")}
            >
              <option value="build">build</option>
              <option value="read_only">read_only</option>
            </select>
          </label>
          <span className="muted small">
            {capability === "read_only"
              ? "Read-only: can only write notes under .switchboard/ in the worktree."
              : "Can edit and commit in its task worktree."}
          </span>
          {fieldError("capability")}
        </div>
        <div className="field">
          <label>
            Runtime
            <select
              value={runtime}
              onChange={(e) => changeRuntime(e.target.value as Runtime)}
              {...described("runtime")}
            >
              <option value="claude">claude</option>
              <option value="codex">codex</option>
            </select>
          </label>
          {fieldError("runtime")}
        </div>
        <div className="field">
          <label>
            Model
            <input
              value={model}
              maxLength={100}
              placeholder="runtime default"
              autoComplete="off"
              autoCapitalize="off"
              spellCheck={false}
              onChange={(e) => setModel(e.target.value)}
              {...described("model")}
            />
          </label>
          {fieldError("model")}
        </div>
        <div className="field">
          <label>
            Effort
            <select
              value={effort}
              onChange={(e) => setEffort(e.target.value)}
              {...described("effort")}
            >
              <option value="">default</option>
              {EFFORTS[runtime].map((level) => (
                <option key={level} value={level}>
                  {level}
                </option>
              ))}
            </select>
          </label>
          {fieldError("effort")}
        </div>
      </div>
      <div className="field">
        <label>
          Instructions
          <textarea
            rows={8}
            maxLength={20000}
            value={instructions}
            onChange={(e) => setInstructions(e.target.value)}
            {...described("instructions")}
          />
        </label>
        <span className="muted small">
          The repository&apos;s own CLAUDE.md / AGENTS.md and skills always come first; these
          instructions describe the role on top.
        </span>
        {fieldError("instructions")}
      </div>
      <div className="field">
        <label>
          Skills (one per line)
          <textarea
            rows={3}
            value={skills}
            autoCapitalize="off"
            spellCheck={false}
            onChange={(e) => setSkills(e.target.value)}
            {...described("skills")}
          />
        </label>
        {fieldError("skills")}
      </div>
      {runtime === "claude" && (
        <fieldset {...groupDescribed("plugins")}>
          <legend>Plugins</legend>
          {pluginChoices.length === 0 && <p className="muted small">No plugins provided.</p>}
          {pluginChoices.map((n) => (
            <label key={n} className="option">
              <input
                type="checkbox"
                checked={pluginNames.includes(n)}
                onChange={() => setPluginNames(toggle(pluginNames, n))}
                {...boxInvalid("plugins")}
              />
              {n}
              {!usable.includes(n) && " (not available)"}
            </label>
          ))}
          {fieldError("plugins")}
        </fieldset>
      )}
      <fieldset {...groupDescribed("preferred_accounts")}>
        <legend>Preferred accounts</legend>
        {accountChoices.length === 0 && strayAccounts.length === 0 && (
          <p className="muted small">No {runtime} accounts.</p>
        )}
        {[...accountChoices, ...strayAccounts].map((alias) => {
          const other = allAccounts.find((a) => a.alias === alias && a.provider !== runtime);
          return (
            <label key={alias} className="option">
              <input
                type="checkbox"
                checked={aliases.includes(alias)}
                onChange={() => setAliases(toggle(aliases, alias))}
                {...boxInvalid("preferred_accounts")}
              />
              {alias}
              {strayAccounts.includes(alias) &&
                (other ? ` (${other.provider} account)` : " (not configured)")}
            </label>
          );
        })}
        {fieldError("preferred_accounts")}
      </fieldset>
      {save.error && (
        <div role="alert" className="form-problems">
          {hasFieldErrors && <p>Fix the highlighted fields.</p>}
          {problems.general.map((msg) => (
            <p key={msg}>{msg}</p>
          ))}
        </div>
      )}
      <div className="actions">
        <button type="submit" className="primary" disabled={save.isPending || name.trim() === ""}>
          Save persona
        </button>
        <button type="button" onClick={onDone}>
          Cancel
        </button>
      </div>
    </form>
  );
}
