// 083 T6: the one live line under a task's or run's stepper: the newest tool
// call and how long it has run ("running `cargo test` · 41s"), read from the
// run's activity (which the live event stream keeps current). Only this line
// ticks, once a second and only while the call is open; the feed never does.
import { memo, useEffect, useState } from "react";
import type { ApiEvent } from "../api/types";
import { callText, duration, latestTool, toolSpans } from "../lib/toolCalls";
import { stepFailed, failedToolIds } from "../lib/steps";

function useTick(on: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!on) return;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [on]);
  return now;
}

export const LiveLine = memo(function LiveLine({ events, live }: { events: ApiEvent[]; live: boolean }) {
  const call = latestTool(events);
  const span = call ? toolSpans(events.slice(events.indexOf(call))).get(call.id) : undefined;
  const open = live && !!span?.open;
  const now = useTick(open);
  if (!call) return null;
  const words = callText(call) || call.step?.text || "a tool";
  const failed = stepFailed(call, failedToolIds(events));
  const started = Date.parse(call.at);
  const ms = open ? Math.max(0, now - started) : span?.ms;
  const verb = open ? "running" : failed ? "failed" : "last ran";
  return (
    <p className="live-line" data-open={open}>
      <span className="live-line-verb">{verb}</span> <code>{words}</code>
      {ms != null && !Number.isNaN(ms) && <span className="num"> · {duration(ms)}</span>}
    </p>
  );
});
