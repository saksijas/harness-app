// @vitest-environment node
/*
 * Optimistic send, retry and search over the loaded messages. Failure modes
 * written down first:
 * 1. a sent message shows twice (the local copy and the server's) once the
 *    conversation refetch lands, or never leaves the thread;
 * 2. two sends of the same words ("ok", "ok") collapse into one, or the
 *    second server copy removes both local ones;
 * 3. a failed send loses the text, or Retry resends a different text;
 * 4. a send the server never recorded stays "sending" for ever;
 * 5. search is case-sensitive, matches HTML-looking text as markup, finds
 *    nothing in a long message beyond the first line, or returns messages
 *    that are not loaded;
 * 6. the snippet cuts the match in half.
 */
import { expect, test } from "vitest";
import { type Send, newSend, reconcileSends, retrySend, sendFailed, sendPosted } from "./chatSend";
import { searchEntries } from "./chatSearch";

const server = (id: string, text: string, direction = "user_to_orch") => ({ id, direction, text });

test("a posted message stays until the server's copy arrives, then goes", () => {
  let sends: Send[] = [newSend("s1", "hello", "2026-10-07T10:00:00Z", [])];
  sends = sends.map((s) => sendPosted(s, 1_000));
  expect(reconcileSends(sends, [], 2_000)).toHaveLength(1);
  expect(reconcileSends(sends, [server("m1", "hello")], 2_000)).toEqual([]);
});

test("the same words sent twice are matched one for one", () => {
  const a = newSend("s1", "ok", "2026-10-07T10:00:00Z", []);
  const b = newSend("s2", "ok", "2026-10-07T10:00:05Z", [a]);
  const posted = [sendPosted(a, 0), sendPosted(b, 0)];
  expect(reconcileSends(posted, [server("m1", "ok")], 1).map((s) => s.id)).toEqual(["s2"]);
  expect(reconcileSends(posted, [server("m1", "ok"), server("m2", "ok")], 1)).toEqual([]);
});

test("an earlier identical message on the server is not the new one", () => {
  const sends = [sendPosted(newSend("s1", "ok", "2026-10-07T10:00:00Z", [server("m0", "ok")]), 0)];
  expect(reconcileSends(sends, [server("m0", "ok")], 1)).toHaveLength(1);
  expect(reconcileSends(sends, [server("m0", "ok"), server("m1", "ok")], 1)).toEqual([]);
});

test("the orchestrator's reply with the same words does not settle your message", () => {
  const sends = [sendPosted(newSend("s1", "ok", "2026-10-07T10:00:00Z", []), 0)];
  expect(reconcileSends(sends, [server("m1", "ok", "orch_to_user")], 1)).toHaveLength(1);
});

test("a failed send keeps its text and Retry sends that same text", () => {
  const failed = sendFailed(newSend("s1", "keep me\nsafe", "2026-10-07T10:00:00Z", []), "the orchestrator is off");
  expect(failed).toMatchObject({ status: "failed", text: "keep me\nsafe", error: "the orchestrator is off" });
  const again = retrySend(failed);
  expect(again).toMatchObject({ status: "sending", text: "keep me\nsafe", error: undefined });
  // A failed send is never reconciled away, even if the same words exist.
  expect(reconcileSends([failed], [server("m1", "keep me\nsafe")], 1)).toHaveLength(1);
});

test("a posted message the server never shows is dropped after a minute", () => {
  const sends = [sendPosted(newSend("s1", "lost", "2026-10-07T10:00:00Z", []), 1_000)];
  expect(reconcileSends(sends, [], 60_999)).toHaveLength(1);
  expect(reconcileSends(sends, [], 61_000)).toEqual([]);
});

const loaded = [
  { key: "a", at: "2026-10-07T08:00:00Z", sender: "mine" as const, text: "Deploy the Changelog task" },
  { key: "b", at: "2026-10-07T08:05:00Z", sender: "theirs" as const, text: "Started.\nSecond line mentions CHANGELOG again" },
  { key: "c", at: "2026-10-07T09:00:00Z", sender: "theirs" as const, text: "<b>bold?</b> nothing here" },
];

test("search is case-insensitive, newest first, and searches every line", () => {
  const hits = searchEntries(loaded, "changelog");
  expect(hits.map((h) => h.key)).toEqual(["b", "a"]);
  expect(hits[0]).toMatchObject({ match: "CHANGELOG" });
});

test("search treats the query and the text as plain text", () => {
  expect(searchEntries(loaded, "<b>").map((h) => h.key)).toEqual(["c"]);
  expect(searchEntries(loaded, ".*")).toEqual([]); // not a regular expression
  expect(searchEntries(loaded, "   ")).toEqual([]);
});

test("search covers only what it is given, and the snippet keeps the match whole", () => {
  expect(searchEntries([], "deploy")).toEqual([]);
  const long = { key: "z", at: "2026-10-07T10:00:00Z", sender: "theirs" as const, text: `${"x".repeat(200)} needle ${"y".repeat(200)}` };
  const [hit] = searchEntries([long], "needle");
  expect(hit!.match).toBe("needle");
  expect(hit!.before.length).toBeLessThanOrEqual(45);
  expect(hit!.after.length).toBeLessThanOrEqual(45);
  expect(hit!.before.startsWith("…")).toBe(true);
});

// attachments Task 5: 7. two image-only sends (empty text) collapse into one,
// or a text-only copy settles a send that carried files.
test("sends with files match the server's copy by text and files", () => {
  const files = (id: string) => [{ id, name: `${id}.png` }];
  const withFiles = (id: string, text: string, ids: string[]) => ({
    id,
    direction: "user_to_orch",
    text,
    attachments: ids.map((i) => ({ id: i })),
  });
  const a = newSend("s1", "", "2026-10-07T10:00:00Z", [], files("a_1"));
  const b = newSend("s2", "", "2026-10-07T10:00:05Z", [a], files("a_2"));
  expect(b.baseline).toBe(0); // other files: not the same message
  const posted = [sendPosted(a, 0), sendPosted(b, 0)];
  expect(reconcileSends(posted, [withFiles("m1", "", ["a_1"])], 1).map((s) => s.id)).toEqual(["s2"]);
  expect(reconcileSends(posted, [withFiles("m1", "", ["a_1"]), withFiles("m2", "", ["a_2"])], 1)).toEqual([]);
  const textOnly = [sendPosted(newSend("s3", "look", "2026-10-07T10:00:00Z", [], files("a_3")), 0)];
  expect(reconcileSends(textOnly, [server("m3", "look")], 1)).toHaveLength(1);
});
