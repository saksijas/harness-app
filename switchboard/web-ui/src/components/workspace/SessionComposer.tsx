// workspace Task 7 (spec §3, §4, §5): message the session's agent, stop its
// turn, end the session, and take over or hand back its composed task.
//
// - Send queues the message (POST /runs/{id}/send; a composed agent's run
//   goes through the compose agent path on the server). One send at a time:
//   a double tap or a second Enter while one is in flight sends nothing.
//   A failed send keeps the text. "Interrupt and send" (a button, or a long
//   press on Send on a phone) stops the turn first.
// - Enter sends with a keyboard; on a touch screen Enter is a new line.
// - Stop (interrupt the turn, the session stays), End session (/stop) and
//   Take over ask first; Hand back does not (it gives control back), and
//   shows only for the operator's own take-over (the orchestrator's pause is
//   its own to lift).
// - Take over shows only for a composed task (GET /tasks/{id}/control).
// - The box grows to six lines; on a phone the bar sits above the keyboard
//   (visualViewport) and the home indicator (safe-area inset).
// Not chat/Composer: attachments and New task belong to the orchestrator
// chat, not to a run.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { api, unwrap } from "../../api/client";
import { keys } from "../../api/queries";
import type { TreeSession } from "../../api/types";
import { useConfirm } from "../ConfirmDialog";
import { ErrorNotice } from "../Notice";
import { RowMenu } from "../RowMenu";

const LONG_PRESS_MS = 500;
const LIVE = new Set<TreeSession["state"]>(["running", "quiet", "waiting"]);

const coarse = () =>
  typeof window.matchMedia === "function" && window.matchMedia("(pointer: coarse)").matches;

/** The keyboard's height over the layout viewport, as a CSS variable on the
 * composer (0 with no on-screen keyboard). */
function useKeyboardInset(el: React.RefObject<HTMLElement | null>) {
  useEffect(() => {
    const vv = window.visualViewport;
    if (!vv) return;
    const on = () => {
      const inset = Math.max(0, window.innerHeight - vv.height - vv.offsetTop);
      el.current?.style.setProperty("--kb-inset", `${inset}px`);
    };
    on();
    vv.addEventListener("resize", on);
    vv.addEventListener("scroll", on);
    return () => {
      vv.removeEventListener("resize", on);
      vv.removeEventListener("scroll", on);
    };
  }, [el]);
}

