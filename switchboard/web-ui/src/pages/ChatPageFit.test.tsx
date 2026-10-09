// Flaky m4 "chat does not scroll the page" (scrollHeight - innerHeight = 76).
// Root cause: on phones the crew row (100 px) sits above the chat in
// .chat-page, but .chat is a fixed calc(100dvh - 96px - 24px) that ignores
// its siblings. Whenever the overview has agents (a timing race with the
// check), the page grows by the row. jsdom has no layout, so this pins the
// stylesheet contract: on phones .chat-page owns the height and the chat fills
// what the crew row leaves.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { expect, test } from "vitest";

const css = readFileSync(resolve(process.cwd(), "src/styles.css"), "utf8");
const rule = (selector: string): string => {
  const at = css.indexOf(`${selector} {`);
  if (at < 0) return "";
  return css.slice(at, css.indexOf("}", at));
};

test("phone: .chat-page has a fixed height so the crew row cannot grow the page", () => {
  expect(rule('.chat-page[data-wide="false"]')).toMatch(/height:\s*calc\(100dvh/);
});

test("phone: the chat fills what the crew row leaves instead of a fixed height", () => {
  const chat = rule('.chat-page[data-wide="false"] .chat');
  expect(chat).toMatch(/height:\s*auto/);
  expect(chat).toMatch(/min-height:\s*0/);
});
