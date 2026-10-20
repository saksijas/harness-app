import { existsSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { type APIRequestContext, chromium, expect, test, type Page } from "@playwright/test";

// attachments Task 6: files in the dashboard chat at phone and desktop width,
// against the M2b world with the orchestrator on
// (tests/e2e/attachments_server.py).
//
// Ways it can fail, written first:
// 1. the paperclip, a pasted image or a dropped file does not attach, or a
//    text paste turns into a file;
// 2. a removed chip's upload stays staged on the server (no DELETE);
// 3. Send is enabled while an upload is in flight, or disabled with only a
//    file ready and no text;
// 4. an image-only message (empty text) is refused or shown without its
//    thumbnail; a non-image has no download link;
// 5. a file over 20 MB or an 11th file is uploaded before it is refused, or
//    refused without the server's words;
// 6. the composer scrolls the page sideways at phone width, or axe finds a
//    serious problem with chips on screen, in light or dark;
// 7. (correction p4) a chip removed while its upload is in flight leaves
//    that upload staged when it lands, or sends it with the message.

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

// A 1x1 PNG (the same bytes as tests/e2e/test_attachments.py).
const PNG_B64 =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNg+M8AAAMBAQAY3Y20AAAAAElFTkSuQmCC";
const TOO_BIG = "A file can be at most 20 MB.";
const TOO_MANY = "A message can carry at most 10 files.";

async function control<T>(request: APIRequestContext, path: string, data: unknown = {}): Promise<T> {
  const response = await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()}`).toBeTruthy();
  return response.json() as Promise<T>;
}
async function serverState(request: APIRequestContext): Promise<{ rows: [string, string, number, boolean][]; on_disk: number }> {
  const response = await request.get("/_test/attachments_state");
  expect(response.ok()).toBeTruthy();
  return response.json();
}

/** A pasted image's name carries the local time: the artifact keeps its shape. */
const stable = (name: string) => name.replace(/^pasted-\d{8}-\d{6}\./, "pasted-<time>.");

/** No sideways scroll, and no serious or critical axe violation. */
async function checkPage(page: Page, name: string) {
  const sideways = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(sideways, `${name}: page scrolls sideways`).toBe(false);
  // wait for finite animations only: the typing dots after a send loop
  // forever (the scripted brain answers no attachment message)
  await page.waitForFunction(() =>
    document
      .getAnimations()
      .every((a) => (a.playState !== "running" && !a.pending) || a.effect?.getTiming().iterations === Infinity),
  );
  const { violations } = await new AxeBuilder({ page }).analyze();
  const bad = violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(
    bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`),
    `${name}: axe`,
  ).toEqual([]);
}

type Chip = [name: string, meta: string, state: string, look: string];

/** Each composer chip: name, size and state line, state, thumbnail or icon. */
async function chips(page: Page): Promise<Chip[]> {
  return page.locator(".composer-chips li").evaluateAll((items) =>
    items.map(
      (li): Chip => [
        li.querySelector(".file-chip-name")?.textContent ?? "",
        li.querySelector(".file-chip-meta")?.textContent ?? "",
        li.getAttribute("data-state") ?? "",
        li.querySelector("img") ? "thumbnail" : "icon",
      ],
    ),
  );
}

async function choose(page: Page, files: { name: string; mimeType: string; buffer: Buffer }[]) {
  const [chooser] = await Promise.all([
    page.waitForEvent("filechooser"),
    page.getByRole("button", { name: "Attach files" }).click(),
  ]);
  await chooser.setFiles(files);
}

