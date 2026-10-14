// repolish Task 25: the "?" keyboard map (spec §15.2). It lists what the
// hotkey registry holds right now, so a key that is not bound is not shown.
import * as Dialog from "@radix-ui/react-dialog";
import { useEffect, useState, useSyncExternalStore } from "react";
import { keyChips, listHotkeys, registerHotkey, subscribeHotkeys, type HotkeyScope } from "../lib/hotkeys";

const SCOPES: { scope: HotkeyScope; title: string }[] = [
  { scope: "global", title: "Everywhere" },
  { scope: "inbox", title: "Home" }, // P2e Task 5: the Inbox's keys live on Home
  { scope: "agents", title: "Tasks" }, // P2e Task 5
  { scope: "chat", title: "Chat" },
  { scope: "question", title: "Question" }, // repolish final fix
];

let snapshot = "";
const read = () => {
  const next = JSON.stringify(listHotkeys());
  if (next !== snapshot) snapshot = next;
  return snapshot;
};

export function KeyboardMap() {
  const [open, setOpen] = useState(false);
  useEffect(() => registerHotkey({ keys: "?", label: "Keyboard shortcuts", scope: "global", handler: () => setOpen(true) }), []);
  const keys = JSON.parse(useSyncExternalStore(subscribeHotkeys, read)) as ReturnType<typeof listHotkeys>;
  return (
    <Dialog.Root open={open} onOpenChange={setOpen}>
      <Dialog.Portal>
        <Dialog.Overlay className="palette-overlay" />
        <Dialog.Content className="palette keymap" aria-describedby={undefined}>
          <Dialog.Title>Keyboard shortcuts</Dialog.Title>
          {SCOPES.map(({ scope, title }) => {
            const rows = keys.filter((k) => k.scope === scope);
            if (rows.length === 0) return null;
            return (
              <section key={scope}>
                <h3>{title}</h3>
                <dl>
                  {rows.map((k, n) => (
                    <div key={`${k.scope}:${k.keys}:${n}`}>
                      <dt>{k.label}</dt>
                      <dd>
                        {keyChips(k.keys).map((c, i) => (
                          <kbd key={i}>{c}</kbd>
                        ))}
                      </dd>
                    </div>
                  ))}
                </dl>
              </section>
            );
          })}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
// end repolish Task 25
