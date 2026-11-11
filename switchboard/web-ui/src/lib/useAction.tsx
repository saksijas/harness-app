// 075d: every mutation button shows it is working. `useAction(fn)` runs an
// async action and tracks `pending` and `error`; a second `run` while one is
// pending does nothing (a double click is one call). `ActionButton` is the
// button on top of it: disabled and `aria-busy` while pending, the error text
// under it (role=alert). Not for DecisionCard and the task card (they have
// their own pending state).
import { type ButtonHTMLAttributes, type ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { plainError } from "./plainError";

export interface Action<A extends unknown[], R> {
  run: (...args: A) => Promise<R | undefined>;
  pending: boolean;
  error: unknown;
  /** `plainError(error)`, or null. */
  errorText: string | null;
  reset: () => void;
}

export function useAction<A extends unknown[], R>(fn: (...args: A) => Promise<R> | R): Action<A, R> {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const busy = useRef(false);
  const latest = useRef(fn);
  latest.current = fn;
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const run = useCallback(async (...args: A): Promise<R | undefined> => {
    if (busy.current) return undefined;
    busy.current = true;
    setPending(true);
    setError(null);
    try {
      return await latest.current(...args);
    } catch (e) {
      if (alive.current) setError(e ?? new Error("failed"));
      return undefined;
    } finally {
      busy.current = false;
      if (alive.current) setPending(false);
    }
  }, []);
  const reset = useCallback(() => setError(null), []);
  return { run, pending, error, errorText: error == null ? null : plainError(error), reset };
}

type ButtonProps = Omit<ButtonHTMLAttributes<HTMLButtonElement>, "onClick" | "type"> & {
  /** What the button does; a rejection is shown under the button. */
  run: () => Promise<unknown> | unknown;
  /** Replaces the label while pending (default: the label stays). */
  pendingLabel?: ReactNode;
  children: ReactNode;
};

export function ActionButton({ run, pendingLabel, children, disabled, className, ...rest }: ButtonProps) {
  const action = useAction(run);
  return (
    <>
      <button
        {...rest}
        type="button"
        className={className}
        disabled={disabled || action.pending}
        aria-busy={action.pending || undefined}
        data-pending={action.pending || undefined}
        onClick={() => void action.run()}
      >
        {action.pending && pendingLabel !== undefined ? pendingLabel : children}
      </button>
      {action.errorText && (
        <span role="alert" className="action-error">
          {action.errorText}
        </span>
      )}
    </>
  );
}
