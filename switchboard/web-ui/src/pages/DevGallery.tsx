// 083 T3: /_dev/gallery, every shared primitive in every state, for a human (and
// T8's screenshots) to look at. Not linked from the navigation; the route is
// in the build so it also works under `vite preview`.
import { Fragment } from "react";
import { DecisionCard } from "../components/DecisionCard";
import { StatusPill } from "../components/StatusPill";
import { Badge, Board, Button, EmptyState, Row, StaleBanner, StatCard, Stepper, Tile, type ButtonVariant, type Step, type Tone } from "../components/ui";
import { pillOf, type Status } from "../lib/status";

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
