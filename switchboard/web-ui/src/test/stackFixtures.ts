// M4b Task 16: stack-review read models (their own file: the M4L fix round
// edits test/fixtures.ts in parallel).
import type {
  StackCombined,
  StackFinding,
  StackPr,
  StackReview,
  StackReviewItem,
  StackSnapshot,
  StackSnapshotSummary,
} from "../api/types";

const AT = "2026-10-01T12:00:00+00:00";
const SLUG = "octo/app";
export const sha = (c: string) => c.repeat(40);

export function stackFinding(overrides: Partial<StackFinding> = {}): StackFinding {
  return {
    id: "sf_1",
    ref: "F1",
    kind: "packet",
    scope: "pr",
    pr_number: 12,
    prs: [12],
    commit_sha: sha("b"),
    reviewed_sha: sha("b"),
    severity: "Important",
    file: "core/lock.py",
    line_start: 3,
    line_end: 5,
    summary_plain: "The lock is released twice.",
    details: {
      evidence: "release() runs in both branches",
      acceptance_criterion: "release once",
      required_correction: "drop the second release",
      required_tests: ["test_release_once"],
    },
    permalink: `https://github.com/${SLUG}/blob/${sha("b")}/core/lock.py#L3-L5`,
    commit_url: `https://github.com/${SLUG}/commit/${sha("b")}`,
    ...overrides,
  };
}

export function stackPr(number: number, overrides: Partial<StackPr> = {}): StackPr {
  const position = number - 10;
  const head = sha(String.fromCharCode(96 + position)); // a, b, c
  return {
    position,
    number,
    url: `https://github.com/${SLUG}/pull/${number}`,
    title: `Stack part ${position}`,
    author: "ana",
    state: "OPEN",
    is_draft: false,
    is_cross_repo: false,
    base_ref: position === 1 ? "main" : `stack-${String.fromCharCode(96 + position - 1)}`,
    base_sha: sha("0"),
    head_ref: `stack-${String.fromCharCode(96 + position)}`,
    head_sha: head,
    diff_base_sha: sha("0"),
    compare_url: `https://github.com/${SLUG}/compare/${sha("0")}...${head}`,
    commits: [{ sha: head, subject: `Add part ${position}`, url: `https://github.com/${SLUG}/commit/${head}` }],
    commits_total: 1,
    files: [{ path: `core/part${position}.py`, added: 9, deleted: 0 }],
    files_total: 1,
    insertions: 9,
    deletions: 0,
    agent_config_paths: [],
    step_state: "succeeded",
    verdict: "approved",
    summary_plain: "Looks right.",
    findings: [],
    notes: [],
    ...overrides,
  };
}

export function stackCombined(overrides: Partial<StackCombined> = {}): StackCombined {
  return {
    step_state: "succeeded",
    verdict: "approved",
    summary_plain: "The stack fits together.",
    findings: [],
    notes: [],
    ...overrides,
  };
}

export function stackSnapshot(overrides: Partial<StackSnapshot> = {}): StackSnapshot {
  return {
    id: "ss_000000000001",
    seq: 1,
    task_id: "t_stack",
    workflow_id: "wf_stack",
    workflow_status: "completed",
    digest: `sha256:${"d".repeat(64)}`,
    taken_at: AT,
    base_ref: "main",
    base_sha: sha("0"),
    combined_base_sha: sha("0"),
    top_head_sha: sha("c"),
    agent_config_paths: [],
    freshness: "current",
    changes: [],
    checked_at: AT,
    superseded_by: null,
    waiting_reason: null,
    question_id: null,
    prs: [stackPr(11), stackPr(12), stackPr(13)],
    combined: stackCombined(),
    ...overrides,
  };
}

export function stackSummary(overrides: Partial<StackSnapshotSummary> = {}): StackSnapshotSummary {
  return {
    id: "ss_000000000001",
    seq: 1,
    taken_at: AT,
    freshness: "current",
    workflow_status: "completed",
    findings: 0,
    critical: 0,
    ...overrides,
  };
}

export function stackReview(overrides: Partial<StackReview> = {}): StackReview {
  return {
    id: "sr_1",
    repo: "app",
    repo_slug: SLUG,
    prs: [11, 12, 13].map((n) => ({ number: n, url: `https://github.com/${SLUG}/pull/${n}` })),
    personas: {
      pr: { id: "p_stack", name: "Stack Reviewer", runtime: "claude" },
      stack: { id: "p_stack", name: "Stack Reviewer", runtime: "claude" },
    },
    draft_task_id: null,
    created_at: AT,
    snapshot: stackSnapshot(),
    history: [stackSummary()],
    ...overrides,
  };
}

export function stackReviewItem(overrides: Partial<StackReviewItem> = {}): StackReviewItem {
  return {
    id: "sr_1",
    repo_slug: SLUG,
    numbers: [11, 12, 13],
    created_at: AT,
    latest: stackSummary({ findings: 2, critical: 1 }),
    ...overrides,
  };
}
// end M4b Task 16
