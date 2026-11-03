// 048 Task 6 (spec 2026-11-03-048-050 §3.6; plan P6): the Agents view's
// composer, two modes.
// - Ask (the default): a side question, answered in its own session (POST
//   /agents/{id}/ask); the agent is not interrupted.
// - Steer: today's SessionComposer (POST /runs/{id}/send), only when the
//   agent can be steered (a live or idle run whose task is open), with a
//   confirm before each send.
import { useState, type KeyboardEvent } from "react";
import { type AgentDetail, useAsk } from "../../api/agents";
import type { TreeSession } from "../../api/types";
import { ErrorNotice } from "../Notice";
import { SessionComposer } from "../workspace/SessionComposer";

const coarse = () => typeof window.matchMedia === "function" && window.matchMedia("(pointer: coarse)").matches;

/** The Workspace session shape SessionComposer reads, from an agent row. */
export function sessionOf(agent: AgentDetail): TreeSession {
  return {
    run_id: agent.run_id ?? agent.id,
    agent_id: null,
    role: agent.role,
    runtime: "claude",
    state: agent.state,
    quiet_minutes: null,
    age_seconds: 0,
    last_line: agent.last_line,
    permission_mode: "asks",
  };
}

export function AgentComposer({ agent }: { agent: AgentDetail }) {
  const [mode, setMode] = useState<"ask" | "steer">("ask");
  const [text, setText] = useState("");
  const ask = useAsk(agent.id);
  const steering = mode === "steer" && agent.can_steer;

  const submit = () => {
    const q = text.trim();
    if (!q || ask.isPending) return;
    ask.mutate(q, { onSuccess: () => setText("") });
  };
  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing || coarse()) return;
    e.preventDefault();
    submit();
  };

  return (
    <div className="agent-composer">
      {agent.can_steer && (
        <div className="agent-modes" role="group" aria-label="Composer mode">
          <button type="button" aria-pressed={!steering} onClick={() => setMode("ask")}>
            Ask
          </button>
          <button type="button" aria-pressed={steering} onClick={() => setMode("steer")}>
            Steer
          </button>
        </div>
      )}
      {steering ? (
        <>
          <p className="small agent-mode-note">Changes what the agent does.</p>
          <SessionComposer session={sessionOf(agent)} taskId={agent.task_id} label="the agent" confirmSend />
        </>
      ) : (
        <div className="ws-composer agent-ask">
          <p className="small muted agent-mode-note">The agent is not interrupted.</p>
          {ask.error && <ErrorNotice error={ask.error} />}
          <div className="ws-compose-row">
            <span className="term-prompt" aria-hidden="true">
              ❯
            </span>
            <textarea
              rows={1}
              aria-label="Ask about this agent"
              placeholder="What are you doing and why?"
              value={text}
              maxLength={4000}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={onKeyDown}
            />
            <button type="button" className="primary ws-send" disabled={text.trim() === "" || ask.isPending} onClick={submit}>
              Ask
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
