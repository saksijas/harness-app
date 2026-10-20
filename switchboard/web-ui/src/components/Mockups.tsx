// mockups Task 6: the design mockups an agent drew for a question or a plan
// (sb/core/mockups.py copies them; GET /api/mockups/{id} serves them under a
// CSP sandbox). SVG and PNG are <img>: an image cannot run script or load
// anything. HTML is an <iframe> with an empty `sandbox` attribute: no script,
// an opaque origin, no forms, popups or navigation of this page. A thumbnail
// enlarges in a dialog (click or Enter; Escape or Close shuts it).
import * as Dialog from "@radix-ui/react-dialog";
import { useRef, useState } from "react";
import type { Mockup } from "../api/types";

export function mockupSrc(m: Mockup): string {
  return `/api/mockups/${encodeURIComponent(m.id)}`;
}

/** The mockups of question `question` (null: the routine question or plan)
 * and option `option` (null: the question itself), in their order. */
export function mockupsAt(all: Mockup[] | undefined, question: number | null, option: number | null): Mockup[] {
  return (all ?? []).filter((m) => m.question === question && m.option === option);
}

/** How many mockups can be shown (the ones with a problem are a line only). */
export function shownCount(all: Mockup[] | undefined): number {
  return (all ?? []).filter((m) => m.problem == null).length;
}

function Preview({ m, large = false }: { m: Mockup; large?: boolean }) {
  const label = `Mockup: ${m.name}`;
  if (m.kind === "html") {
    return (
      <iframe
        className={large ? "mockup-frame large" : "mockup-frame"}
        sandbox=""
        src={mockupSrc(m)}
        referrerPolicy="no-referrer"
        loading="lazy"
        title={label}
        tabIndex={large ? undefined : -1}
      />
    );
  }
  return <img className={large ? "mockup-img large" : "mockup-img"} src={mockupSrc(m)} alt={label} loading="lazy" />;
}

export function Mockups({ mockups }: { mockups: Mockup[] | undefined }) {
  const [open, setOpen] = useState<Mockup | null>(null);
  // No Trigger element: the thumbnail that opened it gets focus back.
  const opener = useRef<HTMLButtonElement | null>(null);
  const list = mockups ?? [];
  if (list.length === 0) return null;
  const shown = list.filter((m) => m.problem == null);
  const problems = list.filter((m) => m.problem != null);
  return (
    <div className="mockups">
      {shown.length > 0 && (
        <ul className="mockup-list" aria-label="Mockups">
          {shown.map((m) => (
            <li key={m.id} className="mockup">
              <div className="mockup-thumb">
                <Preview m={m} />
                <button
                  type="button"
                  className="mockup-open"
                  aria-label={`Enlarge mockup ${m.name}`}
                  onClick={(event) => {
                    event.stopPropagation(); // a card's own click selects it
                    opener.current = event.currentTarget;
                    setOpen(m);
                  }}
                />
              </div>
              <span className="mockup-name">{m.name}</span>
            </li>
          ))}
        </ul>
      )}
      {problems.map((m) => (
        <p key={m.id} className="muted small mockup-problem">
          Mockup {m.name} not shown: {m.problem}
        </p>
      ))}
      <Dialog.Root open={open !== null} onOpenChange={(o) => !o && setOpen(null)}>
        <Dialog.Portal>
          <Dialog.Overlay className="confirm-overlay" />
          <Dialog.Content
            className="mockup-dialog"
            aria-describedby={undefined}
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              opener.current?.focus();
            }}
          >
            <div className="mockup-dialog-head">
              <Dialog.Title>{open?.name}</Dialog.Title>
              <Dialog.Close className="mockup-close">Close</Dialog.Close>
            </div>
            {open && <Preview m={open} large />}
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </div>
  );
}
// end mockups Task 6
