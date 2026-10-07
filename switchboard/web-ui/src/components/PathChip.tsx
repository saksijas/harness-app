import { useEffect, useId, useRef, useState } from "react";
import { middleTruncate, splitPath } from "../lib/path";
import { ChevronDownIcon, CopyIcon, FileIcon } from "./icons";

const PARENT_MAX = 34;

/** A file path as a monospace chip: the filename first, the parent path cut
 * in the middle after it. The cut is display only: the chevron shows the
 * full path with a copy button, and Copy puts exactly the full path on the
 * clipboard. React text only. */
export function PathChip({ path }: { path: string }) {
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const id = useId();
  useEffect(() => () => clearTimeout(timer.current), []);
  const { name, parent } = splitPath(path);
  const copy = () => {
    void navigator.clipboard?.writeText(path).then(
      () => {
        setCopied(true);
        clearTimeout(timer.current);
        timer.current = setTimeout(() => setCopied(false), 1500);
      },
      () => undefined,
    );
  };
  return (
    <div className="path-chip" data-open={open ? "true" : undefined}>
      <div className="path-row">
        <span className="path-file" aria-hidden="true">
          <FileIcon />
        </span>
        <span className="path-text" data-testid="path-short">
          <span className="path-name">{name}</span>
          {parent && <span className="path-parent">{middleTruncate(parent, PARENT_MAX)}</span>}
        </span>
        <button
          type="button"
          className="ghost path-toggle"
          aria-expanded={open}
          aria-controls={id}
          aria-label={open ? "Hide full path" : "Show full path"}
          onClick={() => setOpen((o) => !o)}
        >
          <ChevronDownIcon />
        </button>
      </div>
      {open && (
        <div className="path-full" id={id}>
          <code data-testid="path-full">{path}</code>
          <button type="button" className="ghost" aria-label="Copy path" title="Copy path" onClick={copy}>
            <CopyIcon />
            <span className="sr-only" aria-live="polite">
              {copied ? "Copied" : ""}
            </span>
          </button>
        </div>
      )}
    </div>
  );
}
