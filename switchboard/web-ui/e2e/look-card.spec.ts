import { expect, test } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// Pair Task 16: the shared task card heads every Deliver and manual task page.
// Each project acts on its own four tasks (tests/e2e/look_server.py).
//
// Ways it can fail, written first:
// 1. agent text rendered as HTML or Markdown (an image, bold) instead of
//    plain text, or a third line of it;
// 2. Approve missing on the plan-approval card, or shown on another;
// 3. the card header missing, or tinted on a working or idle task;
// 4. sideways scroll or an axe failure, light or dark, phone or desktop;
// 5. opening the page does not acknowledge the task (the unread dot stays).

needChromium();

type Cards = Record<"approval" | "building" | "merged" | "draft", string>;

test("the task page header: tints, Approve, plain-text preview", async ({ page, request }, info) => {
  const who = info.project.name;
  const ids = (await seed<Record<string, Cards>>(request, "/_test/card_world"))[who]!;
  // 5. the building task has news until its page is opened
  const before = await (await request.get(`/api/tasks/${ids.building}/card`)).json();
  expect(before.unread).toBe(true);
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });

    // 2, 3. the plan approval: tinted, with Approve
    await page.goto(`/app/tasks/${ids.approval}`);
    const approval = page.getByRole("article", { name: /Add login/ });
    await expect(approval).toHaveAttribute("data-tint", "attention");
    await expect(approval.getByRole("img", { name: "Needs you" })).toBeVisible();
    // 053: since 031 Task 14 the page has no in-place plan gate (Deliver is
    // history), so the card's Approve is its link to the plan it approves
    await expect(approval.getByRole("link", { name: "Approve" })).toHaveAttribute(
      "href",
      new RegExp(`/tasks/${ids.approval}/plan$`),
    );
    await expect(approval.locator(".button-primary")).toHaveCount(1);
    await expect(approval.getByText("Plan approval")).toBeVisible();
    await checkPage(page, `approval-${scheme}`);
    await shoot(page, "t16-card-approval", scheme, who);

    // 1, 3. building in cycle 2: no tint, no Approve, the agent's text as text
    await page.goto(`/app/tasks/${ids.building}`);
    const building = page.getByRole("article", { name: /Build the export/ });
    await expect(building).toBeVisible();
    await expect(building).not.toHaveAttribute("data-tint", /.+/);
    await expect(building.getByRole("button", { name: "Approve" })).toHaveCount(0);
    await expect(building.getByRole("link", { name: "Approve" })).toHaveCount(0);
    await expect(building.getByText("Build · round 2")).toBeVisible();
    const preview = building.locator("p.card-preview");
    await expect(preview).toHaveText("one\n**two**", { useInnerText: true });
    await expect(building.locator("img, strong, script")).toHaveCount(0);
    // 5. the page acknowledged the task: no unread dot, here or in the API
    await expect(building.getByRole("img", { name: "Unread" })).toHaveCount(0);
    await expect
      .poll(async () => (await (await request.get(`/api/tasks/${ids.building}/card`)).json()).unread)
      .toBe(false);
    await checkPage(page, `building-${scheme}`);
    await shoot(page, "t16-card-building", scheme, who);

    // 3. merged: Done, tinted success
    await page.goto(`/app/tasks/${ids.merged}`);
    const merged = page.getByRole("article", { name: /Ship the invoice/ });
    await expect(merged).toHaveAttribute("data-tint", "success");
    await expect(merged.getByRole("img", { name: "Done" })).toBeVisible();
    await checkPage(page, `merged-${scheme}`);
    await shoot(page, "t16-card-merged", scheme, who);

    // 3. a manual draft: Idle, no tint, Start
    await page.goto(`/app/tasks/${ids.draft}`);
    const draft = page.getByRole("article", { name: /Tidy the README/ });
    await expect(draft).not.toHaveAttribute("data-tint", /.+/);
    await expect(draft.getByRole("img", { name: "Idle" })).toBeVisible();
    await expect(draft.getByRole("button", { name: "Start" })).toBeVisible();
    await checkPage(page, `draft-${scheme}`);
    await shoot(page, "t16-card-draft", scheme, who);
  }
});
