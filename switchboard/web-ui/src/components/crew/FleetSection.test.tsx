// 052 Task 6 (spec 2026-11-03-052 Controls): Home's Fleet section.
//
// Ways it can fail, written first:
// 1. shown while crew is off, or Home breaks when the read fails;
// 2. drain or stop-all state wrong, or crew down looks like "all clear";
// 3. a control posts the wrong action, or Stop all fires without the confirm;
// 4. the captain queue loses its order or a reason.
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { FleetSection } from "./FleetSection";
import { crewView, drainFlag } from "../../test/crewFixtures";
import { json, latestSource as latest, renderApp } from "../../test/utils";

describe("FleetSection", () => {
  it("shows the flags, the controls and the captain queue in order", async () => {
    renderApp(<FleetSection />, { routes: { "GET /api/crew": () => json(crewView()) } });
    const s = await screen.findByRole("region", { name: "Fleet" });
    expect(within(s).getByText("Drain", { selector: "dt" }).nextSibling).toHaveTextContent("off");
    expect(within(s).getByText("Stop-all", { selector: "dt" }).nextSibling).toHaveTextContent("off");
    expect(within(s).getByRole("button", { name: "Drain" })).toBeInTheDocument();
    expect(within(s).getByRole("button", { name: "Stop all" })).toBeInTheDocument();
    const items = within(within(s).getByRole("list", { name: "Captain queue" })).getAllByRole("listitem");
    expect(items.map((i) => i.textContent)).toEqual([
      "#45 octo/appmigration: switchboard/src/switchboard/core/migrations.py",
      "#47 octo/appstacked on crew/12",
    ]);
    expect(within(items[0]!).getByRole("link", { name: "#45" })).toHaveAttribute(
      "href",
      "https://github.com/octo/app/pull/45",
    );
  });

  it("is hidden while crew is off or unreadable", async () => {
    renderApp(<FleetSection />, { routes: { "GET /api/crew": () => json({ ...crewView(), enabled: false }) } });
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByRole("region", { name: "Fleet" })).toBeNull();
  });

  it("says crew is unavailable instead of all clear", async () => {
    renderApp(<FleetSection />, {
      routes: { "GET /api/crew": () => json(crewView({ available: false, error: "crew status failed (exit 1)" })) },
    });
    expect(await screen.findByText(/crew unavailable: crew status failed \(exit 1\)/)).toBeInTheDocument();
  });

  it("drains with a reason, then offers Undrain", async () => {
    let state = crewView();
    renderApp(<FleetSection />, {
      routes: {
        "GET /api/crew": () => json(state),
        "POST /api/crew/drain": () => {
          state = crewView({ drain: drainFlag });
          return json(state);
        },
      },
    });
    fireEvent.change(await screen.findByLabelText("Reason (optional)"), { target: { value: "night" } });
    fireEvent.click(screen.getByRole("button", { name: "Drain" }));
    expect(await screen.findByRole("button", { name: "Undrain" })).toBeInTheDocument();
    expect(screen.getByText(/on since 2026-11-03 20:00 UTC by saksijas: night/)).toBeInTheDocument();
  });

  it("asks before Stop all, then offers Lift stop-all", async () => {
    let posted = 0;
    let state = crewView();
    renderApp(<FleetSection />, {
      routes: {
        "GET /api/crew": () => json(state),
        "POST /api/crew/stop-all": () => {
          posted += 1;
          state = crewView({ stop_all: { ...drainFlag, reason: null } });
          return json(state);
        },
      },
    });
    fireEvent.click(await screen.findByRole("button", { name: "Stop all" }));
    expect(posted).toBe(0);
    const confirm = screen.getByRole("group", { name: "Confirm stop all" });
    fireEvent.click(within(confirm).getByRole("button", { name: "Yes, stop all" }));
    expect(await screen.findByRole("button", { name: "Lift stop-all" })).toBeInTheDocument();
    await waitFor(() => expect(posted).toBe(1));
  });

  it("shows why a control failed", async () => {
    renderApp(<FleetSection />, {
      routes: {
        "GET /api/crew": () => json(crewView()),
        "POST /api/crew/drain": () => json({ detail: "crew unavailable: crew drain timed out after 5s" }, 503),
      },
    });
    fireEvent.click(await screen.findByRole("button", { name: "Drain" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("crew drain timed out");
  });

  // 075d: with slow_calls_as_jobs on, the control answers 202 {job_id}
  it("waits for the job when the control runs as one, then shows the result", async () => {
    let state = crewView();
    let polls = 0;
    renderApp(<FleetSection />, {
      routes: {
        "GET /api/crew": () => json(state),
        "POST /api/crew/drain": () => json({ job_id: "job_1" }, 202),
        "GET /api/jobs/job_1": () => {
          polls += 1;
          if (polls < 2) return json({ id: "job_1", status: "running", result: null });
          state = crewView({ drain: drainFlag });
          return json({ id: "job_1", status: "done", result: state });
        },
      },
    });
    fireEvent.click(await screen.findByRole("button", { name: "Drain" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Drain" })).toBeDisabled());
    latest().emit({ id: 5, at: "t", subject_type: "job", subject_id: "job_1", kind: "job.finished", data: {} } as never);
    expect(await screen.findByRole("button", { name: "Undrain" })).toBeInTheDocument();
  });

  it("shows a failed job's error like the inline failure", async () => {
    renderApp(<FleetSection />, {
      routes: {
        "GET /api/crew": () => json(crewView()),
        "POST /api/crew/drain": () => json({ job_id: "job_2" }, 202),
        "GET /api/jobs/job_2": () =>
          json({
            id: "job_2", status: "failed", error: "crew unavailable: timed out",
            result: { status: 503, detail: "crew unavailable: timed out" },
          }),
      },
    });
    fireEvent.click(await screen.findByRole("button", { name: "Drain" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("crew unavailable: timed out");
  });
});
