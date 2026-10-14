import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { type APIRequestContext, chromium, expect, test, type Page } from "@playwright/test";

// Phase 2e browser checks, against the M2b world (a seeded delivery).
// Each Phase 2e task adds its tests here, fenced `// P2e Task <n>`.

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

async function control(request: APIRequestContext, path: string, data: unknown) {
  const response = await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()}`).toBeTruthy();
  return response.json();
}

/** The world seeds once; the desktop project reads the ids the phone project saw. */
const SEEDED = `test-results/p2e-seed-${process.env.SWITCHBOARD_E2E_P2E_PORT}.json`;
async function seedDelivery(request: APIRequestContext): Promise<{ delivered: string; gate: string }> {
  if (existsSync(SEEDED)) return JSON.parse(readFileSync(SEEDED, "utf8"));
  const seeded = await control(request, "/_test/deliveries", {});
  mkdirSync("test-results", { recursive: true });
  writeFileSync(SEEDED, JSON.stringify(seeded));
  return seeded;
}

/** No sideways scroll, and no serious or critical axe violation. */
export async function checkPage(page: Page, name: string) {
  const sideways = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(sideways, `${name}: page scrolls sideways`).toBe(false);
  const { violations } = await new AxeBuilder({ page }).analyze();
  const bad = violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(
    bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`),
    `${name}: axe`,
  ).toEqual([]);
}

// P2e Task 1: the .rail collision, light and dark.
// Ways it can fail, written first:
// 1. the delivery timeline is squeezed to the nav rail's 88px (shared `.rail`);
// 2. the desktop nav rail loses its width or its links when renamed;
// 3. light mode: the OS setting is ignored, or the saved choice loses to it;
// 4. a theme paints wrong on a page (axe contrast), or the page scrolls sideways.
test("delivery timeline is wider than the nav rail, in light and dark", async ({ page, request }, info) => {
  const seeded = await seedDelivery(request);
  const desktop = info.project.name === "desktop";
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto(`/app/tasks/${seeded.delivered}`);
    const timeline = page.getByRole("list", { name: "Delivery phases" });
    await expect(timeline.getByRole("link", { name: "PR #1" })).toBeVisible();
    const width = (await timeline.boundingBox())?.width ?? 0;
    if (desktop) {
      expect(width, "timeline squeezed to the nav rail width").toBeGreaterThan(88);
      const rail = await page.locator(".nav-rail").boundingBox();
      expect(rail?.width).toBe(88);
      await expect(page.locator(".nav-rail").getByRole("link")).toHaveCount(4);
    } else {
      expect(width).toBeGreaterThan(300);
      await expect(page.locator(".nav-rail")).toHaveCount(0);
    }
    const bg = await page.evaluate(() => getComputedStyle(document.body).backgroundColor);
    expect(bg).toBe(scheme === "light" ? "rgb(244, 248, 251)" : "rgb(11, 11, 13)");
    await checkPage(page, `delivery ${scheme}`);
    await page.screenshot({ path: `e2e/screens/p2e-t1-delivery-${scheme}-${info.project.name}.png`, fullPage: true });
  }
});

test("the saved theme beats the OS setting, and system follows it", async ({ page }) => {
  await page.emulateMedia({ colorScheme: "dark" });
  await page.goto("/app/inbox");
  await page.evaluate(() => localStorage.setItem("sb.theme", "light"));
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  expect(await page.evaluate(() => getComputedStyle(document.body).backgroundColor)).toBe("rgb(244, 248, 251)");
  await checkPage(page, "inbox forced light");
  await page.evaluate(() => localStorage.setItem("sb.theme", "dark"));
  await page.emulateMedia({ colorScheme: "light" });
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  expect(await page.evaluate(() => getComputedStyle(document.body).backgroundColor)).toBe("rgb(11, 11, 13)");
});

test("controls: 44px on touch, never under 24px with a mouse", async ({ page, request }, info) => {
  const seeded = await seedDelivery(request);
  const touch = info.project.name === "phone";
  for (const path of ["/app/", "/app/inbox", "/app/agents", "/app/settings", `/app/tasks/${seeded.delivered}`]) {
    await page.goto(path);
    await page.waitForLoadState("networkidle");
    const small = await page.evaluate((floor) => {
      const bad: string[] = [];
      const sel = "button, input:not([type=checkbox]):not([type=radio]):not([type=hidden]), select, textarea";
      for (const el of document.querySelectorAll<HTMLElement>(sel)) {
        if (el.getClientRects().length === 0 || getComputedStyle(el).visibility === "hidden") continue;
        const r = el.getBoundingClientRect();
        if (r.height === 0) continue;
        if (r.height < floor) bad.push(`${el.tagName.toLowerCase()}:${(el.getAttribute("aria-label") ?? el.textContent ?? "").trim().slice(0, 24)} ${Math.round(r.height)}`);
      }
      return bad;
    }, touch ? 44 : 24);
    expect(small, `${path} controls under ${touch ? 44 : 24}px`).toEqual([]);
  }
});
// end P2e Task 1

