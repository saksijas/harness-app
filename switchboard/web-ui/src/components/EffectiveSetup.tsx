import type { PersonaSnapshot, Setup } from "../api/types";

function yes(flag: boolean): string {
  return flag ? "yes" : "no";
}

function list(items: string[]): string {
  return items.length ? items.join(", ") : "none";
}

// M4R Task 13 (M4S product review): a Claude run's closed tool list; Codex
// has none (its sandbox and web search off decide, runtimes/tool_profiles).
function toolsLine(setup: Setup): string {
  if (setup.runtime === "codex") {
    return "Tools: Codex has no per-tool list (its sandbox decides; web search is off).";
  }
  return `Tools: ${list(setup.tools ?? [])}`;
}

/** The egress the run's session last opened with; the hosts digest cut to
 * 12 characters (the full one is on the API). */
function egressLine(setup: Setup): string {
  const egress = setup.egress;
  if (!egress) return "Internet access: not recorded for this run.";
  const ns = egress.ns ? ` (namespace ${egress.ns})` : "";
  return `Internet access: ${egress.mode}${ns} · allowed hosts sha256 ${egress.hosts_sha256.slice(0, 12)}`;
}
// end M4R Task 13

/** What this run was told and what it found in the repo. Plain text only:
 * every repo string and the instructions are rendered as text, never HTML.
 * Lists are keyed by index because a repo can ship identical entries. */
export function EffectiveSetup({ persona, setup }: { persona: PersonaSnapshot; setup: Setup | null }) {
  return (
    <section aria-labelledby="setup-heading" className="setup">
      <h2 id="setup-heading">Setup</h2>
      <p className="muted small">
        Persona <strong>{persona.name}</strong> · {persona.role} · {persona.capability} ·{" "}
        {persona.runtime} · {persona.model ?? "default model"} · effort{" "}
        {persona.effort ?? "default"}
      </p>
      {setup === null ? (
        <p className="muted">Started before setup was recorded.</p>
      ) : (
        <>
          <p className="small">
            {setup.mapped_skill ? (
              <>
                Repo skill for this role: <code>{setup.mapped_skill}</code>{" "}
                {setup.mapped_skill_found ? "(used)" : "(not available to this runtime)"}
              </>
            ) : (
              "No repo skill is mapped to this role."
            )}
          </p>
          {setup.listed_skills.length > 0 && (
            <p className="small">Persona skills: {setup.listed_skills.join(", ")}</p>
          )}
          <p className="small">Plugins loaded: {list(setup.plugins)}</p>
          {setup.plugins_dropped.length > 0 && (
            <ul aria-label="Plugins not loaded" className="small">
              {setup.plugins_dropped.map((d, i) => (
                <li key={i}>
                  Not loaded: {d.name}: {d.reason}
                </li>
              ))}
            </ul>
          )}
          <p className="small">
            {setup.allow_mcp
              ? "Repo MCP servers are allowed for this repository."
              : `Repo MCP servers are off${
                  setup.disable_mcp.length ? ` (disabled: ${setup.disable_mcp.join(", ")})` : ""
                }.`}
          </p>
          {/* M4R Task 13 (M4S product review): the tool profile and the
              egress M4S Task 11 records, as plain text. */}
          {setup.tools !== undefined && <p className="small">{toolsLine(setup)}</p>}
          {setup.egress !== undefined && <p className="small">{egressLine(setup)}</p>}
          {/* end M4R Task 13 */}
          {setup.warnings.length > 0 && (
            <ul aria-label="Setup warnings" className="small">
              {setup.warnings.map((w, i) => (
                <li key={i} className="error">
                  {w}
                </li>
              ))}
            </ul>
          )}
          <details>
            <summary>What the repository ships</summary>
            <ul className="small">
              <li>CLAUDE.md: {yes(setup.repo.claude_md)}</li>
              <li>AGENTS.md: {yes(setup.repo.agents_md)}</li>
              <li>Skills (.claude/skills): {list(setup.repo.claude_skills)}</li>
              <li>Skills (.agents/skills): {list(setup.repo.agents_skills)}</li>
              <li>Agents: {list(setup.repo.claude_agents)}</li>
              <li>MCP servers (.mcp.json): {list(setup.repo.mcp_claude)}</li>
              <li>MCP servers (.codex): {list(setup.repo.mcp_codex)}</li>
              {setup.repo.hooks.map((h, i) => (
                <li key={i}>
                  Hook {h.event}
                  {h.matcher ? ` (${h.matcher})` : ""}: <code>{h.command}</code>
                  {h.exists === false && " (binary missing)"}
                </li>
              ))}
              {setup.repo.problems.map((p, i) => (
                <li key={`problem-${i}`} className="error">
                  Problem: {p}
                </li>
              ))}
            </ul>
          </details>
          <details>
            <summary>Instructions sent</summary>
            <pre>{setup.instructions}</pre>
          </details>
        </>
      )}
    </section>
  );
}
