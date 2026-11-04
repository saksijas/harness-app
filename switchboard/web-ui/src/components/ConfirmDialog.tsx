import * as AlertDialog from "@radix-ui/react-dialog";
import { type ReactNode, useCallback, useLayoutEffect, useRef, useState } from "react";

// P2e Task 2 (U3): for what cannot be undone. It names the consequence and the
// button says the verb ("Cancel delivery", not "OK"). Radix traps Tab inside and
// closes on Escape; focus starts on the safe button. Nothing outside closes it.

export function ConfirmDialog({
  open,
  onOpenChange,
  title,
  consequence,
  confirmLabel,
  cancelLabel = "Keep it",
  onConfirm,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  consequence: ReactNode;
  confirmLabel: string;
  cancelLabel?: string;
  onConfirm: () => void;
}) {
  const safe = useRef<HTMLButtonElement>(null);
  // No Trigger element: remember what had focus, and give it back on close.
  const returnTo = useRef<HTMLElement | null>(null);
  useLayoutEffect(() => {
    if (open && document.activeElement instanceof HTMLElement) returnTo.current = document.activeElement;
  }, [open]);
  return (
    <AlertDialog.Root open={open} onOpenChange={onOpenChange}>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="confirm-overlay" />
        <AlertDialog.Content
          className="confirm-dialog"
          role="alertdialog"
          onOpenAutoFocus={(event) => {
            event.preventDefault();
            safe.current?.focus();
          }}
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            returnTo.current?.focus();
          }}
          // 053: as Radix's own AlertDialog, only its buttons and Escape
          // answer it: a click or a focus change outside does not
          onInteractOutside={(event) => event.preventDefault()}
        >
          <AlertDialog.Title>{title}</AlertDialog.Title>
          <AlertDialog.Description>{consequence}</AlertDialog.Description>
          <div className="confirm-actions">
            <button type="button" ref={safe} onClick={() => onOpenChange(false)}>
              {cancelLabel}
            </button>
            <button
              type="button"
              className="danger"
              onClick={() => {
                onConfirm();
                onOpenChange(false);
              }}
            >
              {confirmLabel}
            </button>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>
  );
}

export interface ConfirmAsk {
  title: string;
  consequence: ReactNode;
  confirmLabel: string;
  cancelLabel?: string;
}

/**
 * `const { confirm, dialog } = useConfirm()`; render `{dialog}` once, then
 * `if (await confirm({...})) doIt()`. Replaces the browser's native confirm box, call for call.
 */
export function useConfirm() {
  const [ask, setAsk] = useState<ConfirmAsk | null>(null);
  const settle = useRef<((ok: boolean) => void) | null>(null);
  const confirm = useCallback(
    (next: ConfirmAsk) =>
      new Promise<boolean>((resolve) => {
        settle.current?.(false);
        settle.current = resolve;
        setAsk(next);
      }),
    [],
  );
  const close = (ok: boolean) => {
    settle.current?.(ok);
    settle.current = null;
    setAsk(null);
  };
  const last = useRef<ConfirmAsk | null>(null);
  if (ask) last.current = ask;
  const shown = ask ?? last.current;
  const dialog = shown ? (
    <ConfirmDialog
      open={ask !== null}
      onOpenChange={(open) => {
        if (!open && settle.current) close(false);
      }}
      title={shown.title}
      consequence={shown.consequence}
      confirmLabel={shown.confirmLabel}
      cancelLabel={shown.cancelLabel}
      onConfirm={() => close(true)}
    />
  ) : null;
  return { confirm, dialog };
}
