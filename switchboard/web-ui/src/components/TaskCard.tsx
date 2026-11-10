// Pair Task 16: the shared task card (Look). One per task: its state as a dot
// and a word, its title, the Deliver step and cycle, a two-line preview of what
// it last said (plain text, never Markdown or HTML), "repo · branch · age",
// ONE primary action and the rest in a "⋯" menu, its helper agents folded
// behind "<n> agents", and an unread dot. Needs you and Done are tinted; the
// rest are not. The task page wears it as its header; the board lists them.
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useId } from "react";
import { Link, useNavigate } from "react-router";
import { api, unwrap } from "../api/client";
import { keys } from "../api/queries";
import type { Card, CardAction } from "../api/types";
import { cardMeta, dotWord, stateWord, stepLine, waitingLine } from "../lib/cards"; // Pair Task 11: waitingLine
import type { Tone } from "../lib/status";
import { useConfirm } from "./ConfirmDialog";
import { toast } from "sonner"; // Pair Task 17
import { until } from "../lib/format"; // Pair Task 17
import { plainError } from "../lib/plainError"; // Pair Task 17
import { ErrorNotice } from "./Notice";
import { isHttpsUrl } from "./PrLink";
import { RowMenu, type MenuItem } from "./RowMenu";

export type CardActionKind = CardAction["action"];
/** A page's own handler for an action (the task page approves the plan it
 * shows, and starts its draft the way its kind starts). */
export type CardHandlers = Partial<Record<CardActionKind, () => void>>;

const SNOOZE_MS = 60 * 60 * 1000;

/** The state as a dot: never colour alone (`role="img"` and its word). */
export function StateDot({ dot, label }: { dot: Tone; label: string }) {
  return <span className={`state-dot dot-${dot}`} role="img" aria-label={label} />;
}

export function UnreadDot() {
  return <span className="unread-dot" role="img" aria-label="Unread" />;
}

const internal = (href: string | null | undefined): href is string =>
  !!href && href.startsWith("/") && !href.startsWith("//");

function roleWord(role: string): string {
  return `${role.charAt(0).toUpperCase()}${role.slice(1)} helper`;
}

