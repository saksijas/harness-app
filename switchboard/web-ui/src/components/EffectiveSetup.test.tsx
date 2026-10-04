/*
 * Failure modes (written before the code):
 * 1. A run from before M3b (setup: null) crashes the page or shows an empty,
 *    misleading setup instead of saying nothing was recorded.
 * 2. A plugin is dropped and the reason is never shown (the operator cannot
 *    tell "the repo turned it off" from "it is broken").
 * 3. A repo skill the runtime cannot see is shown as if it were used.
 * 4. Repo strings (hook commands, instructions, problems) rendered as HTML.
 * 5. A hook whose binary is missing looks like a healthy hook; a hook whose
 *    existence is unknown (exists: null) is flagged as missing.
 * 6. Two identical hooks or warnings collide on React keys and one vanishes.
 * 7. Detection problems (invalid JSON in .claude/settings.json) are hidden.
 * 8. MCP policy unclear: which repo servers were turned off, or that they
 *    are allowed.
 */
import { render, screen, within } from "@testing-library/react";
import { expect, test } from "vitest";
import { personaSnapshot, setupOut } from "../test/fixtures";
import { EffectiveSetup } from "./EffectiveSetup";

const DEAD_HOOK = {
  source: ".claude/settings.json",
  event: "PreToolUse",
  matcher: "Bash",
  command: "/Users/x/.local/bin/graphify hook-guard",
  binary: "/Users/x/.local/bin/graphify",
  exists: false,
};

test("shows persona, repo skill, plugins, mcp policy, repo contents and the instructions", () => {
  render(
    <EffectiveSetup
      persona={personaSnapshot({ name: "Planner", role: "plan", capability: "read_only" })}
      setup={setupOut({
        mapped_skill: "platform-spec",
        mapped_skill_found: true,
        plugins: [],
        plugins_dropped: [{ name: "superpowers", reason: "disabled by the repo (enabledPlugins)" }],
        disable_mcp: ["linear"],
        warnings: ["hook binary not found: /Users/x/.local/bin/graphify (PreToolUse)"],
        instructions: "Persona text.\n\n<b>not html</b>",
        repo: {
          claude_md: true, agents_md: false, claude_skills: ["platform-spec"], agents_skills: [],
          claude_agents: [], mcp_claude: ["linear"], mcp_codex: [], enabled_plugins: {}, problems: [],
          hooks: [DEAD_HOOK],
        },
      })}
    />,
  );
  expect(screen.getByText(/Planner/)).toBeInTheDocument();
  expect(screen.getByText("read_only", { exact: false })).toBeInTheDocument();
  expect(screen.getByText("platform-spec", { selector: "code" })).toBeInTheDocument();
  expect(screen.getByText(/disabled by the repo \(enabledPlugins\)/)).toBeInTheDocument();
  expect(screen.getByText(/Repo MCP servers are off/)).toHaveTextContent("linear");
  expect(screen.getByText("CLAUDE.md", { exact: false })).toBeInTheDocument();
  const warnings = screen.getByRole("list", { name: "Setup warnings" });
  expect(within(warnings).getByText(/hook binary not found/)).toBeInTheDocument();
  expect(screen.getByText(/binary missing/)).toBeInTheDocument();
  const pre = screen.getByText(/Persona text\./, { selector: "pre" });
  expect(pre.textContent).toContain("<b>not html</b>");
  expect(pre.querySelector("b")).toBeNull();
});

test("a mapped skill the runtime cannot see is not presented as used", () => {
  render(
    <EffectiveSetup
      persona={personaSnapshot()}
      setup={setupOut({ mapped_skill: "platform-implement", mapped_skill_found: false })}
    />,
  );
  expect(screen.getByText(/not available to this runtime/)).toBeInTheDocument();
  expect(screen.queryByText(/\(used\)/)).not.toBeInTheDocument();
});

test("a run from before personas says so", () => {
  render(<EffectiveSetup persona={personaSnapshot({ name: "(no persona)" })} setup={null} />);
  expect(screen.getByText(/before setup was recorded/)).toBeInTheDocument();
});

test("repo strings stay text, duplicates are all shown, unknown hooks are not flagged", () => {
  render(
    <EffectiveSetup
      persona={personaSnapshot()}
      setup={setupOut({
        allow_mcp: true,
        warnings: ["same warning", "same warning"],
        repo: {
          ...setupOut().repo,
          problems: [".claude/settings.json: invalid JSON"],
          hooks: [
            DEAD_HOOK,
            DEAD_HOOK,
            { ...DEAD_HOOK, command: "<img src=x onerror=alert(1)>", binary: "<img", exists: null },
          ],
        },
      })}
    />,
  );
  expect(screen.getAllByText(/binary missing/)).toHaveLength(2);
  expect(within(screen.getByRole("list", { name: "Setup warnings" })).getAllByRole("listitem"))
    .toHaveLength(2);
  const markup = screen.getByText("<img src=x onerror=alert(1)>", { selector: "code" });
  expect(markup.querySelector("img")).toBeNull();
  expect(markup.parentElement).not.toHaveTextContent("binary missing");
  expect(screen.getByText(/invalid JSON/)).toBeInTheDocument();
  expect(screen.getByText(/Repo MCP servers are allowed/)).toBeInTheDocument();
});
