// 088 T18 (spec §7): the Crew desk's Loops tab. Your crew's host controls
// (Pause my crew, Stop my crew now behind a confirm, Resume), then your
// loops: role, state (an icon and a word), the context bar against crew's
// ceiling, the tick's next step, the account, and Start on a held or stopped
// loop. Rows under five loops, a table from five (DESIGN §5). A loop is never
// steered: its name opens the read-only detail.
import { Link } from "react-router";
import { toast } from "sonner";
import {
  loopState,
  roleWord,
  tokensText,
  useCrewHost,
  useCrewHostControl,
  useCrewLoops,
  useStartLoop,
  type CrewHostAction,
  type CrewLoop,
} from "../../api/crewDesk";
import { useConfirm } from "../ConfirmDialog";
import { ErrorNotice } from "../Notice";
import { ListSkeleton } from "../Skeleton";
import { Badge, Button, EmptyState, Row, SpendBar } from "../ui";

const TABLE_AT = 5;

const HOST_WORD = { running: "Running", paused: "Paused", stopped: "Stopped" } as const;
const HOST_TONE = { running: "working", paused: "neutral", stopped: "neutral" } as const;
const HOST_DONE: Record<CrewHostAction, string> = {
  pause: "Your crew is paused.",
  stop: "Your crew is stopped.",
  resume: "Your crew is running.",
};

function CrewHostControls() {
  const host = useCrewHost();
  const control = useCrewHostControl();
  const { confirm, dialog } = useConfirm();
  const state = host.data?.state;
  const act = (action: CrewHostAction) => control.mutate(action, { onSuccess: () => toast.success(HOST_DONE[action]) });
  const stopNow = async () => {
    const ok = await confirm({
      title: "Stop your crew now?",
      consequence: "Each of your loops stops now and stays off until you start it.",
      confirmLabel: "Stop my crew now",
    });
    if (ok) act("stop");
  };
  if (host.isError) return <ErrorNotice error={host.error} title="Could not load your crew's state" onRetry={() => void host.refetch()} />;
  if (!state) return null;
  return (
    <section className="crew-host" aria-label="Your crew">
      <p className="crew-host-state">
        Your crew <Badge tone={HOST_TONE[state]}>{HOST_WORD[state]}</Badge>
      </p>
      <div className="crew-host-actions">
        {state === "running" ? (
          <Button loading={control.isPending && control.variables === "pause"} disabled={control.isPending} onClick={() => act("pause")}>
            Pause my crew
          </Button>
        ) : (
          <Button variant="primary" loading={control.isPending && control.variables === "resume"} disabled={control.isPending} onClick={() => act("resume")}>
            Resume
          </Button>
        )}
        {state !== "stopped" && (
          <Button
            variant="danger"
            loading={control.isPending && control.variables === "stop"}
            disabled={control.isPending}
            onClick={() => void stopNow()}
          >
            Stop my crew now
          </Button>
        )}
      </div>
      {state !== "running" && (
        <p className="muted small crew-host-note">Resume runs the tick again. Loops you stopped stay off until you start them.</p>
      )}
      {control.isError && <ErrorNotice error={control.error} title="Could not change your crew" />}
      {dialog}
    </section>
  );
}

function ContextBar({ loop }: { loop: CrewLoop }) {
  if (loop.context_tokens === null || loop.context_tokens === undefined) return <span className="muted">-</span>;
  return <SpendBar label="Context" used={loop.context_tokens} cap={loop.ceiling} format={tokensText} />;
}

function accountText(loop: CrewLoop): string {
  if (!loop.account) return "-";
  return loop.account_usage_pct === null || loop.account_usage_pct === undefined
    ? loop.account
    : `${loop.account} · ${loop.account_usage_pct}% used`;
}

function StateCell({ loop }: { loop: CrewLoop }) {
  const s = loopState(loop);
  const why = s.word === "Parked" ? loop.park_condition : s.word === "Stopped" ? loop.code : null;
  return (
    <span className="crew-loop-state">
      <Badge tone={s.tone}>{s.word}</Badge>
      {why && <span className="muted small">{why}</span>}
    </span>
  );
}

export function CrewLoops() {
  const loops = useCrewLoops();
  const start = useStartLoop();
  const startLoop = (name: string) => start.mutate(name, { onSuccess: () => toast.success(`Starting ${name}.`) });
  const startButton = (l: CrewLoop) =>
    l.startable ? (
      <Button aria-label={`Start ${l.name}`} loading={start.isPending && start.variables === l.name} disabled={start.isPending} onClick={() => startLoop(l.name)}>
        Start
      </Button>
    ) : null;
  const to = (l: CrewLoop) => `/crew/loops/${encodeURIComponent(l.name)}`;

  let body;
  if (loops.isPending) body = <ListSkeleton label="Loading your loops" />;
  else if (loops.isError && !loops.data)
    body = <ErrorNotice error={loops.error} title="Could not load your loops." onRetry={() => void loops.refetch()} />;
  else {
    const rows = loops.data ?? [];
    if (rows.length === 0)
      body = (
        <EmptyState
          size="page"
          title="No loops"
          body="Your loops show here once crew_platform.loops names them in the config."
        />
      );
    else if (rows.length < TABLE_AT)
      body = (
        <ul className="crew-loop-rows" aria-label="Your loops">
          {rows.map((l) => (
            <li key={l.name}>
              <Row
                status={<StateCell loop={l} />}
                title={l.name}
                to={to(l)}
                meta={[roleWord(l.role), l.next_step, accountText(l)].filter(Boolean).join(" · ")}
                action={startButton(l) ?? undefined}
              />
              <div className="crew-loop-context">
                <ContextBar loop={l} />
              </div>
            </li>
          ))}
        </ul>
      );
    else
      body = (
        // explicit roles: on a phone the rows are cards (the accounts table's rule)
        <table role="table" className="accounts crew-loops-table" aria-label="Your loops">
          <thead role="rowgroup">
            <tr role="row">
              {["Loop", "State", "Context", "Next step", "Account", "Actions"].map((h) => (
                <th role="columnheader" key={h}>
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody role="rowgroup">
            {rows.map((l) => (
              <tr role="row" key={l.name}>
                <td role="cell" data-label="Loop">
                  <Link to={to(l)}>{l.name}</Link>
                  <span className="muted small"> · {roleWord(l.role)}</span>
                </td>
                <td role="cell" data-label="State">
                  <StateCell loop={l} />
                </td>
                <td role="cell" data-label="Context" className="crew-loop-context">
                  <ContextBar loop={l} />
                </td>
                <td role="cell" data-label="Next step" className="crew-loop-step">
                  {l.next_step ?? <span className="muted">-</span>}
                </td>
                <td role="cell" data-label="Account" className="nowrap crew-num">
                  {accountText(l)}
                </td>
                <td role="cell" data-label="Actions">
                  {startButton(l) ?? <span className="muted">-</span>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      );
  }
  return (
    <div className="crew-loops">
      <CrewHostControls />
      {loops.isError && loops.data && <ErrorNotice error={loops.error} title="Could not load your loops." onRetry={() => void loops.refetch()} />}
      {start.isError && <ErrorNotice error={start.error} title="Could not start the loop" />}
      {body}
    </div>
  );
}
