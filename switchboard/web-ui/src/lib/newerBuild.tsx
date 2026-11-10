// 075 Task 2: a reload bar when a newer web build is deployed. The service
// worker takes a new build over at once, but an open page keeps running the
// old bundle until it reloads. `vite build` writes dist/version.json with the
// id compiled into this bundle (`__BUILD_ID__`); the page reads it every 5
// minutes and when the tab is shown again. The daemon serves it no-cache and
// the service worker never precaches .json, so the read reaches the build on
// disk. A dev page (id "dev") never reads; a failed read shows nothing.
import { useEffect, useState } from "react";

export const VERSION_URL = "/app/version.json";
export const CHECK_MS = 5 * 60_000;

async function servedBuild(): Promise<string | null> {
  try {
    const response = await fetch(VERSION_URL, { cache: "no-store", credentials: "same-origin" });
    if (!response.ok) return null;
    const body = (await response.json()) as { build?: unknown };
    return typeof body.build === "string" && body.build ? body.build : null;
  } catch {
    return null;
  }
}

/** True once the served build differs from `current` (it stays true). */
export function useNewerBuild(current: string): boolean {
  const [newer, setNewer] = useState(false);
  useEffect(() => {
    if (current === "dev" || newer) return;
    let live = true;
    const check = () =>
      void servedBuild().then((served) => {
        if (live && served !== null && served !== current) setNewer(true);
      });
    const shown = () => {
      if (document.visibilityState === "visible") check();
    };
    check();
    const timer = setInterval(check, CHECK_MS);
    document.addEventListener("visibilitychange", shown);
    return () => {
      live = false;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", shown);
    };
  }, [current, newer]);
  return newer;
}

export function NewerBuildBar({
  current = __BUILD_ID__,
  reload = () => window.location.reload(),
}: {
  current?: string;
  reload?: () => void;
}) {
  if (!useNewerBuild(current)) return null;
  return (
    <div className="update-bar" role="status" aria-live="polite">
      <span>A newer version of Switchboard is ready.</span>
      <button type="button" className="primary" onClick={reload}>
        Reload
      </button>
    </div>
  );
}
// end 075 Task 2
