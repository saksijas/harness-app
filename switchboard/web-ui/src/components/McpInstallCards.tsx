// 049 Task 10: MCP servers the orchestrator drafted from the operator's
// message (core/mcp_installs.py), waiting in Chat above the composer. One
// decision card each: what will run, one password field per key, the tools
// the probe saw, the diff of a re-pin. Approve only when Core says ready.
// Values are sent once and never shown again (the API never returns them).
import { useState } from "react";
import { useMcpInstallAction, useMcpInstalls, useMcpInstallSecrets } from "../api/queries";
import type { McpInstall } from "../api/types";
import { DecisionCard, type DecisionChoice } from "./DecisionCard";
import { ErrorNotice } from "./Notice";

function what(i: McpInstall): string {
  if (i.url) return `${i.transport} ${i.url}`;
  return [i.command ?? "(installed by Core)", ...i.args].join(" ");
}

function SecretFields({ install }: { install: McpInstall }) {
  const save = useMcpInstallSecrets();
  const keys = [...install.env_keys, ...install.header_keys];
  const [values, setValues] = useState<Record<string, string>>({});
  if (keys.length === 0) return null;
  const filled = new Set(install.filled_keys);
  const typed = Object.fromEntries(Object.entries(values).filter(([, v]) => v !== ""));
  const submit = () =>
    save.mutate(
      { id: install.id, values: typed },
      { onSuccess: () => setValues({}) }, // never keep a value in the page
    );
  return (
    <form
      className="mcp-secrets"
      onSubmit={(e) => {
        e.preventDefault();
        submit();
      }}
    >
      {keys.map((k) => (
        <label key={k} className="mcp-secret">
          <span>
            <code>{k}</code>
            {filled.has(k) && <span className="muted small"> (saved)</span>}
          </span>
          <input
            type="password"
            autoComplete="off"
            spellCheck={false}
            name={k}
            aria-label={k}
            value={values[k] ?? ""}
            onChange={(e) => setValues({ ...values, [k]: e.target.value })}
          />
        </label>
      ))}
      <button type="submit" disabled={Object.keys(typed).length === 0 || save.isPending}>
        Save
      </button>
      {save.error && <ErrorNotice error={save.error} />}
    </form>
  );
}

function Diff({ diff }: { diff: McpInstall["diff"] }) {
  if (!diff) return null;
  const d = diff as Record<string, unknown>;
  const list = (k: string) => (Array.isArray(d[k]) ? (d[k] as string[]) : []);
  const lines: string[] = [];
  if (list("changed").length) lines.push(`Changed: ${list("changed").join(", ")}`);
  if (d.version_from !== d.version_to) lines.push(`Version: ${String(d.version_from)} → ${String(d.version_to)}`);
  if (list("keys_added").length) lines.push(`New keys: ${list("keys_added").join(", ")}`);
  if (list("keys_removed").length) lines.push(`Keys dropped: ${list("keys_removed").join(", ")}`);
  if (list("tools_added").length) lines.push(`New tools: ${list("tools_added").join(", ")}`);
  if (list("tools_removed").length) lines.push(`Tools gone: ${list("tools_removed").join(", ")}`);
  return (
    <div className="mcp-diff" aria-label="Changes against the installed server">
      <p className="small">Replaces the installed server:</p>
      {lines.length ? (
        <ul className="small">
          {lines.map((l) => (
            <li key={l}>{l}</li>
          ))}
        </ul>
      ) : (
        <p className="muted small">No change but the check.</p>
      )}
    </div>
  );
}

function McpInstallCard({ install }: { install: McpInstall }) {
  const act = useMcpInstallAction();
  const send = (verb: "approve" | "deny" | "retry" | "discard") => act.mutate({ id: install.id, verb });
  const removing = install.action === "remove";
  const busy = install.state === "installing" || install.state === "probing";
  const choices: DecisionChoice[] =
    install.state === "ready"
      ? [
          { label: "Deny", tone: "danger", onChoose: () => send("deny") },
          { label: removing ? "Remove" : "Approve", tone: "primary", onChoose: () => send("approve") },
        ]
      : install.state === "failed"
        ? [
            { label: "Discard", tone: "danger", onChoose: () => send("discard") },
            { label: "Retry", tone: "primary", onChoose: () => send("retry") },
          ]
        : install.state === "needs_secrets"
          ? [{ label: "Deny", tone: "danger", onChoose: () => send("deny") }]
          : [];
  return (
    <div className="approval-wrap" data-mcp-install-id={install.id}>
      <DecisionCard
        kind="grant"
        avatar={{ role: null, status: "needs_you" }}
        title={`${removing ? "Remove" : "Install"} ${install.name} for ${install.scope_label}`}
        body={
          <>
            <pre className="input">{what(install)}</pre>
            {install.package && (
              <p className="small">
                {install.package.manager} package <code>{install.package.package}</code>
                {install.package.version ? ` ${install.package.version}` : " (latest, pinned at install)"}
              </p>
            )}
            <p className="muted small">Claude agents only.</p>
            {!removing && install.state !== "active" && <SecretFields install={install} />}
            {busy && (
              <p role="status" className="small">
                {install.state === "installing" ? "Installing the package…" : "Checking the server…"}
              </p>
            )}
            {install.error && <p className="small mcp-error">{install.error}</p>}
            {install.tools && install.tools.length > 0 && (
              <ul className="small mcp-tools" aria-label="Tools">
                {install.tools.map((t) => (
                  <li key={t.name}>
                    <code>{t.name}</code>
                    {t.read_only ? <span className="muted"> runs without asking</span> : <span className="muted"> asks</span>}
                  </li>
                ))}
              </ul>
            )}
            <Diff diff={install.diff} />
          </>
        }
        choices={choices}
      />
      {act.error && <ErrorNotice error={act.error} />}
    </div>
  );
}

export function McpInstallCards() {
  const q = useMcpInstalls("open");
  const open = q.data?.installs ?? [];
  if (open.length === 0) return null;
  return (
    <section aria-label="MCP servers waiting for you" className="connector-approvals mcp-installs">
      {open.map((i) => (
        <McpInstallCard key={i.id} install={i} />
      ))}
    </section>
  );
}
