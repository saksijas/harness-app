// @vitest-environment node
import { execFileSync, spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

// 083 T2: docs/tokens.md is generated from tokens.css and never edited by hand.
// Ways it can fail, written first:
// 1. tokens.css changed and the doc was not regenerated (stale);
// 2. the generator drops a token (a nested @media block, a value with parens,
//    a custom property after a comment);
// 3. the generator invents a token from a comment or a non-custom property;
// 4. the doc is edited by hand (same as 1: it no longer equals the output);
// 5. `--check` exits 0 on a stale or missing doc.
const root = new URL("../", import.meta.url).pathname;
const script = `${root}scripts/tokens-doc.mjs`;
const read = (p: string) => readFileSync(`${root}${p}`, "utf8");
const gen = (css: string) => execFileSync("node", [script, "--stdin"], { input: css, encoding: "utf8" });

describe("docs/tokens.md", () => {
  it("equals what the generator makes from the current tokens.css (not stale, not hand-edited)", () => {
    expect(read("docs/tokens.md")).toBe(gen(read("src/styles/tokens.css")));
  });

  it("lists every custom property declared in tokens.css", () => {
    const css = read("src/styles/tokens.css").replace(/\/\*[\s\S]*?\*\//g, "");
    const names = new Set([...css.matchAll(/(--[\w-]+)\s*:/g)].map((m) => m[1]));
    const doc = read("docs/tokens.md");
    const missing = [...names].filter((n) => !doc.includes(`\`${n}\``));
    expect(missing).toEqual([]);
  });

  it("--check passes on the committed doc", () => {
    const r = spawnSync("node", [script, "--check"], { cwd: root, encoding: "utf8" });
    expect(r.status, r.stderr).toBe(0);
  });
});

describe("generator", () => {
  it("keeps nested at-rules, values with parens and tokens after comments; ignores comments and plain properties", () => {
    const md = gen(`
      /* --ghost: #000000; */
      :root { color: red; --a: #111111; /* note */ --b: color-mix(in srgb, var(--a) 14%, transparent); }
      @media (min-width: 1024px) { :root { --c: 4px; } }
      @media (prefers-color-scheme: light) { :root:not([data-theme="dark"]) { --a: #ffffff } }
    `);
    expect(md).toContain("## `:root`");
    expect(md).toContain("| `--a` | `#111111` |");
    expect(md).toContain("| `--b` | `color-mix(in srgb, var(--a) 14%, transparent)` |");
    expect(md).toContain("## `@media (min-width: 1024px) > :root`");
    expect(md).toContain("| `--c` | `4px` |");
    expect(md).toContain('## `@media (prefers-color-scheme: light) > :root:not([data-theme="dark"])`');
    expect(md).toContain("| `--a` | `#ffffff` |");
    expect(md).not.toContain("--ghost");
    expect(md).not.toContain("color: red");
  });

  it("an empty stylesheet gives a header and no tables", () => {
    const md = gen("");
    expect(md).toContain("# Tokens");
    expect(md).not.toContain("| Token |");
  });

  it("--check exits 1 when the doc differs from the generator", () => {
    const r = spawnSync("node", [script, "--check"], {
      cwd: root,
      encoding: "utf8",
      env: { ...process.env, TOKENS_DOC_OUT: "/nonexistent/tokens.md" },
    });
    expect(r.status).toBe(1);
    expect(r.stderr).toContain("pnpm tokens:doc");
  });
});
