/** Display-only helpers for a file path on an approval card. Nothing here
 * changes what is asked or copied: the full path is always available. */

/** "/a/b/file.txt" -> name "file.txt", parent "/a/b/". No slash: all name. */
export function splitPath(path: string): { name: string; parent: string } {
  const at = path.lastIndexOf("/");
  if (at === -1 || at === path.length - 1) return { name: path, parent: "" };
  return { name: path.slice(at + 1), parent: path.slice(0, at + 1) };
}

/** Keep the start and the end of `text`, put "…" in the middle, in at most
 * `max` characters (counted in code points, so emoji and CJK never split). */
export function middleTruncate(text: string, max: number): string {
  const chars = Array.from(text);
  if (chars.length <= max || max < 3) return text;
  const keep = max - 1;
  const head = Math.ceil(keep / 2);
  const tail = keep - head;
  return `${chars.slice(0, head).join("")}…${tail ? chars.slice(-tail).join("") : ""}`;
}

/** The path inside Core's heading ("Agent wants to read /x/y", "... edit",
 * "... write"; a Read with a pattern is "<pattern> in <path>"), or null. */
export function headingPath(heading: string): string | null {
  const m = /^Agent wants to (?:read|edit|write) (.+)$/.exec(heading);
  if (!m) return null;
  const rest = m[1]!;
  const at = rest.lastIndexOf(" in ");
  const path = at === -1 ? rest : rest.slice(at + 4);
  return path.includes("/") ? path : null;
}

// Pair Task 26 fix 4: a file-writing grant is known by its tool, never by
// parsing its path ("app.py" has no "/").
const WRITE_TOOLS = /^(Edit|MultiEdit|Write|NotebookEdit)$/;

/** True for a grant that writes a file: Core's tool name is a writing tool,
 * or Core's heading says it edits or writes (it then carries the diff or
 * the new content). */
export function writesFile(tool: string, heading: string): boolean {
  return WRITE_TOOLS.test(tool) || /^Agent wants to (?:edit|write) /.test(heading);
}

/** The file Core's heading names, slash or not ("app.py"), or null. */
export function headingTarget(heading: string): string | null {
  const m = /^Agent wants to (?:read|edit|write) (.+)$/.exec(heading);
  return m ? m[1]! : null;
}
// end Pair Task 26 fix 4

/** "wants to <verb>": Core's kind (the classifier's), refined by the tool
 * name for a path outside the workspace. Never the agent's own text. */
export function wantsTo(kind: string, tool: string): string {
  const file = /^(Read|Glob|Grep|LS|NotebookRead)$/.test(tool)
    ? "read a file"
    : /^(Edit|MultiEdit|Write|NotebookEdit)$/.test(tool)
      ? "edit a file"
      : null;
  switch (kind) {
    case "read":
      return tool === "Read" ? "read a file" : "read code";
    case "edit":
      return "edit files";
    case "run":
      return "run code";
    case "command":
      return "run a command";
    case "network":
      return "use the network";
    case "outside":
      return file ?? "reach outside its workspace";
    // Connectors Task 5: a write through a subscription connector
    case "connector_write":
      return "write to a connected workspace";
    default:
      return "use a tool";
  }
}
