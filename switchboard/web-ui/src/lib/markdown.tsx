import type { ReactNode } from "react";
import { Link } from "react-router"; // workspace Task 6: file links keep the app's base path
import { fileHref, findFileRefs } from "./fileLinks";

/** A text-only Markdown renderer for agent, operator and plan text
 * (untrusted). Every node is a React element with text children: no HTML
 * sink (src/security.test.ts), raw HTML stays visible text, and only
 * `https://` links become anchors (rel="noreferrer noopener"). Supported:
 * ATX headings, paragraphs, `-`/`*`/`+` and `1.` lists, fenced code, inline
 * code, `*em*`/`_em_`, `**strong**`/`__strong__` and `[text](https://...)`.
 * Anything it does not understand is shown as the text it is.
 *
 * workspace Task 4 (spec 2026-10-28-workspace-ui §4) adds GFM tables (with
 * alignment), blockquotes (MAX_QUOTE deep), `---` rules, lists two levels
 * deep, task lists `- [ ]` / `- [x]`, box diagrams (a paragraph with
 * box-drawing characters, or ASCII `+--+` with `|`, kept whitespace for
 * whitespace in a `<pre class="md-diagram">`), and, with `fileLinks`, links
 * from `path:line` references to the worktree's file view (lib/fileLinks).
 *
 * `headings`: "page" (default) renders `#` as h3 and down, under the page's
 * own headings; "real" (the transcript) keeps the outline one level down
 * (`#` is h2, `##` h3). */
export function Markdown({
  text,
  headings = "page",
  fileLinks,
}: {
  text: string;
  headings?: "page" | "real";
  fileLinks?: { task: string };
}) {
  const ctx: Ctx = { headings, task: fileLinks?.task ?? null };
  return <div className="markdown">{render(parseMarkdown(text), ctx)}</div>;
}

type Align = "left" | "right" | "center" | null;

export interface ListItem {
  text: string;
  task: boolean | null; // a task list item: done or not; null: a plain item
  children: ListItem[];
  childrenOrdered: boolean;
}

export type Block =
  | { kind: "heading"; level: number; text: string }
  | { kind: "para"; lines: string[] }
  | { kind: "list"; ordered: boolean; items: ListItem[] }
  | { kind: "code"; lines: string[] }
  | { kind: "table"; align: Align[]; head: string[]; rows: string[][] }
  | { kind: "quote"; blocks: Block[] }
  | { kind: "rule" }
  | { kind: "diagram"; lines: string[] };

interface Ctx {
  headings: "page" | "real";
  task: string | null;
}

const MAX_QUOTE = 3; // deeper `>` stays text: no unbounded recursion
const HEADING = /^(#{1,6})\s+(.*?)\s*#*\s*$/;
const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
const FENCE = /^\s*(```|~~~)/;
const RULE = /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/;
const QUOTE = /^\s{0,3}>\s?(.*)$/;
const TABLE_SEP = /^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/;
const TASK = /^\[([ xX])\]\s+(.*)$/;
const BOX = /[─│┌┐└┘├┤┬┴┼╭╮╯╰═║]/;
const ASCII_EDGE = /\+[-=]{2,}|[-=]{2,}\+/;

export function parseMarkdown(text: string): Block[] {
  return parseLines(text.replace(/\r\n?/g, "\n").split("\n"), 0);
}

function indentOf(spaces: string): number {
  return spaces.replace(/\t/g, "    ").length;
}

function isTableStart(lines: string[], i: number): boolean {
  const head = lines[i] ?? "";
  const sep = lines[i + 1] ?? "";
  return (
    head.includes("|") &&
    sep.includes("|") &&
    TABLE_SEP.test(sep) &&
    splitRow(head).length === splitRow(sep).length
  );
}

/** A row's cells: outer pipes dropped, `\|` and pipes inside backticks kept. */
function splitRow(line: string): string[] {
  let row = line.trim();
  if (row.startsWith("|")) row = row.slice(1);
  if (row.endsWith("|") && !row.endsWith("\\|")) row = row.slice(0, -1);
  const cells: string[] = [];
  let cell = "";
  let code = false;
  for (let k = 0; k < row.length; k++) {
    const ch = row[k]!;
    if (ch === "\\" && row[k + 1] === "|") {
      cell += "|";
      k += 1;
    } else if (ch === "`") {
      code = !code;
      cell += ch;
    } else if (ch === "|" && !code) {
      cells.push(cell.trim());
      cell = "";
    } else {
      cell += ch;
    }
  }
  cells.push(cell.trim());
  return cells;
}

function alignOf(cell: string): Align {
  const left = cell.startsWith(":");
  const right = cell.endsWith(":");
  return left && right ? "center" : right ? "right" : left ? "left" : null;
}

