// workspace Task 6 (spec §4): one tool call. Collapsed: its one line
// (lib/transcript toolLine) and how it ended. Expanded: the diff of a file
// edit, then the input and the result as text, each with what was cut, and
// a preview's whole body on demand (GET .../transcript/{seq}/body).
import { useMemo, useState } from "react";
import type { TranscriptEntry } from "../../api/types";
import { editsOf } from "../../lib/diff";
import { parseBody, sizeNote, toolLine } from "../../lib/transcript";
import { NamedIcon } from "../icons";
import { EditDiff } from "./EditDiff";

/** JSON pretty-printed; anything else as it is. */
function shown(body: string): string {
  const parsed = parseBody(body);
  return parsed !== null && typeof parsed === "object" ? JSON.stringify(parsed, null, 2) : body;
}

function Body({ entry, label }: { entry: TranscriptEntry; label: string }) {
  const [whole, setWhole] = useState<string | null>(null);
  const [state, setState] = useState<"idle" | "loading" | "failed">("idle");
  const note = whole === null ? sizeNote(entry) : sizeNote({ ...entry, preview: false, body: whole });
  const load = () => {
    if (!entry.body_url) return;
    setState("loading");
    fetch(entry.body_url, { credentials: "same-origin" })
      .then((r) => (r.ok ? r.text() : Promise.reject(new Error(String(r.status)))))
      .then((text) => {
        setWhole(text);
        setState("idle");
      })
      .catch(() => setState("failed"));
  };
  return (
    <div className="ws-tool-part">
      <p className="ws-tool-label muted small">{label}</p>
      <pre className="ws-tool-body" tabIndex={0} aria-label={label}>
        {shown(whole ?? entry.body) || "(empty)"}
      </pre>
      {note && <p className="muted small">{note}</p>}
      {entry.preview && whole === null && (
        <button type="button" onClick={load} disabled={state === "loading"}>
          {state === "loading" ? "Fetching the full output…" : "Load the full output"}
        </button>
      )}
      {state === "failed" && <p className="small" role="alert">Could not load the full output. Try again.</p>}
    </div>
  );
}

export function ToolCard({
  use,
  result,
  open,
  onToggle,
}: {
  use: TranscriptEntry | null;
  result: TranscriptEntry | null;
  open: boolean;
  onToggle: () => void;
}) {
  const tool = use?.tool ?? result?.tool ?? null;
  const line = use ? toolLine(tool, use.body) : `${tool ?? "Tool"} result`;
  const edits = useMemo(
    () => (open && use ? editsOf(tool, use.body, result?.body ?? null) : []),
    [open, use, tool, result],
  );
  const outcome = result === null ? "running" : result.is_error ? "failed" : "done";
  return (
    <div className="ws-tool" data-outcome={outcome} data-role="tool" /* 048 Task 8 */>
      <button type="button" className="ws-tool-head" aria-expanded={open} onClick={onToggle}>
        <span className="ws-chevron" aria-hidden="true" data-open={open}>
          <NamedIcon name="chevron" size={12} />
        </span>
        <span className="ws-tool-line">{line}</span>
        {outcome !== "done" && <span className="ws-tool-outcome small">{outcome === "failed" ? "Failed" : "Running…"}</span>}
      </button>
      {open && (
        <div className="ws-tool-detail">
          {edits.length > 0 && <EditDiff edits={edits} />}
          {use && <Body entry={use} label="Input" />}
          {result && <Body entry={result} label={result.is_error ? "Error" : "Result"} />}
        </div>
      )}
    </div>
  );
}
