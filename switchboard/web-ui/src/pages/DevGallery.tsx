// 083 T3: /_dev/gallery, every shared primitive in every state, for a human (and
// T8's screenshots) to look at. Not linked from the navigation; the route is
// in the build so it also works under `vite preview`.
import { Fragment, useRef, useState } from "react"; // 086 T9: useRef, useState
import { DecisionCard } from "../components/DecisionCard";
import { StatusPill } from "../components/StatusPill";
import { Badge, Board, Button, EmptyState, Row, SpendBar, StaleBanner, StatCard, Stepper, Tile, type ButtonVariant, type Step, type Tone } from "../components/ui"; // 086 T9: SpendBar
import { pillOf, type Status } from "../lib/status";
// 086 T9: the 086 set, at /_dev/gallery?set=086 only (the 083 baselines keep the default set)
import { useSearchParams } from "react-router";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { approvalKeys } from "../api/approvals";
import { notifyKeys, type NotifyHealth } from "../api/notify";
import { keys } from "../api/queries";
import type { ApprovalCardData, Question } from "../api/types";
import { DiffView } from "../components/DiffView";
import { NotifyBanner } from "../components/NotifyBanner";
import { PermissionPrompt } from "../components/PermissionPrompt";
import { PlanGateBar } from "../components/PlanGateBar";
import { parseUnified } from "../lib/diff";
// end 086 T9

const TONES: Tone[] = ["neutral", "working", "attention", "success", "danger", "info"];
const VARIANTS: ButtonVariant[] = ["primary", "secondary", "ghost", "danger"];
const STATUSES: Status[] = ["up_next", "starting", "working", "waiting", "needs_you", "stuck", "ready", "done", "quiet", "failed", "draft", "cancelled"];
const STEPS: Step[] = [
  { key: "plan", label: "Plan", state: "done" },
  { key: "approve", label: "Approve", state: "done" },
  { key: "build", label: "Build", state: "current" },
  { key: "check", label: "Check", state: "todo" },
  { key: "review", label: "Review", state: "todo" },
  { key: "pr", label: "PR", state: "todo" },
];
const BLOCKED: Step[] = STEPS.map((s) => (s.key === "build" ? { ...s, state: "blocked" as const } : s));
const noop = () => {};

