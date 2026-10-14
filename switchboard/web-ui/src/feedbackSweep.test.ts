// @vitest-environment node
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { expect, test } from "vitest";

// P2e Task 2: the feedback sweep stays done. Pages and components say "loading",
// "failed" and "are you sure" through Skeleton, Notice and ConfirmDialog only.
function sources(dir: string): [string, string][] {
  const out: [string, string][] = [];
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) out.push(...sources(path));
    else if (/\.tsx?$/.test(name) && !/\.test\./.test(name)) out.push([path, readFileSync(path, "utf8")]);
  }
  return out;
}
const files = [
  ...sources(new URL("./pages", import.meta.url).pathname),
  ...sources(new URL("./components", import.meta.url).pathname),
].filter(([path]) => !path.endsWith("Notice.tsx"));

function offending(re: RegExp): string[] {
  return files.filter(([, text]) => re.test(text)).map(([path]) => path.replace(/.*\/src\//, ""));
}

test("no window.confirm, and confirm( only through useConfirm", () => {
  expect(offending(/window\.confirm/)).toEqual([]);
  const users = files
    .filter(([path]) => !path.endsWith("ConfirmDialog.tsx"))
    .filter(([, text]) => /\bconfirm\(/.test(text) && !/useConfirm/.test(text))
    .map(([path]) => path);
  expect(users).toEqual([]);
});

test("no bare Loading… paragraph", () => {
  expect(offending(/>\s*Loading[^<]*<|"Loading…"/)).toEqual([]);
});

// Every `x.message` in render code goes through plainError / ErrorNotice. Allowed, with the reason
// (the event kind "run.message" is not an error text and is ignored):
const MESSAGE_OK: Record<string, string> = {
  // (none today: add "path": "reason" only for a message that is not an error text)
};

test("no bare .message in pages, components or lib", () => {
  const all = [
    ...sources(new URL("./pages", import.meta.url).pathname),
    ...sources(new URL("./components", import.meta.url).pathname),
    ...sources(new URL("./lib", import.meta.url).pathname),
  ].filter(([path]) => !/(Notice|plainError)\.tsx?$/.test(path));
  const bad = all
    .filter(([, text]) => /\b\w+\??\.message\b/.test(text.replace(/["'`]run\.message["'`]/g, "")))
    .map(([path]) => path.replace(/.*\/src\//, ""))
    .filter((path) => !(path in MESSAGE_OK));
  expect(bad).toEqual([]);
});
