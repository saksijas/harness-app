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

test("no window.confirm", () => {
  expect(offending(/window\.confirm|\bconfirm\(\s*["'`]/)).toEqual([]);
});

test("no bare Loading… paragraph", () => {
  expect(offending(/>\s*Loading[^<]*<|"Loading…"/)).toEqual([]);
});

test("no bare error.message render", () => {
  expect(offending(/\.error\.message|\{\s*error\.message\s*\}/)).toEqual([]);
});
