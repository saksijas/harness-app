// @vitest-environment node
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { expect, test } from "vitest";

// Agent output, tool inputs and chat text are untrusted. React escapes text;
// nothing may bypass that by writing HTML.
test("no source file writes raw HTML", () => {
  const root = new URL(".", import.meta.url).pathname;
  const files = readdirSync(root, { recursive: true, encoding: "utf8" }).filter(
    (f) => /\.(ts|tsx)$/.test(f) && !f.endsWith(".test.ts") && !f.endsWith(".test.tsx"),
  );
  expect(files.length).toBeGreaterThan(10);
  for (const file of files) {
    const source = readFileSync(join(root, file), "utf8");
    for (const sink of ["dangerouslySetInnerHTML", "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"]) {
      expect(source.includes(sink), `${file} uses ${sink}`).toBe(false);
    }
  }
});
