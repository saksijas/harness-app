/*
 * M4b Task 16 failure modes for the stack helpers (written before the code):
 * 1. The preview splits differently from the server (urls.split_items:
 *    whitespace or commas, Telegram's <...>), so it shows an order the
 *    server will not use.
 * 2. A non-PR word is silently dropped from the preview (the server refuses
 *    it): it must show as itself.
 * 3. "Use #11, #12, #13" loses or duplicates a link, or invents one.
 * 4. A link field that is not https://github.com/ (javascript:, http:,
 *    another host, a look-alike host, null) is treated as linkable (S6).
 * 5. Severity counts read notes or unknown severities as blocking.
 * 6. The page keeps polling a finished review or never polls a running one.
 * 7. A stale badge names no PR or names one twice.
 */
import { describe, expect, test } from "vitest";
import { stackFinding, stackReview, stackSnapshot } from "../test/stackFixtures";
import {
  counts,
  freshnessLabel,
  isGithubUrl,
  pollMs,
  previewLabel,
  reorder,
  shortSha,
  splitUrls,
  stepLabel,
  verdictLine,
} from "./stack";

const U = (n: number) => `https://github.com/octo/app/pull/${n}`;

describe("splitUrls and the preview", () => {
  test("splits like the server: whitespace, commas, angle brackets", () => {
    expect(splitUrls(` ${U(11)},${U(12)}\n\n<${U(13)}>  `)).toEqual([U(11), U(12), U(13)]);
    expect(splitUrls("   \n ,")).toEqual([]);
  });

  test("the preview names PRs by number and keeps anything else as typed", () => {
    expect(previewLabel([U(11), `${U(12)}/files`, "nonsense"])).toBe("#11 → #12 → nonsense");
    expect(previewLabel([])).toBe("");
  });
});

describe("reorder", () => {
  test("rewrites the links in the suggested order, one per line", () => {
    expect(reorder(`${U(12)} ${U(11)}, ${U(13)}`, [11, 12, 13])).toBe(
      [U(11), U(12), U(13)].join("\n"),
    );
  });

  test("keeps links the suggestion does not name, after the others; never invents", () => {
    expect(reorder(`${U(12)} junk ${U(11)}`, [11, 12, 99])).toBe([U(11), U(12), "junk"].join("\n"));
  });
});

describe("isGithubUrl", () => {
  test("only https://github.com/ links", () => {
    expect(isGithubUrl(U(11))).toBe(true);
    for (const bad of [
      "javascript:alert(1)",
      "http://github.com/octo/app",
      "https://evil.example/octo/app",
      "https://github.com.evil.example/x",
      "https://github.com@evil.example/x",
      "//github.com/octo/app",
      "",
      null,
      undefined,
    ]) {
      expect(isGithubUrl(bad), String(bad)).toBe(false);
    }
  });
});

describe("findings", () => {
  test("counts only Critical and Important packets", () => {
    expect(
      counts([
        stackFinding({ severity: "Critical" }),
        stackFinding({ severity: "Important" }),
        stackFinding({ severity: "Important" }),
        stackFinding({ kind: "note", severity: null }),
        stackFinding({ severity: "Whatever" }),
      ]),
    ).toEqual({ critical: 1, important: 2 });
  });

  test("the verdict line", () => {
    expect(verdictLine(null, [])).toBeNull();
    expect(verdictLine("approved", [])).toBe("No blocking findings");
    expect(
      verdictLine("corrections_required", [
        stackFinding({ severity: "Critical" }),
        stackFinding({ severity: "Important" }),
      ]),
    ).toBe("Changes suggested: 1 critical, 1 important");
    expect(verdictLine("corrections_required", [stackFinding()])).toBe(
      "Changes suggested: 1 important",
    );
    // A verdict asking for changes without a counted packet still says so.
    expect(verdictLine("corrections_required", [])).toBe("Changes suggested");
  });
});

test("step labels", () => {
  expect(stepLabel(null)).toBe("waiting");
  expect(stepLabel("pending")).toBe("waiting");
  expect(stepLabel("waiting_capacity")).toBe("waiting");
  expect(stepLabel("running")).toBe("reviewing");
  expect(stepLabel("succeeded")).toBe("reviewed");
  expect(stepLabel("failed")).toBe("failed");
  expect(stepLabel("odd")).toBe("odd");
});

test("freshness labels name each changed PR once", () => {
  expect(freshnessLabel(stackSnapshot())).toBe("current");
  expect(freshnessLabel(stackSnapshot({ freshness: "unknown" }))).toBe("could not check");
  expect(
    freshnessLabel(
      stackSnapshot({
        freshness: "stale",
        changes: [
          { pr: 12, field: "head", was: "a", now: "b" },
          { pr: 12, field: "state", was: "OPEN", now: "MERGED" },
          { pr: 13, field: "base", was: "x", now: "y" },
        ],
      }),
    ),
  ).toBe("stale: #12, #13 changed");
  expect(freshnessLabel(stackSnapshot({ freshness: "stale", changes: [] }))).toBe("stale");
});

test("polls only while the review runs", () => {
  expect(pollMs(stackReview({ snapshot: stackSnapshot({ workflow_status: "active" }) }))).toBe(5000);
  expect(pollMs(stackReview({ snapshot: stackSnapshot({ workflow_status: "waiting_operator" }) }))).toBe(5000);
  for (const status of ["completed", "cancelled", "manual"]) {
    expect(pollMs(stackReview({ snapshot: stackSnapshot({ workflow_status: status }) }))).toBe(false);
  }
  expect(pollMs(stackReview({ snapshot: null }))).toBe(false);
  expect(pollMs(undefined)).toBe(false);
});

test("short SHAs", () => {
  expect(shortSha("abcdef0123456789")).toBe("abcdef0");
});
