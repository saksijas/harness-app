import type { ReactNode } from "react";

/** A text-only Markdown renderer for plan text (agent- or operator-written,
 * untrusted). Every node is a React element with text children: no HTML
 * sink (src/security.test.ts), raw HTML stays visible text, and only
 * `https://` links become anchors (rel="noreferrer noopener"). Supported:
 * ATX headings (rendered from h3 down, under the page's own headings),
 * paragraphs, `-`/`*`/`+` and `1.` lists, fenced code, inline code,
 * `*em*`/`_em_`, `**strong**`/`__strong__` and `[text](https://...)`.
 * Anything it does not understand is shown as the text it is. */
export function Markdown({ text }: { text: string }) {
  return <div className="markdown">{blocks(text)}</div>;
}

type Block =
  | { kind: "heading"; level: number; text: string }
  | { kind: "para"; lines: string[] }
  | { kind: "list"; ordered: boolean; items: string[] }
  | { kind: "code"; lines: string[] };

const HEADING = /^(#{1,6})\s+(.*?)\s*#*\s*$/;
const BULLET = /^\s*[-*+]\s+(.*)$/;
const NUMBERED = /^\s*\d{1,9}[.)]\s+(.*)$/;
const FENCE = /^\s*(```|~~~)/;

function parse(text: string): Block[] {
  const out: Block[] = [];
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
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
    const listKind = BULLET.test(line) ? BULLET : NUMBERED.test(line) ? NUMBERED : null;
    if (listKind) {
      const items: string[] = [];
      while (i < lines.length && listKind.test(lines[i] ?? "")) {
        items.push(listKind.exec(lines[i] ?? "")?.[1] ?? "");
        i += 1;
      }
      out.push({ kind: "list", ordered: listKind === NUMBERED, items });
      continue;
    }
    const para: string[] = [];
    while (i < lines.length) {
      const l = lines[i] ?? "";
      if (!l.trim() || FENCE.test(l) || HEADING.test(l) || BULLET.test(l) || NUMBERED.test(l)) break;
      para.push(l);
      i += 1;
    }
    out.push({ kind: "para", lines: para });
  }
  return out;
}

function blocks(text: string): ReactNode[] {
  return parse(text).map((b, n) => {
    switch (b.kind) {
      case "heading": {
        const level = Math.min(6, b.level + 2);
        const Tag = `h${level}` as "h3" | "h4" | "h5" | "h6";
        return <Tag key={n}>{inline(b.text)}</Tag>;
      }
      case "list": {
        const items = b.items.map((item, k) => <li key={k}>{inline(item)}</li>);
        return b.ordered ? <ol key={n}>{items}</ol> : <ul key={n}>{items}</ul>;
      }
      case "code":
        return (
          <pre key={n}>
            <code>{b.lines.join("\n")}</code>
          </pre>
        );
      case "para":
        return (
          <p key={n}>
            {b.lines.map((l, k) => (
              <span key={k}>
                {k > 0 && <br />}
                {inline(l)}
              </span>
            ))}
          </p>
        );
    }
  });
}

// Inline spans, longest-first: code, strong, em, links. Unmatched markers
// stay as text.
// An underscore only opens or closes emphasis at a word edge, so
// snake_case_words and remote_plugin stay plain text.
const INLINE =
  /(`[^`]+`)|(\*\*[^*]+\*\*|(?<![\p{L}\p{N}_])__[^_]+__(?![\p{L}\p{N}_]))|(\*[^*\s][^*]*\*|(?<![\p{L}\p{N}_])_[^_\s][^_]*_(?![\p{L}\p{N}_]))|(\[[^\]]+\]\([^)\s]+\))/gu;
const LINK = /^\[([^\]]+)\]\(([^)\s]+)\)$/;

function inline(text: string): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  let n = 0;
  for (const m of text.matchAll(INLINE)) {
    const at = m.index ?? 0;
    if (at > last) out.push(text.slice(last, at));
    const token = m[0];
    if (m[1]) out.push(<code key={n++}>{token.slice(1, -1)}</code>);
    else if (m[2]) out.push(<strong key={n++}>{inline(token.slice(2, -2))}</strong>);
    else if (m[3]) out.push(<em key={n++}>{inline(token.slice(1, -1))}</em>);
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
  if (last < text.length) out.push(text.slice(last));
  return out;
}
