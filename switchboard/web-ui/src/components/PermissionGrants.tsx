// yolo mode: Settings' "Permission grants" card (core/grants.py). It lists
// the grants in force (a repos.yaml `yolo: true` says how to turn it off; a
// stored one has Revoke), the orchestrator's proposals waiting for the
// operator (Grant, Grant for 1 hour, No), and a "+ Grant" form with the scope
// picks. Every text is Core's, rendered as text.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { ApiError, api, unwrap } from "../api/client";
import type { components } from "../api/schema";
import { ErrorNotice } from "./Notice";

type Grant = components["schemas"]["GrantOut"];
type Choice = "grant" | "hour" | "no";

const KEY = ["grants"] as const;
const LABELS: Record<Choice, string> = { grant: "Grant", hour: "Grant for 1 hour", no: "No" };

// repolish Task 23: shared with the preset picker, plus plain-word labels.
export const GRANTS_KEY = KEY;
export const ROLE_WORDS: Record<string, string> = {
  planner: "Planner", builder: "Builder", reviewer: "Reviewer", stack_reviewer: "Stack reviewer", manual: "Manual",
};
export const KIND_WORDS: Record<string, string> = {
  read: "Read files", edit_in_worktree: "Edit files", bash_read: "Run read-only commands",
  bash: "Run any command", other_tool: "Other tools",
};
// end repolish Task 23

function useGrants() {
  return useQuery({ queryKey: KEY, queryFn: () => unwrap(api.GET("/api/grants")), retry: false });
}
// repolish Task 23: the picker shares the grants query.
export { useGrants };
// end repolish Task 23

function useGrantActions() {
  const client = useQueryClient();
  const settled = () => client.invalidateQueries({ queryKey: KEY });
  const add = useMutation({
    mutationFn: (body: components["schemas"]["GrantIn"]) => unwrap(api.POST("/api/grants", { body })),
    onSettled: settled,
  });
  const revoke = useMutation({
    mutationFn: (id: string) =>
      unwrap(api.DELETE("/api/grants/{grant_id}", { params: { path: { grant_id: id } } })),
    onSettled: settled,
  });
  const answer = useMutation({
    mutationFn: ({ id, choice }: { id: string; choice: Choice }) =>
      unwrap(
        api.POST("/api/grants/{grant_id}/answer", {
          params: { path: { grant_id: id } },
          body: { choice },
        }),
      ),
    onSettled: settled,
  });
  return { add, revoke, answer };
}

// fullaccess: each repo's full-access mode and where it comes from; the
// switch itself stays in repos.yaml / switchboard.yaml (as yolo's).
type FullAccess = components["schemas"]["FullAccessOut"];
const FULL_ACCESS_SOURCE: Record<FullAccess["source"], string> = {
  repo: "set in repos.yaml",
  inherited: "inherited from switchboard.yaml",
  server: "ignored in server mode",
};

function FullAccessList({ rows }: { rows: FullAccess[] }) {
  return (
    <>
      <h3 className="small">Full access</h3>
      <p className="muted small">
        Build runs and checks of these repos run with no sandbox, full network and your
        environment (SSH agent and gh login included). Turn it off per repo with{" "}
        <code>full_access: false</code> in repos.yaml.
      </p>
      <ul aria-label="Full access">
        {rows.map((r) => (
          <li key={r.repo}>
            {`${r.repo}: ${r.on ? "on" : "off"} (${FULL_ACCESS_SOURCE[r.source]})`}
          </li>
        ))}
      </ul>
    </>
  );
}
// end fullaccess

// skip permissions: the orchestrator's and each repo's skip-permissions mode
// (Claude runs start with --dangerously-skip-permissions), styled like Full
// access; the switch stays in switchboard.yaml / repos.yaml.
type SkipPermissions = components["schemas"]["SkipPermissionsOut"];
const SKIP_SOURCE: Record<SkipPermissions["source"], string> = {
  global: "switchboard.yaml",
  repo: "set in repos.yaml",
  inherited: "inherited from switchboard.yaml",
};

function SkipPermissionsList({ rows }: { rows: SkipPermissions[] }) {
  return (
    <>
      <h3 className="small">Skip permissions</h3>
      <p className="muted small">
        Claude runs of these repos start with <code>--dangerously-skip-permissions</code>: nothing
        is asked and Switchboard denies nothing (edits outside the worktree and git push included).
        AskUserQuestion and connector writes still reach you. Turn it off with{" "}
        <code>skip_permissions: false</code>.
      </p>
      <ul aria-label="Skip permissions">
        {rows.map((r) => (
          <li key={r.target}>
            {`${r.target}: ${r.on ? "on" : "off"} (${SKIP_SOURCE[r.source]})`}
          </li>
        ))}
      </ul>
    </>
  );
}
// end skip permissions

