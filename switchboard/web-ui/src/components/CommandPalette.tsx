// repolish Task 25: the ⌘K palette (spec §15.1, R14).
//
// It only navigates, opens New task, and opens things. It never stops,
// pauses or grants anything: those stay on their own pages.
import { useQueryClient } from "@tanstack/react-query";
import { Command } from "cmdk";
import { useEffect, useState } from "react";
import { useNavigate } from "react-router";
import { keys, useInboxItems, useOverview } from "../api/queries";
import { registerHotkey, triggerHotkey } from "../lib/hotkeys";
import { SETTINGS_PAGES } from "../pages/settings/SettingsLayout";
import { NamedIcon } from "./icons";
import { useNewTask } from "./NewTaskSheet";

// P2e Task 5: Home · Tasks · Chat (Settings pages follow)
const PLACES = [
  { to: "/", label: "Home" },
  { to: "/tasks", label: "Tasks" },
  { to: "/chat", label: "Chat" },
];

/** The list is its own component so it mounts per open and reads fresh data. */
function Items({ close }: { close: () => void }) {
  const navigate = useNavigate();
  const newTask = useNewTask();
  const overview = useOverview();
  const inbox = useInboxItems();
  const client = useQueryClient();
  // Every open refetches: a run that ended must not be listed.
  useEffect(() => {
    void client.invalidateQueries({ queryKey: keys.overview });
    void client.invalidateQueries({ queryKey: keys.inbox });
  }, [client]);

  const go = (to: string) => () => {
    close();
    void navigate(to);
  };
  const runs = overview.data?.runs ?? [];
  const queued = overview.data?.queue ?? []; // "Up next"
  const needs = (inbox.data?.items ?? []).filter((i) => i.section === "needs_you");

  return (
    <Command.List>
      <Command.Empty>Nothing matches.</Command.Empty>
      <Command.Group heading="Go to">
        {PLACES.map((p) => (
          <Command.Item key={p.to} value={`go ${p.label}`} onSelect={go(p.to)}>
            {p.label}
          </Command.Item>
        ))}
        {SETTINGS_PAGES.map((p) => (
          <Command.Item key={p.slug} value={`go settings ${p.label}`} onSelect={go(`/settings/${p.slug}`)}>
            {p.label}
            <span className="palette-hint">Settings</span>
          </Command.Item>
        ))}
      </Command.Group>
      {runs.length + queued.length > 0 && (
        <Command.Group heading="Agents">
          {runs.map((r) => (
            <Command.Item key={r.id} value={`agent ${r.short_title} ${r.id}`} onSelect={go(`/runs/${r.id}`)}>
              {r.short_title}
            </Command.Item>
          ))}
          {queued.map((t) => (
            <Command.Item key={t.id} value={`agent up next ${t.short_title} ${t.id}`} onSelect={go(`/tasks/${t.id}`)}>
              {t.short_title}
              <span className="palette-hint">Up next</span>
            </Command.Item>
          ))}
        </Command.Group>
      )}
      {needs.length > 0 && (
        <Command.Group heading="Inbox">
          {needs.map((i) => (
            <Command.Item key={i.key} value={`inbox ${i.title} ${i.detail} ${i.key}`} onSelect={go(i.href)}>
              {i.title}
              <span className="palette-hint">{i.detail}</span>
            </Command.Item>
          ))}
        </Command.Group>
      )}
      <Command.Group heading="Actions">
        <Command.Item
          value="action new task"
          onSelect={() => {
            close();
            newTask.open();
          }}
        >
          New task…
        </Command.Item>
        <Command.Item
          value="action keyboard shortcuts"
          onSelect={() => {
            close();
            triggerHotkey("?");
          }}
        >
          Keyboard shortcuts
        </Command.Item>
      </Command.Group>
    </Command.List>
  );
}

export function CommandPalette() {
  const [open, setOpen] = useState(false);
  useEffect(
    () => registerHotkey({ keys: "mod+k", label: "Command palette", scope: "global", handler: () => setOpen(true) }),
    [],
  );
  return (
    <Command.Dialog
      open={open}
      onOpenChange={setOpen}
      label="Command palette"
      overlayClassName="palette-overlay"
      contentClassName="palette"
    >
      <div className="palette-input">
        <NamedIcon name="search" size={18} />
        <Command.Input placeholder="Search places, agents and inbox items" aria-label="Search" />
      </div>
      {open && <Items close={() => setOpen(false)} />}
    </Command.Dialog>
  );
}
// end repolish Task 25