test("Chat attachments: paperclip, paste, drop, remove, image-only send, limits", async ({ page, request }, info) => {
  const project = info.project.name;
  const steps: Record<string, unknown>[] = [];
  await control(request, "/_test/attachments_world");
  const uploads: string[] = [];
  const deletes: string[] = [];
  page.on("request", (r) => {
    const path = new URL(r.url()).pathname;
    if (!path.startsWith("/api/attachments")) return;
    if (r.method() === "POST") uploads.push(new URL(r.url()).searchParams.get("name") ?? "");
    if (r.method() === "DELETE") deletes.push(path);
  });
  await page.goto("/app/chat");
  const box = page.getByLabel("Message to the orchestrator");
  await expect(box).toBeVisible();
  const send = page.getByRole("button", { name: "Send" });
  await expect(send).toBeDisabled();

  // 1. The paperclip: any file type, two at once.
  await choose(page, [
    { name: "notes.md", mimeType: "text/markdown", buffer: Buffer.from("# Notes\n\nThe queue answers 409.\n") },
    { name: "report.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.4\n%%EOF\n") },
  ]);
  await expect(page.locator('.composer-chips li[data-state="ready"]')).toHaveCount(2);

  // 2. A pasted image (Cmd/Ctrl+V); a text paste stays text.
  await box.evaluate((el, b64) => {
    const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
    const data = new DataTransfer();
    data.items.add(new File([bytes], "image.png", { type: "image/png" }));
    el.dispatchEvent(new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true }));
  }, PNG_B64);
  await expect(page.locator('.composer-chips li[data-state="ready"]')).toHaveCount(3);
  await box.evaluate((el) => {
    const data = new DataTransfer();
    data.setData("text/plain", "just words");
    el.dispatchEvent(new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true }));
  });
  await expect(page.locator(".composer-chips li")).toHaveCount(3);

  // 3. A drop, its upload held: Send waits for it.
  let release: () => void = () => {};
  const held = new Promise<void>((resolve) => (release = resolve));
  const isDrop = (url: URL) => url.pathname === "/api/attachments" && url.searchParams.get("name") === "dropped.txt";
  await page.route(isDrop, async (route) => {
    await held;
    await route.continue();
  });
  await page.locator("form.composer").evaluate((form) => {
    const data = new DataTransfer();
    data.items.add(new File(["dropped words\n"], "dropped.txt", { type: "text/plain" }));
    for (const type of ["dragenter", "dragover", "drop"]) {
      form.dispatchEvent(new DragEvent(type, { dataTransfer: data, bubbles: true, cancelable: true }));
    }
  });
  await expect(page.locator('.composer-chips li[data-state="uploading"]')).toHaveCount(1);
  const whileUploading = { send: await send.isDisabled(), chips: await chips(page) };
  expect(whileUploading.send).toBe(true);
  await page.screenshot({ path: `e2e/screens/attachments-uploading-${project}.png` });
  release();
  await expect(page.locator('.composer-chips li[data-state="ready"]')).toHaveCount(4);
  await expect(send).toBeEnabled(); // files ready, no text needed
  await checkPage(page, "chips");
  steps.push({
    step: "1 paperclip, paste, drop; Send waits for the upload",
    while_uploading: { send_disabled: whileUploading.send, chips: whileUploading.chips.map(([n, m, s, t]) => [stable(n), m, s, t]) },
    chips: (await chips(page)).map(([n, m, s, t]) => [stable(n), m, s, t]),
    uploads: uploads.map(stable),
  });

  // 4. Remove a chip before sending: its staged upload is deleted.
  await page.getByRole("button", { name: "Remove report.pdf" }).click();
  await expect(page.locator(".composer-chips li")).toHaveCount(3);
  await expect.poll(() => deletes.length).toBe(1);
  const afterRemove = await serverState(request);
  expect(afterRemove.rows.map((r) => r[0])).not.toContain("report.pdf");
  steps.push({
    step: "2 a removed chip is deleted on the server",
    deletes: deletes.length,
    server: afterRemove.rows.map(([n, k, s, sent]) => [stable(n), k, s, sent]),
  });

  // 4b. (correction p4) Remove a chip while its upload is still held: when
  // the upload lands, the late staged id is deleted and never sent.
  let releaseRaced: () => void = () => {};
  const heldRaced = new Promise<void>((resolve) => (releaseRaced = resolve));
  let racedId = "";
  const isRaced = (url: URL) => url.pathname === "/api/attachments" && url.searchParams.get("name") === "raced.txt";
  await page.route(isRaced, async (route) => {
    await heldRaced;
    const response = await route.fetch();
    const body = await response.json();
    await route.fulfill({ response, json: body });
    racedId = body.id;
  });
  const deletesBefore = deletes.length;
  await choose(page, [{ name: "raced.txt", mimeType: "text/plain", buffer: Buffer.from("raced\n") }]);
  await expect(page.locator('.composer-chips li[data-state="uploading"]')).toHaveCount(1);
  await page.getByRole("button", { name: "Remove raced.txt" }).click();
  await expect(page.locator(".composer-chips li")).toHaveCount(3);
  const deletesWhileHeld = deletes.length - deletesBefore; // nothing to delete yet
  releaseRaced();
  await expect.poll(() => racedId).toMatch(/^a_[0-9a-f]+$/);
  await expect.poll(() => deletes.length - deletesBefore).toBe(1);
  await expect
    .poll(async () => (await serverState(request)).rows.map((r) => r[0]))
    .not.toContain("raced.txt");
  const afterRaced = await serverState(request);
  steps.push({
    step: "2b a chip removed mid-upload: its late id is deleted",
    deletes_while_held: deletesWhileHeld,
    deletes_after_release: deletes.length - deletesBefore,
    deleted_the_late_id: deletes.slice(deletesBefore).includes(`/api/attachments/${racedId}`),
    late_id_answers: (await request.get(`/api/attachments/${racedId}`)).status(),
    chips: (await chips(page)).map(([n, m, s, t]) => [stable(n), m, s, t]),
    server: afterRaced.rows.map(([n, k, s, sent]) => [stable(n), k, s, sent]),
  });

  // 5. Send with no text: the thread shows the thumbnail and download chips.
  await send.click();
  await expect(page.locator(".composer-chips li")).toHaveCount(0);
  const mine = page.getByRole("list", { name: "Conversation" }).locator("li.msg.mine").last();
  const thumb = mine.locator("img.msg-thumb");
  await expect(thumb).toHaveCount(1);
  await expect.poll(() => thumb.evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth)).toBe(1);
  const links = mine.locator("a.file-chip[download]");
  await expect(links).toHaveCount(2);
  const sent = await serverState(request);
  expect(sent.rows.map((r) => r[0])).not.toContain("raced.txt"); // never sent
  steps.push({
    step: "3 an image-only send shows a thumbnail and download chips",
    thumbnail_alt: stable((await thumb.getAttribute("alt")) ?? ""),
    downloads: (await links.evaluateAll((as) => as.map((a) => [a.getAttribute("download"), a.textContent]))),
    server: sent.rows.map(([n, k, s, isSent]) => [stable(n), k, s, isSent]),
  });
  await page.screenshot({ path: `e2e/screens/attachments-thread-${project}.png` });

  // 6. The limits: refused before any upload, in the server's words.
  const before = uploads.length;
  await choose(page, [{ name: "huge.bin", mimeType: "application/octet-stream", buffer: Buffer.alloc(21 * 1024 * 1024) }]);
  await expect(page.getByRole("alert")).toHaveText(TOO_BIG);
  expect(uploads.length).toBe(before);
  const ten = Array.from({ length: 10 }, (_, i) => ({
    name: `part-${i + 1}.txt`,
    mimeType: "text/plain",
    buffer: Buffer.from(`part ${i + 1}\n`),
  }));
  await choose(page, ten);
  await expect(page.locator('.composer-chips li[data-state="ready"]')).toHaveCount(10);
  const afterTen = uploads.length;
  await choose(page, [{ name: "eleventh.txt", mimeType: "text/plain", buffer: Buffer.from("11\n") }]);
  await expect(page.getByRole("alert")).toHaveText(TOO_MANY);
  expect(uploads.length).toBe(afterTen);
  await expect(page.locator(".composer-chips li")).toHaveCount(10);
  steps.push({
    step: "4 over 20 MB and the 11th file are refused before uploading",
    too_big: TOO_BIG,
    too_many: TOO_MANY,
    uploads_for_refused: uploads.length - afterTen,
    chips: (await chips(page)).length,
  });
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await checkPage(page, `limits ${scheme}`);
    await page.screenshot({ path: `e2e/screens/attachments-chips-${scheme}-${project}.png` });
  }

  const done = await control<{ match: boolean; rendered: string }>(request, "/_test/finish_attachments", { project, steps });
  expect(done.match, done.rendered).toBe(true);
});