function until(g: Grant): string {
  return g.expires_at ? ` until ${new Date(g.expires_at).toLocaleString()}` : "";
}

export function PermissionGrants() {
  const grants = useGrants();
  const { add, revoke, answer } = useGrantActions();
  const [repo, setRepo] = useState("*");
  const [roles, setRoles] = useState<string[]>([]);
  const [kinds, setKinds] = useState<string[]>([]);
  const [hour, setHour] = useState(false);
  const data = grants.data;
  const toggle = (list: string[], set: (v: string[]) => void, value: string) =>
    set(list.includes(value) ? list.filter((v) => v !== value) : [...list, value]);
  const error = add.error ?? revoke.error ?? answer.error;
  // A server without /api/grants (older daemon) shows nothing.
  if (grants.error instanceof ApiError && grants.error.status === 404) return null;

  return (
    <section className="card permission-grants" aria-labelledby="grants-heading">
      <h2 id="grants-heading">Permission grants</h2>
      <p className="muted small">
        Requests a grant covers run without asking you. Never covered: web tools, changed skills,
        edits outside the worktree, Codex approvals and Switchboard&apos;s own gates.
      </p>
      {grants.isError && <ErrorNotice error={grants.error} onRetry={() => void grants.refetch()} />}
      {error && <ErrorNotice error={error} />}
      {/* fullaccess: above the grants (an older daemon sends none) */}
      {data && (data.full_access ?? []).length > 0 && (
        <FullAccessList rows={data.full_access ?? []} />
      )}
      {/* skip permissions: below Full access (an older daemon sends none) */}
      {data && (data.skip_permissions ?? []).length > 0 && (
        <SkipPermissionsList rows={data.skip_permissions ?? []} />
      )}
      {data && data.active.length === 0 && (
        <p className="muted">No grants: every request asks you.</p>
      )}
      {data && data.active.length > 0 && (
        <ul aria-label="Active grants">
          {data.active.map((g) => (
            <li key={g.id}>
              {g.text}
              {until(g)}
              {g.source === "config" ? (
                <span className="muted small">
                  {/* Pair Task 24: yolo is on by default; say where it comes from */}
                  {g.reason.includes("inherited")
                    ? " (on by default; set yolo: false in switchboard.yaml, or on this repo in repos.yaml)"
                    : " (repos.yaml yolo: true; set it to false to revoke)"}
                </span>
              ) : (
                <button
                  type="button"
                  aria-label={`Revoke ${g.text}`}
                  disabled={revoke.isPending}
                  onClick={() => revoke.mutate(g.id)}
                >
                  Revoke
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      {data && data.proposed.length > 0 && (
        <ul aria-label="Proposed grants">
          {data.proposed.map((g) => (
            <li key={g.id}>
              <span>Allow {g.text} without asking?</span>
              {g.reason && <div className="muted small">Orchestrator&apos;s reason: {g.reason}</div>}
              {(Object.keys(LABELS) as Choice[]).map((choice) => (
                <button
                  key={choice}
                  type="button"
                  disabled={answer.isPending}
                  onClick={() => answer.mutate({ id: g.id, choice })}
                >
                  {LABELS[choice]}
                </button>
              ))}
            </li>
          ))}
        </ul>
      )}
      {data && (
        <form
          aria-label="New grant"
          onSubmit={(e) => {
            e.preventDefault();
            add.mutate({
              repo,
              roles: roles.length ? roles : ["*"],
              kinds: kinds.length ? kinds : ["*"],
              expires_at: hour ? new Date(Date.now() + 3600_000).toISOString() : null,
              reason: "",
            });
          }}
        >
          <label>
            Repo{" "}
            <select value={repo} onChange={(e) => setRepo(e.target.value)}>
              <option value="*">every repo</option>
              {data.repos.map((r) => (
                <option key={r} value={r}>
                  {r}
                </option>
              ))}
            </select>
          </label>
          <fieldset>
            <legend>Roles (none picked: all)</legend>
            {data.roles.map((r) => (
              <label key={r}>
                <input type="checkbox" checked={roles.includes(r)} onChange={() => toggle(roles, setRoles, r)} />{" "}
                {ROLE_WORDS[r] ?? r}{/* repolish Task 23 */}
              </label>
            ))}
          </fieldset>
          <fieldset>
            <legend>Requests (none picked: all)</legend>
            {data.kinds.map((k) => (
              <label key={k}>
                <input type="checkbox" checked={kinds.includes(k)} onChange={() => toggle(kinds, setKinds, k)} />{" "}
                {KIND_WORDS[k] ?? k}{/* repolish Task 23 */}
              </label>
            ))}
          </fieldset>
          <label>
            <input type="checkbox" checked={hour} onChange={() => setHour(!hour)} /> for 1 hour only
          </label>
          <button type="submit" disabled={add.isPending}>
            + Grant
          </button>
        </form>
      )}
    </section>
  );
}
// end yolo mode
