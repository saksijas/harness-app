import { type ReactNode, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { ApiError, refusalOf } from "../api/client";

// P2e Task 2 (U6): one notice for every message that is not a page. Errors and
// warnings are announced at once (role alert); info and success wait (role status).

export type Tone = "info" | "success" | "warning" | "error";

// Dismissals last for the session: memory first, sessionStorage so a reload keeps them.
const dismissed = new Set<string>();
const STORE = "sb.notice.dismissed";
function stored(): string[] {
  try {
    return JSON.parse(sessionStorage.getItem(STORE) ?? "[]") as string[];
  } catch {
    return [];
  }
}
function isDismissed(key: string): boolean {
  return dismissed.has(key) || stored().includes(key);
}
function remember(key: string) {
  dismissed.add(key);
  try {
    sessionStorage.setItem(STORE, JSON.stringify([...new Set([...stored(), key])]));
  } catch {
    /* private window: memory is enough */
  }
}
/** For tests: forget every dismissal. */
export function resetNoticeMemory() {
  dismissed.clear();
  try {
    sessionStorage.removeItem(STORE);
  } catch {
    /* ignore */
  }
}

export function Notice({
  tone,
  title,
  children,
  action,
  onRetry,
  dismissKey,
}: {
  tone: Tone;
  title?: string;
  children?: ReactNode;
  action?: ReactNode;
  onRetry?: () => void;
  /** Dismissible when set. Put what makes a message new into the key, so a new error shows again. */
  dismissKey?: string;
}) {
  const [gone, setGone] = useState(() => (dismissKey ? isDismissed(dismissKey) : false));
  const [open, setOpen] = useState(false);
  const [clipped, setClipped] = useState(false);
  const body = useRef<HTMLDivElement>(null);

  const measure = useCallback(() => {
    const el = body.current;
    if (el && !open) setClipped(el.scrollHeight > el.clientHeight + 1);
  }, [open]);
  useLayoutEffect(measure);
  useEffect(() => {
    window.addEventListener("resize", measure);
    return () => window.removeEventListener("resize", measure);
  }, [measure]);

  useEffect(() => {
    setGone(dismissKey ? isDismissed(dismissKey) : false);
  }, [dismissKey]);
  if (gone) return null;

  return (
    <div className="sb-notice" data-tone={tone} role={tone === "error" || tone === "warning" ? "alert" : "status"}>
      <div className="sb-notice-main">
        {title && <strong className="sb-notice-title">{title}</strong>}
        <div ref={body} className="sb-notice-body" data-open={open || undefined}>
          {children}
        </div>
        {(clipped || open) && (
          <button type="button" className="sb-notice-more" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
            {open ? "less" : "more"}
          </button>
        )}
      </div>
      {(onRetry || action || dismissKey) && (
        <div className="sb-notice-actions">
          {onRetry && (
            <button type="button" onClick={onRetry}>
              Retry
            </button>
          )}
          {action}
          {dismissKey && (
            <button
              type="button"
              aria-label="Dismiss"
              onClick={() => {
                remember(dismissKey);
                setGone(true);
              }}
            >
              Dismiss
            </button>
          )}
        </div>
      )}
    </div>
  );
}

/** What a person should read for a failed request. */
export function plainError(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof TypeError) return "Could not reach Switchboard. Check your connection and try again.";
  if (error instanceof Error && error.message) return error.message;
  return "Something went wrong. Try again.";
}

/**
 * The error notice every query and mutation uses. An admission refusal keeps its
 * reason-plus-fix shape; anything else reads as plain text. Pass `onRetry` for a
 * failed read, leave it out for a failed action the person can simply tap again.
 */
export function ErrorNotice({
  error,
  title,
  onRetry,
  prefix,
  tone = "error",
}: {
  error: unknown;
  title?: string;
  onRetry?: () => void;
  prefix?: string;
  /** `info` for a quiet line that must not interrupt (a status read that failed). */
  tone?: Tone;
}) {
  const refusal = refusalOf(error);
  return (
    <Notice tone={tone} title={title} onRetry={onRetry}>
      {refusal ? (
        <>
          {refusal.reason}
          {refusal.fix && (
            <>
              <br />
              Fix: {refusal.fix}
            </>
          )}
        </>
      ) : (
        <>
          {prefix}
          {plainError(error)}
        </>
      )}
    </Notice>
  );
}