export function TaskCard({
  card,
  variant,
  selected = false,
  onOpen,
  handlers = {},
}: {
  card: Card;
  variant: "board" | "header";
  selected?: boolean;
  onOpen?: () => void;
  handlers?: CardHandlers;
}) {
  const titleId = useId();
  const client = useQueryClient();
  const navigate = useNavigate();
  const { confirm, dialog } = useConfirm();
  const refresh = () => {
    // Pair Task 17: keys.boards
    for (const key of [keys.card(card.task_id), keys.home, keys.taskList, keys.inbox, keys.boards])
      void client.invalidateQueries({ queryKey: key });
  };
  const act = useMutation({
    mutationFn: async (a: CardAction) => {
      const key = a.item_key ?? "";
      if (a.action === "snooze")
        return unwrap(
          api.POST("/api/inbox/items/{key}/snooze", {
            params: { path: { key } },
            body: { until: new Date(Date.now() + SNOOZE_MS).toISOString() },
          }),
        );
      if (a.action === "clear")
        return unwrap(api.POST("/api/inbox/items/{key}/clear", { params: { path: { key } } }));
      // gate: a helper's proposal (item "proposal:<helper id>") is dismissed
      // by the same call as P2c's decision card and Telegram's button
      if (a.action === "dismiss" && key.startsWith("proposal:"))
        return unwrap(
          api.POST("/api/helpers/{helper_id}/dismiss", { params: { path: { helper_id: key.slice(key.indexOf(":") + 1) } } }),
        );
      // Orchestrator push_branch: the agent/CI push question (item
      // "push_ci:<ask id>"), answered by the same calls as Telegram's buttons
      if ((a.action === "allow_push" || a.action === "deny_push") && key.startsWith("push_ci:")) {
        const ask_id = key.slice(key.indexOf(":") + 1);
        const path = { params: { path: { ask_id } } };
        return unwrap(
          a.action === "allow_push"
            ? api.POST("/api/ci-gate/{ask_id}/allow", path)
            : api.POST("/api/ci-gate/{ask_id}/deny", path),
        );
      }
      // end Orchestrator push_branch
      const run = /^\/runs\/([A-Za-z0-9_]+)$/.exec(a.href ?? "")?.[1];
      if (a.action === "stop" && run)
        return unwrap(api.POST("/api/runs/{run_id}/stop", { params: { path: { run_id: run } } }));
      return undefined;
    },
    onSettled: refresh,
    // Pair Task 17: a snooze or clear from the board's ⋯ says so, with Undo
    // (the Inbox's restore), as the Inbox's rows did
    onSuccess: (out, a) => {
      // Orchestrator push_branch: what Core did with the answer
      if ((a.action === "allow_push" || a.action === "deny_push") && out && typeof out === "object" && "detail" in out) {
        toast(String(out.detail));
        return;
      }
      // end Orchestrator push_branch
      if (a.action === "stop") toast("Stop sent"); // 075 Task 3: a Stop says it worked
      const key = a.item_key;
      if (!key || (a.action !== "snooze" && a.action !== "clear")) return;
      // a failed Undo says so (the item stays snoozed or cleared)
      const undo = () =>
        void unwrap(api.POST("/api/inbox/items/{key}/restore", { params: { path: { key } } }))
          .catch((error: unknown) => {
            toast.error(`Could not undo: ${plainError(error)}`);
          })
          .finally(refresh);
      const text =
        a.action === "snooze" && out && typeof out === "object" && "until" in out
          ? `Snoozed until ${until(new Date(String(out.until)))}`
          : "Cleared";
      toast(text, { action: { label: "Undo", onClick: undo } });
    },
    // end Pair Task 17
  });

  // 069 Task 4: Reopen a review finding Core's loop guard declined
  const reopen = useMutation({
    mutationFn: (declineId: string) =>
      unwrap(
        api.POST("/api/tasks/{task_id}/review-declines/{decline_id}/reopen", {
          params: { path: { task_id: card.task_id, decline_id: declineId } },
        }),
      ),
    onSuccess: (out) => void toast(out.detail),
    onError: (error: unknown) => void toast.error(`Could not reopen: ${plainError(error)}`),
    onSettled: refresh,
  });
  // end 069 Task 4

  const run = (a: CardAction) => {
    const own = handlers[a.action];
    if (own) return own();
    if (a.action === "stop") {
      void confirm({
        title: "Stop this agent?",
        consequence: "Its run stops now. The task stays, and you can start it again.",
        confirmLabel: "Stop",
      }).then((ok) => ok && act.mutate(a));
      return;
    }
    if (a.action === "snooze" || a.action === "clear") return act.mutate(a);
    // Orchestrator push_branch: a push of agent or CI files is asked first
    if (a.action === "allow_push") {
      void confirm({
        title: "Push these agent or CI files?",
        consequence: "Switchboard pushes exactly this commit to GitHub now.",
        confirmLabel: "Allow push",
      }).then((ok) => ok && act.mutate(a));
      return;
    }
    if (a.action === "deny_push") return act.mutate(a);
    // end Orchestrator push_branch
    // gate: P2c Task 7's words; it cannot be undone, so it asks first
    if (a.action === "dismiss") {
      void confirm({
        title: "Dismiss this proposal?",
        consequence: "The draft task is cancelled and cannot be started afterwards.",
        confirmLabel: "Dismiss",
      }).then((ok) => ok && act.mutate(a));
      return;
    }
    if (a.action === "open_pr" && a.href && isHttpsUrl(a.href)) {
      window.open(a.href, "_blank", "noopener,noreferrer");
      return;
    }
    if (internal(a.href)) void navigate(a.href);
  };

  // The header heads the page it would open: no Open, no "Open task".
  const opens = (a: CardAction) => a.action === "open" || a.action === "open_task";
  const showPrimary = !(variant === "header" && opens(card.primary));
  const menu: MenuItem[] = card.menu
    .filter((a) => !(variant === "header" && opens(a)))
    .map((a) => ({ label: a.label, onSelect: () => run(a), disabled: act.isPending }));
  const tint = card.state === "needs_you" ? "attention" : card.state === "done" ? "success" : undefined;
  const n = card.children.length;
  const waiting = waitingLine(card); // Pair Task 11 fix round 1

  return (
    <article
      className={`task-card task-card-${variant}`}
      data-tint={tint}
      data-state={card.state}
      data-selected={selected || undefined}
      aria-labelledby={titleId}
    >
      <div className="card-head">
        <StateDot dot={card.dot} label={stateWord(card)} />
        <h2 id={titleId} className="card-title">
          {variant === "board" ? (
            <Link to={`/tasks/${card.task_id}`} onClick={onOpen}>
              {card.title}
            </Link>
          ) : (
            card.title
          )}
        </h2>
        {card.unread && <UnreadDot />}
      </div>
      {card.step && <p className="card-step small">{stepLine(card.step)}</p>}
      {/* Pair Task 11 fix round 1: a quiet limit wait, not "running" */}
      {waiting && <p className="card-waiting small">{waiting}</p>}
      {/* 068 Task 5: why a composed task waits; its evidence (Core's words,
          text nodes) behind "Why stuck" */}
      {card.why && (
        <div className="card-why small" data-kind={card.why.kind}>
          <span className="card-why-label">{card.why.label}</span>
          <details className="card-why-detail">
            <summary>Why stuck</summary>
            <ul>
              {card.why.evidence.map((line, i) => (
                <li key={i}>{line}</li>
              ))}
            </ul>
          </details>
        </div>
      )}
      {/* end 068 Task 5 */}
      {/* 069 Task 4: findings Core's loop guard declined (the reviewer's text,
          as text nodes), each with Reopen */}
      {card.declines && card.declines.length > 0 && (
        <details className="card-declines small">
          <summary>{`${card.declines.length} declined review finding(s)`}</summary>
          <ul>
            {card.declines.map((d) => (
              <li key={d.decline_id}>
                <span className="card-decline-text">
                  {`${d.severity}${d.where ? ` · ${d.where}` : ""} — ${d.text}`}
                </span>{" "}
                <span className="muted">{`(${d.reason})`}</span>{" "}
                <button
                  type="button"
                  className="button-quiet"
                  disabled={reopen.isPending}
                  onClick={() => reopen.mutate(d.decline_id)}
                >
                  Reopen
                </button>
              </li>
            ))}
          </ul>
        </details>
      )}
      {/* end 069 Task 4 */}
      {/* Agent text: a text node, clamped to two lines by CSS. */}
      {card.preview && <p className={`card-preview card-preview-${card.preview_kind}`}>{card.preview}</p>}
      <p className="card-meta small muted">{cardMeta(card)}</p>
      {(showPrimary || menu.length > 0) && (
        <div className="card-actions">
          {showPrimary && <Primary action={card.primary} onRun={() => run(card.primary)} handled={!!handlers[card.primary.action]} busy={act.isPending} />}
          {menu.length > 0 && <RowMenu label={`More actions for ${card.title}`} items={menu} />}
        </div>
      )}
      {act.error && <ErrorNotice error={act.error} />}
      {n > 0 && (
        <details className="card-children">
          <summary>{n === 1 ? "1 agent" : `${n} agents`}</summary>
          <ul>
            {card.children.map((c) => (
              <li key={c.task_id}>
                <StateDot dot={c.dot} label={dotWord(c.dot)} />
                <Link to={`/tasks/${c.task_id}`}>{roleWord(c.role)}</Link>
                {c.preview && <p className="card-preview">{c.preview}</p>}
              </li>
            ))}
          </ul>
        </details>
      )}
      {dialog}
    </article>
  );
}

/** The one primary action: a link where it goes somewhere, a button where it
 * does something here. */
// 075 Task 3: `busy` while the card's call runs (disabled, "Working…").
function Primary({ action, onRun, handled, busy }: { action: CardAction; onRun: () => void; handled: boolean; busy: boolean }) {
  const cls = "button primary button-primary";
  if (!handled && action.action === "open_pr") {
    return action.href && isHttpsUrl(action.href) ? (
      <a className={cls} href={action.href} target="_blank" rel="noreferrer noopener">
        {action.label}
      </a>
    ) : null;
  }
  if (!handled && internal(action.href)) {
    return (
      <Link className={cls} to={action.href}>
        {action.label}
      </Link>
    );
  }
  return (
    <button type="button" className={cls} onClick={onRun} disabled={busy} aria-busy={busy || undefined}>
      {busy ? "Working…" : action.label}
    </button>
  );
}
