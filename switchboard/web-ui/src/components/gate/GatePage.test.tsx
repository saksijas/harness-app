// 034 Task 6 (spec 2026-11-03-034 UI): the Gate tab, the checklist.
//
// Ways it can fail, written first:
// 1. a check's how, latest result, who, when or evidence link is missing;
// 2. a non-http evidence link becomes an anchor;
// 3. Record sends the wrong check, result, note or link, or a pass is sent
//    without a link; Core's refusal is not shown;
// 4. the Gate tab is not the third Home tab at /?view=gate.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { GatePage } from "./GatePage";
import { HomeTabs } from "../../pages/HomeTabs";
import { gateView } from "../../test/gateFixtures";
import { json, renderApp } from "../../test/utils";

describe("GatePage", () => {
  it("lists each check with how and its latest result", async () => {
    renderApp(<GatePage />, { routes: { "GET /api/gate": () => json(gateView()) } });
    const g1 = await screen.findByRole("listitem", { name: /G1 Jam round trip/ });
    expect(within(g1).getByText("Chat, distil a spec, revise, Publish.")).toBeInTheDocument();
    expect(within(g1).getByText("Pass", { selector: ".gate-result" })).toBeInTheDocument();
    expect(g1).toHaveTextContent("2026-11-03 09:00 UTC, by you via web");
    expect(within(g1).getByRole("link", { name: "evidence" })).toHaveAttribute("href", "https://github.com/octo/app/pull/7");
    const l3 = screen.getByRole("listitem", { name: /L3-030/ });
    expect(within(l3).getByText("Not recorded yet.")).toBeInTheDocument();
    expect(screen.getByText(/^Gate 1\/2/)).toBeInTheDocument();
  });

  it("never links a non-http evidence url", async () => {
    const view = gateView();
    (view.checks[0]!.latest as { evidence_url: string }).evidence_url = "javascript:alert(1)";
    renderApp(<GatePage />, { routes: { "GET /api/gate": () => json(view) } });
    const g1 = await screen.findByRole("listitem", { name: /G1/ });
    expect(within(g1).queryByRole("link")).toBeNull();
  });

  it("records a fail with a note, and shows Core's refusal", async () => {
    const user = userEvent.setup();
    const { calls } = renderApp(<GatePage />, {
      routes: {
        "GET /api/gate": () => json(gateView()),
        "POST /api/gate/L3-030/results": () => json({ detail: "the note is longer than 1000 characters" }, 422),
      },
    });
    const l3 = await screen.findByRole("listitem", { name: /L3-030/ });
    await user.click(within(l3).getByLabelText("Fail"));
    await user.type(within(l3).getByLabelText("Note"), "compacted at 2 h");
    await user.click(within(l3).getByRole("button", { name: "Record" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
    const post = calls.find((c) => c.method === "POST")!;
    expect(post.path).toBe("/api/gate/L3-030/results");
    expect(post.body).toEqual({ result: "fail", note: "compacted at 2 h", evidence_url: null });
    expect(await within(l3).findByRole("alert")).toHaveTextContent("the note is longer than 1000 characters");
  });

  it("a pass needs the link before it is sent", async () => {
    const user = userEvent.setup();
    const { calls } = renderApp(<GatePage />, { routes: { "GET /api/gate": () => json(gateView()) } });
    const l3 = await screen.findByRole("listitem", { name: /L3-030/ });
    await user.click(within(l3).getByRole("button", { name: "Record" }));
    expect(calls.some((c) => c.method === "POST")).toBe(false);
  });

  it("is Home's third tab", async () => {
    renderApp(<HomeTabs />, { route: "/?view=gate", routes: { "GET /api/gate": () => json(gateView()) } });
    const tabs = screen.getByRole("navigation", { name: "Home sections" });
    expect(within(tabs).getAllByRole("link").map((a) => a.textContent)).toEqual(["Needs you", "Activity", "Gate"]);
    expect(within(tabs).getByRole("link", { name: "Gate" })).toHaveAttribute("aria-current", "page");
    expect(await screen.findByRole("heading", { name: "Gate", level: 1 })).toBeInTheDocument();
  });
});
