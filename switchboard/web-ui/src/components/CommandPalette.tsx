// repolish Task 25: the ⌘K palette (spec §15.1, R14).
//
// P2e Task 8 (U13): it also finds work (task titles, PR numbers, run titles
// from the Home and Tasks queries) and does two things: start a task, and
// stop watching a PR (031 Task 14: approving a plan at Deliver's gate went
// with Deliver). It never stops a run, pauses or grants anything: those stay
// on their own pages. Titles are untrusted text, so every one is rendered as
// a React text child.
import { useQueryClient } from "@tanstack/react-query";
import { Command } from "cmdk";
import { useEffect, useState } from "react";
import { useNavigate } from "react-router";
import { keys, prWatchKeys, useHome, useInboxItems, useOverview, usePrWatchAction, useTaskList } from "../api/queries";
import type { Task } from "../api/types";
import { triggerHotkey } from "../lib/hotkeys";
import { stopWatchWithUndo } from "../lib/stopWatch"; // P2e Task 10 fix round 2
import { SETTINGS_PAGES } from "../pages/settings/SettingsLayout";
import { NamedIcon } from "./icons";
import { Kbd } from "./Kbd";
import { useNewTask } from "./NewTaskSheet";

// nav reorganize: the places, then the tabs inside Runs (Settings pages follow)
// 086 T4: Inbox and Runs are the tabs' words (R29)
const PLACES = [
  { to: "/", label: "Inbox", keys: "g h" }, // 086 T4
  { to: "/?view=activity", label: "Activity", keys: "g f" },
  { to: "/agents", label: "Runs", keys: "g a" }, // 086 T4
  { to: "/tasks", label: "Tasks", keys: "g t" },
  { to: "/workspace", label: "Sessions", keys: "" },
  { to: "/worktrees", label: "Worktrees", keys: "g w" },
  { to: "/issues", label: "Issues", keys: "g i" },
  { to: "/chat", label: "Chat", keys: "g c" },
  { to: "/jam", label: "Jam", keys: "g j" },
  { to: "/settings", label: "Settings", keys: "g s" },
];

const titleOf = (t: Pick<Task, "short_title" | "title">) => t.short_title || t.title;

/** Everything the Home and Tasks queries know, once each: tasks, and live-or-not PR watches. */
function useWork() {
  const home = useHome().data;
  const list = useTaskList().data;
  const tasks = new Map<string, Task>();
  const prs = new Map<string, { id: string; number: number; slug: string; state: string; task: Task }>();
  const add = (task: Task, pr?: { id: string; number: number; slug: string; state: string } | null) => {
    if (!tasks.has(task.id)) tasks.set(task.id, task);
    if (pr && !prs.has(pr.id)) prs.set(pr.id, { ...pr, task });
  };
  for (const t of home?.moving ?? []) add(t);
  for (const t of home?.needs_you_tasks ?? []) add(t);
  for (const r of home?.ready ?? []) add(r.task, r.pr);
  for (const r of list?.rows ?? []) add(r.task, r.pr);
  const all = [...tasks.values()];
  return { tasks: all, prs: [...prs.values()] };
}

/** The list is its own component so it mounts per open and reads fresh data. */
function Items({ close }: { close: () => void }) {
  const navigate = useNavigate();
  const newTask = useNewTask();
  const overview = useOverview();
  const inbox = useInboxItems();
  const client = useQueryClient();
  const work = useWork();
  const watch = usePrWatchAction();
  // Every open refetches: a run that ended must not be listed.
  useEffect(() => {
    void client.invalidateQueries({ queryKey: keys.overview });
    void client.invalidateQueries({ queryKey: keys.inbox });
    void client.invalidateQueries({ queryKey: keys.home });
    void client.invalidateQueries({ queryKey: keys.boards }); // Pair Task 17
    void client.invalidateQueries({ queryKey: keys.taskList });
  }, [client]);

  const go = (to: string) => () => {
    close();
    void navigate(to);
  };
  const stopWatching = (pr: { id: string; number: number; slug: string }) => {
    close();
    const name = `${pr.slug}#${pr.number}`;
    stopWatchWithUndo({
      name,
      id: pr.id,
      send: () => watch.mutateAsync({ id: pr.id, verb: "stop" }),
      afterKeepalive: () => {
        for (const queryKey of [prWatchKeys.all, keys.tasks, keys.home, keys.taskList, keys.boards]) // Pair Task 17
          void client.invalidateQueries({ queryKey });
      },
      reset: () => {},
    });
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
            {p.keys && <Kbd keys={p.keys} />}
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
      {work.tasks.length > 0 && (
        <Command.Group heading="Tasks">
          {work.tasks.map((t) => (
            <Command.Item key={t.id} value={`task ${titleOf(t)} ${t.id}`} onSelect={go(`/tasks/${t.id}`)}>
              {titleOf(t)}
            </Command.Item>
          ))}
        </Command.Group>
      )}
      {work.prs.length > 0 && (
        <Command.Group heading="Pull requests">
          {work.prs.map((p) => (
            <Command.Item
              key={p.id}
              value={`pr #${p.number} ${p.number} ${p.slug} ${titleOf(p.task)}`}
              onSelect={go(`/tasks/${p.task.id}`)}
            >
              PR #{p.number}
              <span className="palette-hint">{titleOf(p.task)}</span>
            </Command.Item>
          ))}
        </Command.Group>
      )}
      <Command.Group heading="Actions">
        <Command.Item
          value="action new delivery"
          onSelect={() => {
            close();
            newTask.open({ mode: "deliver" });
          }}
        >
          New delivery
        </Command.Item>
        {work.prs
          .filter((p) => p.state !== "stopped")
          .map((p) => (
            <Command.Item key={p.id} value={`action stop watching #${p.number} ${p.number} ${p.slug}`} onSelect={() => stopWatching(p)}>
              Stop watching #{p.number}
              <span className="palette-hint">{p.slug}</span>
            </Command.Item>
          ))}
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
          <Kbd keys="?" />
        </Command.Item>
      </Command.Group>
    </Command.List>
  );
}

// 083 T8 fix round 1: the shell owns ⌘K and the open state (Search works before this chunk loads)
export function CommandPalette({ open, onOpenChange: setOpen }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const [search, setSearch] = useState("");
  useEffect(() => {
    if (!open) setSearch("");
  }, [open]);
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
        <Command.Input
          placeholder="Search tasks, PRs, places and actions"
          aria-label="Search"
          value={search}
          onValueChange={setSearch}
        />
      </div>
      {open && <Items close={() => setOpen(false)} />}
    </Command.Dialog>
  );
}
// end repolish Task 25