function isDiagram(lines: string[]): boolean {
  if (lines.some((l) => BOX.test(l))) return true;
  return lines.some((l) => ASCII_EDGE.test(l)) && lines.some((l) => l.includes("|"));
}

function startsBlock(lines: string[], i: number, depth: number): boolean {
  const l = lines[i] ?? "";
  return (
    !l.trim() ||
    FENCE.test(l) ||
    HEADING.test(l) ||
    RULE.test(l) ||
    ITEM.test(l) ||
    (depth < MAX_QUOTE && QUOTE.test(l)) ||
    isTableStart(lines, i)
  );
}

function item(text: string): ListItem {
  const task = TASK.exec(text);
  return task
    ? { text: task[2] ?? "", task: task[1] !== " ", children: [], childrenOrdered: false }
    : { text, task: null, children: [], childrenOrdered: false };
}

function parseLines(lines: string[], depth: number): Block[] {
  const out: Block[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i] ?? "";
    const fence = FENCE.exec(line);
    if (fence) {
      const marker = fence[1] ?? "```";
      const code: string[] = [];
      i += 1;
      // An unclosed fence runs to the end: nothing is dropped.
      while (i < lines.length && !(lines[i] ?? "").trim().startsWith(marker)) {
        code.push(lines[i] ?? "");
        i += 1;
      }
      i += 1; // the closing fence
      out.push({ kind: "code", lines: code });
      continue;
    }
    if (!line.trim()) {
      i += 1;
      continue;
    }
    const heading = HEADING.exec(line);
    if (heading) {
      out.push({ kind: "heading", level: (heading[1] ?? "#").length, text: heading[2] ?? "" });
      i += 1;
      continue;
    }
    if (RULE.test(line)) {
      out.push({ kind: "rule" });
      i += 1;
      continue;
    }
    if (isTableStart(lines, i)) {
      const head = splitRow(line);
      const align = splitRow(lines[i + 1] ?? "").map(alignOf);
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length && (lines[i] ?? "").includes("|") && (lines[i] ?? "").trim()) {
        const cells = splitRow(lines[i] ?? "").slice(0, head.length);
        while (cells.length < head.length) cells.push("");
        rows.push(cells);
        i += 1;
      }
      out.push({ kind: "table", align, head, rows });
      continue;
    }
    if (depth < MAX_QUOTE && QUOTE.test(line)) {
      const inner: string[] = [];
      while (i < lines.length && QUOTE.test(lines[i] ?? "")) {
        inner.push(QUOTE.exec(lines[i] ?? "")?.[1] ?? "");
        i += 1;
      }
      out.push({ kind: "quote", blocks: parseLines(inner, depth + 1) });
      continue;
    }
    const first = ITEM.exec(line);
    if (first) {
      const base = indentOf(first[1] ?? "");
      const ordered = /\d/.test(first[2] ?? "");
      const items: ListItem[] = [];
      while (i < lines.length) {
        const m = ITEM.exec(lines[i] ?? "");
        if (!m || RULE.test(lines[i] ?? "")) break;
        const nested = indentOf(m[1] ?? "") >= base + 2;
        const isOrdered = /\d/.test(m[2] ?? "");
        const parent = items[items.length - 1];
        if (nested && parent) {
          // two levels: anything deeper is a second-level item too
          if (!parent.children.length) parent.childrenOrdered = isOrdered;
          parent.children.push(item(m[3] ?? ""));
        } else if (isOrdered !== ordered) {
          break; // another kind of list starts
        } else {
          items.push(item(m[3] ?? ""));
        }
        i += 1;
      }
      out.push({ kind: "list", ordered, items });
      continue;
    }
    const para: string[] = [line];
    i += 1;
    while (i < lines.length && !startsBlock(lines, i, depth)) {
      para.push(lines[i] ?? "");
      i += 1;
    }
    out.push(isDiagram(para) ? { kind: "diagram", lines: para } : { kind: "para", lines: para });
  }
  return out;
}

