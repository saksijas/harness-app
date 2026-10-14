// P2e Task 9: what `/settings` itself shows under the layout: General on
// desktop; on a phone the layout shows the grouped list instead.
import { useIsDesktop } from "../../components/AppShell";
import { General } from "./General";

export function SettingsHome() {
  return useIsDesktop() ? <General /> : null;
}
