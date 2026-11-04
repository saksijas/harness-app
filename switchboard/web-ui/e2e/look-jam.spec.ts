import { expect, test, type Page } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// 047 Task 8 (spec 2026-11-03-jam-design §8, §10; operator 2026-11-03): the
// Jam place. Each project reads its own jams (tests/e2e/look_server.py,
// /_test/jam_world).
//
// Ways it can fail, written first:
// 1. opening Jam shows anything but a clean new jam (a repo picker and an
//    empty composer), or the stored jams are not on the side;
// 2. the sidebar loses a jam, shows an archived one with the active ones, or
//    its search misses one;
// 3. a stored jam does not load its transcript and outputs, or its URL is not
//    /jam/<id>;
// 4. agent text (a turn, a draft) rendered as markup;
// 5. the diff between versions is missing, or the PR link is;
// 6. sideways scroll or an axe failure, light or dark, phone or desktop; on a
//    phone, no drawer for the jams and no Chat | Outputs tabs.

needChromium();

type Ids = Record<"jam" | "jamTitle" | "jamRun" | "archived" | "archivedTitle" | "output", string>;

async function ids(request: Parameters<typeof seed>[0], who: string): Promise<Ids> {
  return (await seed<Record<string, Ids>>(request, "/_test/jam_world"))[who]!;
}

async function openSide(page: Page, phone: boolean) {
  if (phone) await page.getByRole("button", { name: "Jams" }).click();
  return page.getByRole("navigation", { name: "Jams" });
}

test("a clean new jam, the stored jams on the side, a stored jam", async ({ page, request }, info) => {
  const who = info.project.name;
  const phone = who === "phone";
  const s = await ids(request, who);
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    // 1. a clean new jam
    await page.goto("/app/jam");
    await expect(page.getByRole("heading", { level: 1, name: "New jam" })).toBeVisible();
    await expect(page.getByRole("combobox", { name: "Repository" })).toHaveValue("app");
    await expect(page.getByRole("textbox", { name: "What do you want to jam on?" })).toHaveValue("");
    await checkPage(page, `new jam ${scheme} ${who}`);
    await shoot(page, "jam-new", scheme, who);

    // 2. the sidebar: grouped by repo, archived apart, search
    const side = await openSide(page, phone);
    await expect(side.getByRole("link", { name: new RegExp(s.jamTitle) })).toBeVisible();
    await expect(side.getByRole("link", { name: new RegExp(s.jamTitle) })).toContainText("spec v2 · PR");
    const archived = side.locator("details.ss-archived") // 051 Task 4: generic class;
    await expect(archived).not.toHaveAttribute("open", "");
    await expect(archived.getByRole("link", { name: new RegExp(s.archivedTitle) })).toBeHidden();
    await side.getByRole("searchbox", { name: "Search jams" }).fill("priorities " + who);
    await expect(side.getByRole("link", { name: new RegExp(s.jamTitle) })).toBeVisible();
    await side.getByRole("searchbox", { name: "Search jams" }).fill("");

    // 3. a stored jam: its URL, transcript and outputs
    await side.getByRole("link", { name: new RegExp(s.jamTitle) }).click();
    await expect(page).toHaveURL(new RegExp(`/jam/${s.jam}$`));
    await expect(page.getByRole("heading", { level: 1, name: s.jamTitle })).toBeVisible();
    await expect(page.getByText("Should the queue have priorities?")).toBeVisible();
    // 4. hostile text stays text
    await expect(page.getByText("<script>alert(1)</script>", { exact: false })).toBeVisible();
    await expect(page.locator("main script, main img[src='x']")).toHaveCount(0);
    if (phone) await page.getByRole("tab", { name: "Outputs" }).click();
    const outputs = page.getByRole("complementary", { name: "Outputs" });
    const draft = outputs.getByRole("article", { name: /spec Queue priorities/ });
    await expect(draft.getByText("Two levels, high and normal.")).toBeVisible();
    // 5. the PR link and the diff from v1
    await expect(draft.getByRole("link", { name: "Open PR" })).toHaveAttribute(
      "href",
      "https://github.com/octo/app/pull/7",
    );
    await draft.getByRole("button", { name: "Diff" }).click();
    const diff = draft.getByLabel("Changes from v1");
    await expect(diff.locator(".jam-diff-add").first()).toContainText("Two levels, high");
    await expect(diff.locator(".jam-diff-del").first()).toContainText("Two levels.");
    await checkPage(page, `jam ${scheme} ${who}`);
    await shoot(page, "jam-open", scheme, who);
    await draft.getByRole("button", { name: "Diff" }).click();
  }
});

test("an archived jam is read-only until Unarchive", async ({ page, request }, info) => {
  const who = info.project.name;
  const s = await ids(request, who);
  await page.goto(`/app/jam/${s.archived}`);
  await expect(page.getByRole("heading", { level: 1, name: s.archivedTitle })).toBeVisible();
  await expect(page.getByRole("button", { name: "Unarchive" })).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Message the jam agent" })).toBeDisabled();
  await checkPage(page, `archived jam ${who}`);
});
