// 089: a link with a #fragment (the Crew desk's "Needs attention" rows to an
// Asks group, /crew/ticks to the latest ticks) scrolls to its target once the
// page has drawn it. The router does not; it only changes the URL.
import { useEffect } from "react";
import { useLocation } from "react-router";

export function useHashScroll(ready: boolean): void {
  const { hash } = useLocation();
  useEffect(() => {
    if (!ready || hash.length < 2) return;
    let id = hash.slice(1);
    try {
      id = decodeURIComponent(id);
    } catch {
      // a malformed fragment: look it up as it is
    }
    document.getElementById(id)?.scrollIntoView({ block: "start" });
  }, [ready, hash]);
}