export function DevGallery() {
  const [params] = useSearchParams(); // 086 T9
  if (params.get("set") === "086") return <Gallery086 />; // 086 T9
  return (
    <div className="gallery" data-testid="gallery">
      <h1>Gallery</h1>

      <section aria-labelledby="g-badge">
        <h2 id="g-badge">Badge</h2>
        <div className="g-row">
          {TONES.map((t) => (
            <Badge key={t} tone={t}>{t}</Badge>
          ))}
        </div>
      </section>

      <section aria-labelledby="g-stat">
        <h2 id="g-stat">StatCard in a Board (1 column on a phone, 4 on desktop)</h2>
        <Board>
          <StatCard label="Needs you" value={3} hint="2 questions, 1 plan" tone="attention" to="/?view=needs" />
          <StatCard label="Working" value={5} tone="working" hint="across 2 repos" onClick={noop} />
          <StatCard label="Waiting" value={12} />
          <StatCard label="Spent today" value="$4.20" hint="of $20" />
          <StatCard label="Shipped" value={9} tone="success" />
          <StatCard label="Failed" value={1} tone="danger" icon="x" />
          <StatCard label="Info" value="v1.2" tone="info" />
        </Board>
        <p className="g-note">Board min=2, then min=4</p>
        <Board min={2}>
          <StatCard label="One" value={1} />
          <StatCard label="Two" value={2} tone="working" />
        </Board>
        <Board min={4}>
          <StatCard label="A" value={1} />
          <StatCard label="B" value={2} />
          <StatCard label="C" value={3} />
          <StatCard label="D" value={4} />
        </Board>
      </section>

      <section aria-labelledby="g-tile">
        <h2 id="g-tile">Tile: div, link, button, every tone</h2>
        <Board min={2}>
          {TONES.map((t) => (
            <Tile key={t} tone={t}>{t} (plain div)</Tile>
          ))}
          <Tile to="/settings">A link tile</Tile>
          <Tile onClick={noop} tone="working">A button tile</Tile>
        </Board>
      </section>

      <section aria-labelledby="g-button">
        <h2 id="g-button">Button</h2>
        {VARIANTS.map((v) => (
          <div className="g-row" key={v}>
            <Button variant={v}>{v}</Button>
            <Button variant={v} disabled>{v} disabled</Button>
            <Button variant={v} loading>{v} loading</Button>
          </div>
        ))}
        <p className="g-note">Existing bare controls</p>
        <div className="g-row">
          <button type="button">Plain</button>
          <button type="button" className="primary">Primary</button>
          <button type="button" className="danger">Danger</button>
          <button type="button" disabled>Disabled</button>
        </div>
      </section>

      <section aria-labelledby="g-input">
        <h2 id="g-input">Inputs</h2>
        <label>Text<input defaultValue="a value" /></label>
        <label>Empty<input placeholder="placeholder" /></label>
        <label>Disabled<input disabled defaultValue="disabled" /></label>
        <label>Select<select defaultValue="b"><option value="a">A</option><option value="b">B</option></select></label>
        <label>Textarea<textarea defaultValue="several words" /></label>
        <label className="option"><input type="checkbox" defaultChecked /> Checkbox</label>
      </section>

      <section aria-labelledby="g-row">
        <h2 id="g-row">Row</h2>
        <div>
          <Row status={<Badge tone="attention">Needs you</Badge>} title="Approve the plan for fix-login" meta="app · 4 min ago" to="/tasks" />
          <Row status={<Badge tone="working">Working</Badge>} title="Build: add retry to uploads" meta="app · running cargo test · 41s" onClick={noop} />
          <Row status={<Badge tone="success">Done</Badge>} title="A row with an action" meta="app · merged" action={<Button variant="secondary">Open</Button>} />
          <Row title="A row with only a title" />
          <Row status={<Badge tone="danger">Failed</Badge>} title="A very long title that has to be cut off at the edge of the row rather than wrap onto a second line" meta="a very long meta line that is also cut off at the right edge of the row" to="/tasks" />
        </div>
      </section>

      <section aria-labelledby="g-step">
        <h2 id="g-step">Stepper</h2>
        <Stepper steps={STEPS} label="Delivery progress" />
        <Stepper steps={BLOCKED} label="Delivery progress, blocked" />
      </section>

      <section aria-labelledby="g-empty">
        <h2 id="g-empty">EmptyState and StaleBanner</h2>
        <EmptyState title="Nothing needs you" body="Tasks that wait on you show up here." action={<Button variant="primary">New task</Button>} />
        <EmptyState size="page" title="Could not load tasks" body="The request failed. Your input is kept." action={<Button>Retry</Button>} />
        <StaleBanner />
      </section>

      <section aria-labelledby="g-card">
        <h2 id="g-card">.card, StatusPill, DecisionCard</h2>
        <div className="card">A plain .card with some text in it.</div>
        <div className="g-row">
          {STATUSES.map((s) => (
            <Fragment key={s}>
              <StatusPill status={pillOf(s)} />
            </Fragment>
          ))}
        </div>
        <DecisionCard
          kind="question"
          avatar={{ role: "build", status: "needs_you" }}
          title="Builder has a question"
          body="Which branch should the fix target?"
          choices={[
            { label: "main", onChoose: noop, tone: "primary" },
            { label: "release", onChoose: noop },
            { label: "Skip", onChoose: noop, tone: "danger" },
          ]}
        />
        <DecisionCard
          kind="grant"
          avatar={{ role: "build", status: "done" }}
          title="Builder wants to run a command"
          choices={[{ label: "Allow", onChoose: noop }]}
          resolved={{ text: "You allowed this", at: "2026-11-11T09:41:00Z" }}
        />
      </section>
    </div>
  );
}

/* 086 T9: the 086 states. The data is seeded into the query cache, so the
   page needs no daemon (and the 086 Playwright spec answers /api with {}). */
const AT = "2026-11-10T11:58:00Z";
const planQuestion = (id: string): Question => ({
  id, run_id: null, kind: "approval", status: "pending", answer: null, answered_by: null, answered_via: null, answered_at: null,
  created_at: AT, mockups: [], auto_answer_eligible: false,
  body: { compose: "plan", actions: ["approve", "comment", "stop"] },
});
const permQuestion = (id: string, command: string): Question => ({
  id, run_id: "r_g", kind: "permission", status: "pending", answer: null, answered_by: null, answered_via: null, answered_at: null,
  created_at: AT, mockups: [], auto_answer_eligible: false,
  body: { tool: "Bash", input: { command }, title: "Builder wants to run a command" },
});
const card = (id: string, over: Partial<ApprovalCardData>): ApprovalCardData => ({
  question_id: id, run_id: "r_g", task_id: "t_g", task_title: "Search filters", role: "build", role_label: "Builder", repo: "app",
  runtime: "claude", kind: "command", kind_label: "runs a command", tool: "Bash", heading: "Builder wants to run a command",
  description: "Push the branch so the PR updates.", lines: ["$ git push origin sb/t_g"], status: "pending", outcome: "pending",
  outcome_line: "", created_at: AT, answered_at: null,
  offer: { label: "Always allow running commands for Builder on app", kinds: ["command", "bash_write"] },
  group: '["command","build","app","claude",["command","bash_write"]]', note: "", grant_id: null, destructive: false, ...over,
});
const FAILING: NotifyHealth = {
  status: "fail",
  checks: [
    { id: "configured", status: "ok", words: "Telegram is on", since: null },
    { id: "sending", status: "fail", words: "Telegram sends are failing (network)", since: AT },
  ],
  last_test: null,
  job_last_run: AT,
};
const DIFF_TEXT = [
  "@@ -1,6 +1,7 @@",
  " import { useQuery } from \"@tanstack/react-query\";",
  "-export const PAGE = 20;",
  "+export const PAGE = 50;",
  "+export const MAX_FILTERS = 8;",
  " ",
  "-export function filters(q: string) { return q.split(\" \"); }",
  "+export function filters(q: string) { return q.split(/\\s+/).filter(Boolean).slice(0, MAX_FILTERS); } // a long line scrolls inside the diff, never the page",
  " export default filters;",
].join("\n");

