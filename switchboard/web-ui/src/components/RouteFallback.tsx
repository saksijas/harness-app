// 083 F1/T1: what shows while a route's chunk loads. Nothing for 200 ms (a
// cached chunk arrives before that, so there is no flash), then a skeleton.
import { useEffect, useState } from "react";
import { ListSkeleton } from "./Skeleton";

export const FALLBACK_DELAY_MS = 200;

export function RouteFallback() {
  const [late, setLate] = useState(false);
  useEffect(() => {
    const id = window.setTimeout(() => setLate(true), FALLBACK_DELAY_MS);
    return () => window.clearTimeout(id);
  }, []);
  return late ? <ListSkeleton rows={4} label="Loading page" /> : null;
}
