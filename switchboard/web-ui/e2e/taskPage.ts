import type { Page } from "@playwright/test";

// P2e Task 4: the task page keeps its engineer data in a Details panel: a
// column at 1024px and up, a bottom sheet (opened from the header's Details
// button) below. A delivery's every step is folded there under "Every step".
// The browser flows use these to reach what they read.

/** The Details panel: the column on a desktop; on a phone the sheet, opened when closed. */
export async function details(page: Page) {
  const sheet = page.getByRole("dialog", { name: "Details" });
  if (await sheet.isVisible()) return sheet; // open already (the page behind it is aria-hidden)
  await page.locator("main h1").waitFor();
  const button = page.getByRole("button", { name: "Details", exact: true });
  const region = page.getByRole("region", { name: "Details" });
  await button.or(region).first().waitFor(); // P2e Task 10: one of the two is on the page once it has loaded
  if (!(await button.isVisible())) return region;
  await button.click();
  await sheet.waitFor();
  return sheet;
}

/** Open Details and its "Every step" fold; the delivery's step rail. */
export async function openSteps(page: Page) {
  const panel = await details(page);
  const fold = panel.getByRole("button", { name: /^Every step/ });
  if ((await fold.getAttribute("aria-expanded")) !== "true") await fold.click();
  return page.getByRole("list", { name: "Delivery phases" });
}

/** Close the phone's Details sheet (it is modal) before using the page behind it. */
export async function closeDetails(page: Page) {
  const sheet = page.getByRole("dialog", { name: "Details" });
  if (await sheet.isVisible()) {
    await page.keyboard.press("Escape");
    await sheet.waitFor({ state: "detached" });
  }
}
