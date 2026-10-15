// P2e Task 8 (U13): a key hint inside a menu item or a toast. It is hidden from
// screen readers, so an item's name stays its words ("Go to Tasks"), and CSS
// hides it on touch screens, which have no keys. `keys` is a hotkey spec ("g t", "mod+k", "?").
import { keyChips } from "../lib/hotkeys";

export function Kbd({ keys }: { keys: string }) {
  return (
    <span className="kbd-hint" aria-hidden="true">
      {keyChips(keys).map((chip, i) => (
        <kbd key={i}>{chip}</kbd>
      ))}
    </span>
  );
}
