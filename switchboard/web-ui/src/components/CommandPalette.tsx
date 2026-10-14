// repolish Task 25: the ⌘K palette (spec §15.1, R14).
//
// P2e Task 8 (U13): it also finds work (task titles, PR numbers, run titles
// from the Home and Tasks queries) and does three things: start a delivery,
// approve a plan waiting at its gate, and stop watching a PR. It never stops
// a run, pauses or grants anything: those stay on their own pages. Titles are
// untrusted text, so every one is rendered as a React text child.
import { useQueryClient } from "@tanstack/react-query";
import { Command } from "cmdk";
import { useEffect, useState } from "react";
import { useNavigate } from "react-router";
import { toast } from "sonner";
import { api, unwrap } from "../api/client";
import { keys, useHome, useInboxItems, useOverview, usePrWatchAction, useTaskList } from "../api/queries";
import type { Task } from "../api/types";
import { registerHotkey, triggerHotkey } from "../lib/hotkeys";
import { plainError } from "../lib/plainError";
import { withUndo } from "../lib/undo";
import { SETTINGS_PAGES } from "../pages/settings/SettingsLayout";
import { NamedIcon } from "./icons";
import { Kbd } from "./Kbd";
import { useNewTask } from "./NewTaskSheet";
import { planGateOf } from "./PlanGateActions";
import { postAnswer, refreshAfterAnswer } from "./QuestionCard";

// P2e Task 5: Home · Tasks · Chat (Settings pages follow)
const PLACES = [
  { to: "/", label: "Home", keys: "g h" },
  { to: "/tasks", label: "Tasks", keys: "g t" },
  { to: "/chat", label: "Chat", keys: "g c" },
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
  return {
    tasks: all,
    prs: [...prs.values()],
    gated: all.filter((t) => t.stage?.reason === "plan_gate"),
  };
}

/** The list is its own component so it mounts per open and reads fresh data. */
function Items({ close, page, setPage }: { close: () => void; page: Page; setPage: (page: Page) => void }) {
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
    void client.invalidateQueries({ queryKey: keys.taskList });
  }, [client]);

  const go = (to: string) => () => {
    close();
    void navigate(to);
  };
  // "Approve plan of…" answers the plan gate through the plan-gate call
  // (POST /api/questions/{id}/answer), with the latest plan version.
  const approve = async (task: Task) => {
    close();
    try {
      const detail = await unwrap(api.GET("/api/tasks/{task_id}", { params: { path: { task_id: task.id } } }));
      const gate = planGateOf(detail.delivery);
      if (!gate || !detail.delivery?.latest_plan_id) {
        toast.error("That plan is no longer waiting for you.");
        return;
      }
      try {
        await postAnswer(gate.id, { action: "approve", plan_output_id: detail.delivery.latest_plan_id });
      } finally {
        refreshAfterAnswer(client, gate.id);
        void client.invalidateQueries({ queryKey: keys.task(task.id) });
      }
      toast.success(`Approved the plan of ${titleOf(task)}`, {
        description: (
          <>
            See your tasks: <Kbd keys="g t" />
          </>
        ),
      });
    } catch (error) {
      toast.error(plainError(error));
    }
  };
  const stopWatching = (pr: { id: string; number: number; slug: string }) => {
    close();
    const name = `${pr.slug}#${pr.number}`;
    withUndo(
      `Stopped watching ${name}`,
      () => watch.mutateAsync({ id: pr.id, verb: "stop" }),
      () => watch.mutate({ id: pr.id, verb: "rewatch" }),
    );
  };

  if (page === "approve") {
    return (
      <Command.List>
        <Command.Empty>No plan is waiting for you.</Command.Empty>
        <Command.Group heading="Approve plan of">
          {work.gated.map((t) => (
            <Command.Item key={t.id} value={`approve plan ${titleOf(t)} ${t.id}`} onSelect={() => void approve(t)}>
              {titleOf(t)}
            </Command.Item>
          ))}
        </Command.Group>
        <Command.Group>
          <Command.Item value="back" onSelect={() => setPage("root")}>
            Back
          </Command.Item>
        </Command.Group>
      </Command.List>
    );
  }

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
            <Kbd keys={p.keys} />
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
        {work.gated.length > 0 && (
          <Command.Item value="action approve plan of" onSelect={() => setPage("approve")}>
            Approve plan of…
          </Command.Item>
        )}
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

type Page = "root" | "approve";

export function CommandPalette() {
  const [open, setOpen] = useState(false);
  const [page, setPage] = useState<Page>("root");
  const [search, setSearch] = useState("");
  useEffect(() => {
    if (!open) {
      setPage("root");
      setSearch("");
    }
  }, [open]);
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
        <Command.Input
          placeholder="Search tasks, PRs, places and actions"
          aria-label="Search"
          value={search}
          onValueChange={setSearch}
          onKeyDown={(e) => {
            // Backspace on an empty box leaves a sub-list
            if (e.key === "Backspace" && search === "" && page !== "root") setPage("root");
          }}
        />
      </div>
      {open && <Items close={() => setOpen(false)} page={page} setPage={(p) => { setPage(p); setSearch(""); }} />}
    </Command.Dialog>
  );
}
// end repolish Task 25