function render(blocks: Block[], ctx: Ctx): ReactNode[] {
  return blocks.map((b, n) => {
    switch (b.kind) {
      case "heading": {
        // 053: "real" moves every level down one (under the page's h1), so
        // `#` and `##` stay two levels, not both h2
        const level = Math.min(6, b.level + (ctx.headings === "real" ? 1 : 2));
        const Tag = `h${level}` as "h2" | "h3" | "h4" | "h5" | "h6";
        return <Tag key={n}>{inline(b.text, ctx)}</Tag>;
      }
      case "list":
        return list(b.ordered, b.items, ctx, n);
      case "code":
        return (
          <pre key={n}>
            <code>{b.lines.join("\n")}</code>
          </pre>
        );
      case "diagram":
        return (
          // 053: a block that scrolls sideways takes focus, so a keyboard can
          // scroll it (axe scrollable-region-focusable)
          <pre key={n} className="md-diagram" tabIndex={0} role="region" aria-label="Diagram">
            {b.lines.join("\n")}
          </pre>
        );
      case "rule":
        return <hr key={n} />;
      case "quote":
        return <blockquote key={n}>{render(b.blocks, ctx)}</blockquote>;
      case "table":
        return (
          <div key={n} className="md-table" tabIndex={0} role="region" aria-label="Table">
            <table>
              <thead>
                <tr>
                  {b.head.map((cell, k) => (
                    <th key={k} style={b.align[k] ? { textAlign: b.align[k]! } : undefined}>
                      {inline(cell, ctx)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {b.rows.map((row, r) => (
                  <tr key={r}>
                    {row.map((cell, k) => (
                      <td key={k} style={b.align[k] ? { textAlign: b.align[k]! } : undefined}>
                        {inline(cell, ctx)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
      case "para":
        return (
          <p key={n}>
            {b.lines.map((l, k) => (
              <span key={k}>
                {k > 0 && <br />}
                {inline(l, ctx)}
              </span>
            ))}
          </p>
        );
    }
  });
}

function list(ordered: boolean, items: ListItem[], ctx: Ctx, key: number): ReactNode {
  const lis = items.map((it, k) => (
    <li key={k} className={it.task !== null ? "md-task" : undefined}>
      {it.task !== null && (
        <input type="checkbox" checked={it.task} disabled readOnly aria-label={it.task ? "Done" : "Not done"} />
      )}
      {inline(it.text, ctx)}
      {it.children.length > 0 && list(it.childrenOrdered, it.children, ctx, 0)}
    </li>
  ));
  return ordered ? <ol key={key}>{lis}</ol> : <ul key={key}>{lis}</ul>;
}

// Inline spans, longest-first: code, strong, em, links. Unmatched markers
// stay as text.
// An underscore only opens or closes emphasis at a word edge, so
// snake_case_words and remote_plugin stay plain text.
const INLINE =
  /(`[^`]+`)|(\*\*[^*]+\*\*|(?<![\p{L}\p{N}_])__[^_]+__(?![\p{L}\p{N}_]))|(\*[^*\s][^*]*\*|(?<![\p{L}\p{N}_])_[^_\s][^_]*_(?![\p{L}\p{N}_]))|(\[[^\]]+\]\([^)\s]+\))/gu;
const LINK = /^\[([^\]]+)\]\(([^)\s]+)\)$/;

function inline(text: string, ctx: Ctx): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  let n = 0;
  for (const m of text.matchAll(INLINE)) {
    const at = m.index ?? 0;
    if (at > last) out.push(...plain(text.slice(last, at), ctx, `t${n++}`));
    const token = m[0];
    if (m[1]) {
      const code = token.slice(1, -1);
      const ref = ctx.task !== null ? findFileRefs(code) : [];
      const whole = ref.length === 1 && ref[0]!.start === 0 && ref[0]!.end === code.length;
      out.push(
        whole ? (
          <Link key={n++} to={fileHref(ctx.task!, ref[0]!)}>
            <code>{code}</code>
          </Link>
        ) : (
          <code key={n++}>{code}</code>
        ),
      );
    } else if (m[2]) out.push(<strong key={n++}>{inline(token.slice(2, -2), ctx)}</strong>);
    else if (m[3]) out.push(<em key={n++}>{inline(token.slice(1, -1), ctx)}</em>);
    else {
      const link = LINK.exec(token);
      const href = link?.[2] ?? "";
      if (link && /^https:\/\/[^\s]+$/i.test(href)) {
        out.push(
          <a key={n++} href={href} rel="noreferrer noopener" target="_blank">
            {link[1]}
          </a>,
        );
      } else {
        out.push(token); // javascript:, data:, relative: shown as written
      }
    }
    last = at + token.length;
  }
  if (last < text.length) out.push(...plain(text.slice(last), ctx, `t${n}`));
  return out;
}

/** Plain text, with its file references as links when there is a worktree. */
function plain(text: string, ctx: Ctx, key: string): ReactNode[] {
  if (ctx.task === null) return [text];
  const refs = findFileRefs(text);
  if (!refs.length) return [text];
  const out: ReactNode[] = [];
  let last = 0;
  refs.forEach((ref, k) => {
    if (ref.start > last) out.push(text.slice(last, ref.start));
    out.push(
      <Link key={`${key}-${k}`} to={fileHref(ctx.task!, ref)}>
        {text.slice(ref.start, ref.end)}
      </Link>,
    );
    last = ref.end;
  });
  if (last < text.length) out.push(text.slice(last));
  return out;
}