// P2e Task 2: feedback components in the real browser.
// Ways it can fail, written first:
// 1. a failed read blanks the page or shows a bare line with no way out (no Retry);
// 2. Retry does not refetch, or the notice stays after the API recovers;
// 3. the confirm dialog lets Tab reach the page behind it, or Escape does the action;
// 4. a page shows "Loading…" text, or scrolls sideways / fails axe while a notice is up.
test("a failed read shows a Notice with Retry, and Retry recovers", async ({ page, request }, info) => {
  const seeded = await seedDelivery(request);
  let broken = true;
  await page.route(`**/api/tasks/${seeded.delivered}`, (route) =>
    broken && route.request().method() === "GET"
      ? route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "The server hiccuped." }) })
      : route.continue(),
  );
  await page.goto(`/app/tasks/${seeded.delivered}`);
  const notice = page.getByRole("alert").filter({ hasText: "The server hiccuped." });
  await expect(notice).toBeVisible({ timeout: 30_000 });
  await expect(page.getByText("Loading…")).toHaveCount(0);
  await checkPage(page, "task load error");
  await page.screenshot({ path: `e2e/screens/p2e-t2-notice-error-${info.project.name}.png`, fullPage: true });
  broken = false;
  await notice.getByRole("button", { name: "Retry" }).click();
  await expect(notice).toHaveCount(0);
  await expect(page.getByRole("list", { name: "Delivery phases" })).toBeVisible();
  await checkPage(page, "task after retry");
});

test("ConfirmDialog: focus stays inside, Escape closes without acting", async ({ page, request }, info) => {
  const seeded = await seedDelivery(request);
  await page.goto(`/app/tasks/${seeded.gate}/plan`);
  const open = page.getByRole("button", { name: "Cancel delivery" });
  // by keyboard: on the phone the tab bar covers this bar today (the Task 4 page rewrite moves it)
  await open.focus();
  await page.keyboard.press("Enter");
  const dialog = page.getByRole("alertdialog");
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("nothing is built");
  await expect(dialog.getByRole("button", { name: "Keep it" })).toBeFocused();
  for (let i = 0; i < 4; i++) {
    await page.keyboard.press("Tab");
    expect(await dialog.evaluate((d) => d.contains(document.activeElement)), `Tab ${i + 1} left the dialog`).toBe(true);
  }
  await checkPage(page, "confirm dialog");
  await page.screenshot({ path: `e2e/screens/p2e-t2-confirm-${info.project.name}.png` });
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await expect(open).toBeFocused();
  // nothing was cancelled: the plan bar is still there
  await expect(page.getByRole("toolbar", { name: "Plan decision" })).toBeVisible();
});

// P2e Task 2 fix round 1: Done happens unless Undo is tapped, even if the page goes away.
test("Done sent during the Undo window survives leaving the page", async ({ page, request }, info) => {
  for (const how of ["app link", "page hide"] as const) {
    const created = await request.post("/api/tasks", {
      data: { title: `Done survives ${how} ${info.project.name}`, repo: "app" },
    });
    expect(created.status()).toBe(201);
    const id = (await created.json()).id as string;
    await page.goto(`/app/tasks/${id}`);
    await page.getByRole("button", { name: "Done" }).click();
    await expect(page.getByText("Marking this task done in 5 s")).toBeVisible();
    await expect(page.getByRole("button", { name: "Done" })).toBeDisabled();
    if (how === "app link") {
      await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: /Inbox|Agents/ }).first().click();
    } else {
      // A synthetic pagehide: a real unload drops the test world's injected Tailscale header, so the
      // server would refuse the request (production has it from tailscale serve).
      await page.evaluate(() => window.dispatchEvent(new Event("pagehide")));
    }
    await expect.poll(async () => (await (await request.get(`/api/tasks/${id}`)).json()).status, { timeout: 4000 }).toBe("done");
  }
});

