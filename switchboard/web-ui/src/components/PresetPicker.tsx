// repolish Task 23: permission presets over the grants API (spec §14, R13).
// The selection is always read from the server's grants, never kept locally,
// so a failed call can never leave the picker claiming more or less than is
// in force. yolo stays a repos.yaml setting: the picker is disabled for it.
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { api, unwrap } from "../api/client";
import { type Duration, type Preset, expiryFor, isYolo, planPreset, presetOf, yoloSource } from "../lib/presets";
import { GrantChips } from "./GrantChips";
import { GRANTS_KEY, useGrants } from "./PermissionGrants";
import { plainError } from "./Notice";

const CHOICES: { value: Preset; title: string; sentence: string }[] = [
  { value: "ask", title: "Ask me first", sentence: "agents can read anything, but ask before editing or running commands." },
  { value: "edit", title: "Edit freely in their own copy", sentence: "agents can change files in their worktree; commands still ask." },
  { value: "edit_run", title: "Edit and run commands", sentence: "agents can also run commands in their worktree." },
];
const DURATIONS: { value: Duration; label: string }[] = [
  { value: "hour", label: "1 hour" },
  { value: "tonight", label: "Until tonight" },
  { value: "forever", label: "Until I revoke it" },
];

/** Re-renders every minute so countdowns and expiries follow the clock. */
export function useNow(everyMs = 60_000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), everyMs);
    return () => clearInterval(id);
  }, [everyMs]);
  return now;
}

export function PresetPicker({ repo }: { repo: string }) {
  const client = useQueryClient();
  const grants = useGrants();
  const now = useNow();
  const [duration, setDuration] = useState<Duration>("hour");
  const [busy, setBusy] = useState(false);
  const running = useRef(false);
  const [error, setError] = useState<string | null>(null);
  const all = grants.data?.active ?? [];

  // A grant that ran out while the page was open: ask the server again.
  useEffect(() => {
    if (all.some((g) => g.source !== "config" && g.expires_at && Date.parse(g.expires_at) <= now)) {
      void client.invalidateQueries({ queryKey: GRANTS_KEY });
    }
  }, [now, all, client]);

  if (!grants.data) return null;
  const yolo = isYolo(all, repo);
  const current = presetOf(all, repo); // repolish final fix (C-m1)
  const mine = all.filter((g) => g.repo === repo || g.repo === "*");

  async function apply(target: Preset, how: Duration) {
    if (running.current) return; // one change at a time: never applied twice
    running.current = true;
    setBusy(true);
    setError(null);
    try {
      // Plan against what the server holds now, not the page's last copy.
      const fresh = await client.fetchQuery({
        queryKey: GRANTS_KEY,
        queryFn: () => unwrap(api.GET("/api/grants")),
        staleTime: 0,
      });
      const plan = planPreset(fresh.active, repo, target, expiryFor(how));
      for (const id of plan.revoke) {
        await unwrap(api.DELETE("/api/grants/{grant_id}", { params: { path: { grant_id: id } } }));
      }
      if (plan.add) await unwrap(api.POST("/api/grants", { body: plan.add }));
    } catch (e) {
      setError(`Couldn't change permissions: ${plainError(e)}. The list shows what is in force.`);
    } finally {
      running.current = false;
      setBusy(false);
      await client.invalidateQueries({ queryKey: GRANTS_KEY });
    }
  }

  const name = `preset-${repo}`;
  return (
    <fieldset className="preset-picker" disabled={yolo || undefined}>
      <legend>{repo}</legend>
      {yolo && <p className="muted small">Auto ({yoloSource(all, repo)})</p>} {/* Pair Task 24: the source */}
      {CHOICES.map((c) => (
        <label key={c.value} className="preset-choice">
          <input
            type="radio"
            name={name}
            checked={!yolo && current === c.value}
            disabled={yolo || busy}
            onChange={() => void apply(c.value, duration)}
          />{" "}
          <strong>{c.title}</strong>
          <span className="muted small"> {c.sentence}</span>
        </label>
      ))}
      {!yolo && current === "custom" && (
        <p className="muted small">
          <strong>Custom</strong>: the grants below do not match a preset. Pick one to replace this repo&apos;s
          grants; a grant for every repo is changed under &quot;Customize by role&quot;.
        </p>
      )}
      <label>
        How long{" "}
        <select
          aria-label={`How long for ${repo}`}
          value={duration}
          disabled={yolo || busy || current === "custom"}
          onChange={(e) => {
            const next = e.target.value as Duration;
            setDuration(next);
            if (current === "edit" || current === "edit_run") void apply(current, next);
          }}
        >
          {DURATIONS.map((d) => (
            <option key={d.value} value={d.value}>
              {d.label}
            </option>
          ))}
        </select>
      </label>
      {!yolo && current === "custom" && <p className="muted small">Pick a preset to set a duration</p>}
      <p className="muted small">Read-only investigation is the Plan mode when you start a task.</p>
      {error && <p role="alert">{error}</p>}
      <GrantChips grants={mine} now={now} />
    </fieldset>
  );
}
// end repolish Task 23