export function SessionComposer({
  session,
  taskId,
  label,
  confirmSend = false,
}: {
  session: TreeSession;
  /** The session's task (its worktree's), for Take over; null: none. */
  taskId: string | null;
  /** "the builder": the box reads "Message the builder". */
  label: string;
  /** 048 Task 6 (plan P6): ask before a send (the Agents view's Steer). */
  confirmSend?: boolean;
}) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [text, setText] = useState("");
  const bar = useRef<HTMLDivElement>(null);
  const box = useRef<HTMLTextAreaElement>(null);
  const inFlight = useRef(false);
  const press = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pressed = useRef(false);
  useKeyboardInset(bar);
  const runId = session.run_id;
  const path = { params: { path: { run_id: runId } } };

  useLayoutEffect(() => {
    const el = box.current;
    if (!el || !el.scrollHeight) return;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight}px`;
  }, [text]);

  const refresh = () => {
    void client.invalidateQueries({ queryKey: keys.workspaceTree });
    if (taskId) void client.invalidateQueries({ queryKey: keys.control(taskId) });
  };

  const control = useQuery({
    queryKey: keys.control(taskId ?? ""),
    queryFn: () => unwrap(api.GET("/api/tasks/{task_id}/control", { params: { path: { task_id: taskId! } } })),
    enabled: taskId !== null,
  });

  const send = useMutation({
    mutationFn: (v: { text: string; mode: "queue" | "interrupt" }) =>
      unwrap(api.POST("/api/runs/{run_id}/send", { ...path, body: v })),
    onSuccess: () => setText(""),
    onSettled: () => {
      inFlight.current = false;
      refresh();
    },
  });
  const stop = useMutation({
    mutationFn: (end: boolean) =>
      end ? unwrap(api.POST("/api/runs/{run_id}/stop", path)) : unwrap(api.POST("/api/runs/{run_id}/interrupt", path)),
    onSettled: refresh,
  });
  const take = useMutation({
    mutationFn: (over: boolean) => {
      const p = { params: { path: { task_id: taskId! } } };
      return over
        ? unwrap(api.POST("/api/tasks/{task_id}/take-over", p))
        : unwrap(api.POST("/api/tasks/{task_id}/hand-back", p));
    },
    onSettled: refresh,
  });

  const submit = async (mode: "queue" | "interrupt") => {
    const body = text.trim();
    if (!body || inFlight.current) return;
    inFlight.current = true;
    // 048 Task 6 (plan P6): steering changes what the agent does; ask first
    if (confirmSend) {
      const ok = await confirm({
        title: "Steer this agent?",
        consequence: "Your message goes into the agent's own session and changes what it does next.",
        confirmLabel: "Send",
      });
      if (!ok) {
        inFlight.current = false;
        return;
      }
    }
    send.reset();
    send.mutate({ text, mode });
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing || coarse()) return;
    e.preventDefault();
    void submit("queue");
  };

  const askStop = async () => {
    const ok = await confirm({
      title: "Stop this turn?",
      consequence: "The agent stops what it is doing now. Its session stays open: you can send it a message.",
      confirmLabel: "Stop the turn",
    });
    if (ok) stop.mutate(false);
  };
  const askEnd = async () => {
    const ok = await confirm({
      title: "End this session?",
      consequence: "The agent's run ends for good. Its worktree and what it changed stay.",
      confirmLabel: "End session",
    });
    if (ok) stop.mutate(true);
  };
  const askTakeOver = async () => {
    const ok = await confirm({
      title: "Take over this task?",
      consequence:
        "Its agents stop their turns and wait, and nothing new starts until you hand back. You drive them from here.",
      confirmLabel: "Take over",
    });
    if (ok) take.mutate(true);
  };

  if (session.state === "ended")
    return (
      <div className="ws-composer" ref={bar}>
        <p className="muted">This session has ended.</p>
      </div>
    );

  const ctl = control.data;
  const empty = text.trim() === "";
  const error = send.error ?? stop.error ?? take.error;
  // 083 T6: Retry repeats what failed; the draft stays in the box until a send succeeds
  const retry =
    send.error && send.variables ? () => send.mutate(send.variables!)
    : stop.error && stop.variables !== undefined ? () => stop.mutate(stop.variables!)
    : take.error && take.variables !== undefined ? () => take.mutate(take.variables!)
    : undefined;
  return (
    <div className="ws-composer" ref={bar}>
      {ctl?.paused && (
        <p className="ws-paused small" role="status">
          {ctl.by === "operator"
            ? "You have taken over this task. Its agents wait for you."
            : "The orchestrator paused this task. Its agents wait."}
        </p>
      )}
      {error && <ErrorNotice error={error} onRetry={retry /* 083 T6 */} />}
      <div className="ws-compose-row">
        {/* 048 Task 8: the terminal look's prompt glyph */}
        <span className="term-prompt" aria-hidden="true">
          ❯
        </span>
        <textarea
          ref={box}
          rows={1}
          aria-label={`Message ${label}`}
          placeholder={`Message ${label}…`}
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={onKeyDown}
        />
        <button
          type="button"
          className="primary ws-send"
          disabled={empty || send.isPending}
          onClick={() => {
            if (pressed.current) {
              pressed.current = false; // the long press sent it
              return;
            }
            void submit("queue");
          }}
          onPointerDown={(e) => {
            if (e.pointerType !== "touch") return;
            pressed.current = false;
            press.current = setTimeout(() => {
              pressed.current = true;
              void submit("interrupt");
            }, LONG_PRESS_MS);
          }}
          onPointerUp={() => press.current && clearTimeout(press.current)}
          onPointerLeave={() => press.current && clearTimeout(press.current)}
        >
          Send
        </button>
      </div>
      <div className="ws-compose-actions">
        <button type="button" disabled={empty || send.isPending} onClick={() => void submit("interrupt")}>
          Interrupt and send
        </button>
        {LIVE.has(session.state) && (
          <button type="button" onClick={() => void askStop()} disabled={stop.isPending}>
            Stop
          </button>
        )}
        {ctl?.can_take_over && !ctl.paused && (
          <button type="button" onClick={() => void askTakeOver()} disabled={take.isPending || ctl.publishing}>
            Take over
          </button>
        )}
        {/* review fix: only the operator's own take-over is theirs to hand back */}
        {ctl?.paused && ctl.by === "operator" && ctl.task_id && (
          <button type="button" onClick={() => take.mutate(false)} disabled={take.isPending}>
            Hand back
          </button>
        )}
        <RowMenu label="More session actions" items={[{ label: "End session", onSelect: () => void askEnd() }]} />
      </div>
      {dialog}
    </div>
  );
}