test("Undo on Done leaves the task open", async ({ page, request }, info) => {
  const created = await request.post("/api/tasks", { data: { title: `Undo keeps open ${info.project.name}`, repo: "app" } });
  const id = (await created.json()).id as string;
  await page.goto(`/app/tasks/${id}`);
  await page.getByRole("button", { name: "Done" }).click();
  await page.getByRole("button", { name: "Undo" }).click();
  await expect(page.getByRole("button", { name: "Done" })).toBeEnabled();
  await page.waitForTimeout(5500);
  expect((await (await request.get(`/api/tasks/${id}`)).json()).status).not.toBe("done");
});
// end P2e Task 2

// P2e Task 6: the oldest open decision docks above the composer.
// Ways it can fail, written first:
// 1. the newest decision docks, or the counter is missing;
// 2. the docked card keeps a second live copy in the thread;
// 3. answering the docked one leaves "1 of 2", or docks nothing next;
// 4. the dock covers the composer, scrolls the page sideways or fails axe.
// The two approvals are served by the page (route-mocked), since the test
// world holds one decision at most; the answer POST flips the served state.
test("two pending decisions: the oldest docks, answering it makes the counter 1 of 1", async ({ page }, info) => {
  const card = (id: string, task: string, at: string, answered = false) => ({
    question_id: id, run_id: "r_x", task_id: "t_x", task_title: task, role: "planner", role_label: "Planner",
    repo: "app", runtime: "claude", kind: "read", kind_label: "reads code", tool: "Bash",
    heading: "Agent wants to run a command", description: "", lines: ["$ cat docs/ledger.md"],
    status: answered ? "answered" : "pending", outcome: answered ? "allowed" : "pending",
    outcome_line: answered ? "Allowed by you · 14:03" : "", created_at: at,
    answered_at: answered ? "2026-10-07T14:03:00+00:00" : null, offer: null, group: `g_${id}`, note: "", grant_id: null,
  });
  const answered = new Set<string>();
  const posted: string[] = [];
  await page.route("**/api/approvals", (route) =>
    route.fulfill({
      json: {
        cards: [
          card("q_new", "Newer task", "2026-10-07T14:02:00+00:00", answered.has("q_new")),
          card("q_old", "Older task", "2026-10-07T14:01:00+00:00", answered.has("q_old")),
        ],
        groups: [], notices: [],
      },
    }),
  );
  // the world may hold a seeded plan gate; this test is about the two approvals
  await page.route("**/api/inbox", async (route) => {
    const real = await route.fetch();
    await route.fulfill({ response: real, json: { ...(await real.json()), questions: [] } });
  });
  await page.route("**/api/questions/*/answer", (route) => {
    posted.push(route.request().url().split("/").at(-2)!);
    answered.add(posted.at(-1)!);
    return route.fulfill({ json: { id: "q", status: "answered" } });
  });
  for (const scheme of ["light", "dark"] as const) {
    answered.clear();
    posted.length = 0;
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/");
    const dock = page.getByTestId("decision-dock");
    await expect(dock.getByTestId("dock-count")).toContainText("1 of 2");
    await expect(dock.locator('[data-question-id="q_old"]')).toHaveCount(1);
    await expect(page.locator('[data-question-id="q_old"]')).toHaveCount(1);
    await expect(page.locator('[data-question-id="q_new"]')).toHaveCount(1);
    await expect(dock.locator('[data-question-id="q_new"]')).toHaveCount(0);
    const composer = page.getByLabel("Message to the orchestrator");
    const box = (await dock.boundingBox())!;
    const field = (await composer.boundingBox())!;
    expect(box.y + box.height, "dock sits above the composer").toBeLessThanOrEqual(field.y + 1);
    await checkPage(page, `chat dock ${scheme}`);
    await page.screenshot({ path: `e2e/screens/p2e-t6-dock-${scheme}-${info.project.name}.png` });
    await dock.getByRole("button", { name: "Allow" }).click();
    await expect(dock.getByTestId("dock-count")).toContainText("1 of 1");
    await expect(dock.locator('[data-question-id="q_new"]')).toHaveCount(1);
    await expect(page.locator('[data-question-id="q_old"]')).toHaveCount(1); // resolved, in the thread
    await expect(dock).toBeFocused(); // focus lands on the dock region, never a choice button
    await dock.getByRole("button", { name: "Allow" }).click(); // the second decision answers too
    await expect(page.getByTestId("dock-count")).toHaveCount(0);
    await expect(page.getByTestId("decision-dock-empty")).toBeFocused();
    expect(posted).toEqual(["q_old", "q_new"]);
  }
});
// end P2e Task 6