function seed086(client: QueryClient): true {
  client.setQueryData(keys.question("q_g_plan"), planQuestion("q_g_plan"));
  client.setQueryData(keys.question("q_g_plan_read"), planQuestion("q_g_plan_read"));
  client.setQueryData(approvalKeys.card("q_g_perm"), card("q_g_perm", {}));
  client.setQueryData(approvalKeys.card("q_g_open"), card("q_g_open", {}));
  client.setQueryData(
    approvalKeys.card("q_g_rm"),
    card("q_g_rm", { lines: ["$ rm -rf build/"], description: "Clean the old build.", destructive: true }),
  );
  client.setQueryData(notifyKeys.health, FAILING);
  return true;
}

function Prompt({ id, command }: { id: string; command: string }) {
  const [note, setNote] = useState("");
  return (
    <PermissionPrompt
      question={permQuestion(id, command)}
      fallback={<p>{command}</p>}
      pending
      busy={false}
      note={note}
      onNote={setNote}
      onDecide={noop}
    />
  );
}

const usd = (n: number) => `$${n.toFixed(2)}`;

function Gallery086() {
  const client = useQueryClient();
  useState(() => seed086(client)); // once, before the children read the cache
  const unread = useRef<HTMLDivElement>(null); // a sentinel that is never on screen
  const none = useRef<HTMLDivElement>(null); // never mounted: nothing to watch, armed
  const diff = parseUnified(DIFF_TEXT);
  return (
    <div className="gallery" data-testid="gallery">
      <h1>Gallery: 086</h1>

      <section aria-labelledby="g-plan">
        <h2 id="g-plan">PlanGateBar</h2>
        <p className="g-note">Before the end of the plan was on screen</p>
        <div className="g-frame">
          <div ref={unread} className="g-hidden" />
          <PlanGateBar taskId="t_g" questionId="q_g_plan_read" end={unread} />
        </div>
        <p className="g-note">Armed</p>
        <div className="g-frame">
          <PlanGateBar taskId="t_g" questionId="q_g_plan" end={none} />
        </div>
      </section>

      <section aria-labelledby="g-perm">
        <h2 id="g-perm">PermissionPrompt</h2>
        <p className="g-note">Closed</p>
        <div className="card">
          <Prompt id="q_g_perm" command="git push origin sb/t_g" />
        </div>
        <p className="g-note">Opened (More options)</p>
        <div className="card" data-testid="g-perm-open">
          <Prompt id="q_g_open" command="git push origin sb/t_g" />
        </div>
        <p className="g-note">Destructive: Allow once is danger, no More options</p>
        <div className="card">
          <Prompt id="q_g_rm" command="rm -rf build/" />
        </div>
      </section>

      <section aria-labelledby="g-diff">
        <h2 id="g-diff">DiffView</h2>
        <p className="g-note">Unified</p>
        <DiffView diff={diff} mode="unified" label="Diff of src/filters.ts, unified" />
        <p className="g-note">Split</p>
        <DiffView diff={diff} mode="split" label="Diff of src/filters.ts, split" />
      </section>

      <section aria-labelledby="g-spend">
        <h2 id="g-spend">SpendBar</h2>
        <SpendBar label="Today" used={0} cap={10} format={usd} />
        <SpendBar label="Today" used={5} cap={10} format={usd} />
        <SpendBar label="This week" used={42.5} cap={50} format={usd} />
        <SpendBar label="This week" used={60} cap={50} format={usd} />
        <SpendBar label="Today" used={3.2} cap={0} format={usd} />
        <SpendBar label="Cost" used={1.25} cap={5} format={usd} incomplete />
      </section>

      <section aria-labelledby="g-notify">
        <h2 id="g-notify">NotifyBanner (fail)</h2>
        <p className="g-note">The shell shows it at the top of this page; here it is in place.</p>
        <NotifyBanner />
      </section>
    </div>
  );
}
/* end 086 T9 */
