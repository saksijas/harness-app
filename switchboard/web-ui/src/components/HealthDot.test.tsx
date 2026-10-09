/*
 * HealthDot says whether an account can be reached, in words.
 *
 * Failure modes, written before the component:
 * 1. the state is only a colour (no text for a screen reader);
 * 2. an unknown health value reads as "Healthy";
 * 3. a health the server has not reported yet reads as a failure.
 */
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { HealthDot } from "./HealthDot";

afterEach(cleanup);

test.each([
  ["ok", "Healthy"],
  ["checking", "Checking…"],
  ["unknown", "Not checked yet"],
  ["auth", "Can't reach account"],
  ["drift", "Can't reach account"],
  ["something new", "Can't reach account"],
])("%s reads %s", (health, label) => {
  render(<HealthDot health={health} />);
  expect(screen.getByText(label)).toBeInTheDocument();
});

test("unreachable reads with its action after a dash; the others do not", () => {
  const { container } = render(<HealthDot health="auth" action={<button>Check now</button>} />);
  expect(container.textContent).toBe("Can't reach account — Check now");
  cleanup();
  const ok = render(<HealthDot health="ok" action={<button>Check now</button>} />);
  expect(ok.container.textContent).toBe("HealthyCheck now"); // no dash unless unreachable
});
