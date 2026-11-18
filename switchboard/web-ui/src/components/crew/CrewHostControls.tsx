// 088 T18 (spec §7), moved by 089 from the Loops tab to the Supervisor tab:
// your crew's host state and its controls (Pause my crew, Stop my crew now
// behind a confirm, Resume).
import { toast } from "sonner";
import { useCrewHost, useCrewHostControl, type CrewHostAction } from "../../api/crewDesk";
import { useConfirm } from "../ConfirmDialog";
import { ErrorNotice } from "../Notice";
import { Badge, Button } from "../ui";

const HOST_WORD = { running: "Running", paused: "Paused", stopped: "Stopped" } as const;
const HOST_TONE = { running: "working", paused: "neutral", stopped: "neutral" } as const;
const HOST_DONE: Record<CrewHostAction, string> = {
  pause: "Your crew is paused.",
  stop: "Your crew is stopped.",
  resume: "Your crew is running.",
};

export function CrewHostControls() {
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
