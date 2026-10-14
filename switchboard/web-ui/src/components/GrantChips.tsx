// repolish Task 23: one chip per grant in force on a repo, with a countdown.
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "../api/client";
import type { components } from "../api/schema";
import { minutesLeft } from "../lib/presets";
import { GRANTS_KEY, KIND_WORDS } from "./PermissionGrants";
import { ErrorNotice } from "./Notice";

type Grant = components["schemas"]["GrantOut"];

function words(kinds: string[]): string {
  if (kinds.includes("*")) return "Everything";
  const text = kinds.map((k) => (KIND_WORDS[k] ?? k).toLowerCase()).join(", ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function left(g: Grant, now: number): string {
  if (!g.expires_at) return "until revoked";
  const m = minutesLeft(g.expires_at, now);
  return m === null || m < 1 ? "expiring" : `${m} min left`;
}

/** `grants` are the repo's (and every-repo) stored grants; expired ones are not shown. */
export function GrantChips({ grants, now }: { grants: Grant[]; now: number }) {
  const client = useQueryClient();
  const revoke = useMutation({
    mutationFn: (id: string) =>
      unwrap(api.DELETE("/api/grants/{grant_id}", { params: { path: { grant_id: id } } })),
    onSettled: () => client.invalidateQueries({ queryKey: GRANTS_KEY }),
  });
  const shown = grants.filter(
    (g) => g.status === "active" && g.source !== "config" && (!g.expires_at || Date.parse(g.expires_at) > now),
  );
  if (shown.length === 0) return null;
  return (
    <>
      <ul className="grant-chips" aria-label="Grants in force">
        {shown.map((g) => (
          <li key={g.id} className="grant-chip">
            <span>
              {g.repo === "*" ? "Every repo: " : ""}
              {words(g.kinds)} · {left(g, now)}
            </span>
            <button type="button" aria-label={`Revoke ${g.text}`} disabled={revoke.isPending} onClick={() => revoke.mutate(g.id)}>
              Revoke
            </button>
          </li>
        ))}
      </ul>
      {revoke.error && <ErrorNotice error={revoke.error} />}
    </>
  );
}
// end repolish Task 23
