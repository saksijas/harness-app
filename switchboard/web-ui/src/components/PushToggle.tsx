// 086 T8 (spec §5, R40): "Notify this device" in Settings › General. The
// browser is asked for permission only from this button's tap. On iOS
// outside a Home Screen install the button is replaced by what to do first.
// A push says only how many things need you and opens the inbox (R37).
import { useEffect, useState } from "react";
import {
  currentSubscription,
  pushSupport,
  subscribeDevice,
  unsubscribeDevice,
  usePushConfig,
} from "../api/push";
import { ErrorNotice } from "./Notice";
import { Badge, Button } from "./ui";

type DeviceState = { kind: "checking" } | { kind: "off" } | { kind: "on"; sub: PushSubscription };

export function PushToggle() {
  const config = usePushConfig();
  const support = pushSupport();
  const [device, setDevice] = useState<DeviceState>({ kind: "checking" });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    if (support !== "supported" || !config.data) return;
    let live = true;
    currentSubscription()
      .then((sub) => live && setDevice(sub ? { kind: "on", sub } : { kind: "off" }))
      .catch(() => live && setDevice({ kind: "off" }));
    return () => {
      live = false;
    };
  }, [support, config.data]);

  if (config.isPending) return null;
  if (config.isError) return <ErrorNotice error={config.error} tone="info" onRetry={() => void config.refetch()} />;
  if (!config.data) {
    return <p className="muted small">Web push is not set up in the config file.</p>;
  }
  if (support === "ios-install") {
    return (
      <div className="push-toggle">
        <p>Add Switchboard to your Home Screen first.</p>
        <p className="muted small">Then open it from the Home Screen and come back here to turn on notifications.</p>
      </div>
    );
  }
  if (support === "unsupported") {
    return <p className="muted small">This browser cannot show notifications.</p>;
  }

  const key = config.data.vapid_public_key;
  const run = async (action: () => Promise<DeviceState>) => {
    setBusy(true);
    setError(null);
    try {
      setDevice(await action());
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="push-toggle">
      {device.kind === "on" ? (
        <>
          <p className="push-toggle-state">
            <Badge tone="success">On</Badge> This device is notified when something needs you.
          </p>
          <Button
            loading={busy}
            onClick={() => {
              const sub = device.sub;
              void run(async () => {
                await unsubscribeDevice(sub);
                return { kind: "off" };
              });
            }}
          >
            Stop notifying this device
          </Button>
        </>
      ) : (
        <>
          <Button
            loading={busy || device.kind === "checking"}
            onClick={() => void run(async () => ({ kind: "on", sub: await subscribeDevice(key) }))}
          >
            Notify this device
          </Button>
          <p className="muted small">A notification says only how many things need you, and opens the inbox.</p>
        </>
      )}
      {error !== null && <ErrorNotice error={error} />}
    </div>
  );
}
