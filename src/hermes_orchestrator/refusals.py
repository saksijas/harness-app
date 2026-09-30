"""INFRA-544: one registry of refusal codes, each with its clearing path.

A refusal used to leave its reader to reverse-engineer the fix. This
module is the one place a refusal code is given a ``meaning`` and a
``clear``, where ``clear`` is either

* a runnable command line (spelled through :mod:`command_names`, and
  parsed against the real CLI by ``tests/test_refusals.py``), or
* a ``retry after ...`` text for a refusal that clears on its own, or
* a ``no action needed: ...`` text for a code that reports a state that
  is already the goal (INFRA-561 correction b433f4cd packet 4).

Nothing here introduces a new exception hierarchy. Existing typed
refusals keep raising what they raise, and keep their own ``code`` /
``reason_code`` / ``reason`` attribute. The shared JSON boundaries --
``cli._print`` for ``--json`` payloads, the ``hermes-command`` result,
and ``cli.main``'s ``LiveDatabaseRefused`` catch -- look the code up
here and ADD a ``refusal: {code, meaning, clear}`` key. They never
rename or drop an existing key, and never write anything.

:data:`PENDING_CLEAR` lists every enumerated refusal code that has no
supported clearing command yet, each with a one-line reason. The
enumeration test fails on any refusal code in neither map, so a new
refusal code must either name its clear or say why it cannot.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from hermes_orchestrator.command_names import CLI_LAUNCHER

#: A ``clear`` that is not a command starts with this.
RETRY_PREFIX = "retry after "
#: A ``clear`` for a code whose state is already the goal starts with this.
NO_ACTION_PREFIX = "no action needed: "


@dataclass(frozen=True, slots=True)
class Refusal:
    """One refusal code, what it means, and what clears it.

    ``clear`` is a template: ``{issue}``, ``{project}``, ``{switch_id}``,
    ``{event}`` and ``{pr}`` are filled from the refusal's context by
    :func:`render_clear`; a value the context lacks stays a visible
    ``<name>`` placeholder. ``<...>`` placeholders are values only the
    caller can choose (a disposition, a decider's name).

    ``operator_action`` marks an operator decision (INFRA-544 correction
    85b5532d packet 2): ``clear`` is then the command an operator's own
    instruction runs, and no agent surface offers it as a next command.
    ``decider`` names who owns that decision when it is not the operator
    (the Merger, for a blocked review's ``merge-settle --review``).
    """

    code: str
    meaning: str
    clear: str
    operator_action: str | None = None
    decider: str = "operator"

    @property
    def is_retry(self) -> bool:
        return self.clear.startswith(RETRY_PREFIX)

    @property
    def is_no_action(self) -> bool:
        return self.clear.startswith(NO_ACTION_PREFIX)

    @property
    def operator_only(self) -> bool:
        return self.operator_action is not None


def _cmd(words: str) -> str:
    return f"{CLI_LAUNCHER} {words}"


#: INFRA-578: the one clearing command of ``integration_head_red``: it
#: re-reads the red run's head CI (``ci-settle --recheck-head``) and records
#: it ``resolved`` when green, then runs the ordinary settlement pass that
#: registers the run's repair. ``{project}`` is filled by the caller.
INTEGRATION_HEAD_CLEAR_COMMAND = _cmd("ci-settle --project {project} --recheck-head")

#: INFRA-578: the one next step of ``integration_head_red``, shared by this
#: registry, ``aggregate-pr land``'s refusal text, explain/stuck and the
#: stall surface.
INTEGRATION_HEAD_GREEN_STEP = (
    "the red run's repair merges and its CI settles green, or its head's CI "
    "is re-run green (`" + INTEGRATION_HEAD_CLEAR_COMMAND + "` re-reads the "
    "head and records it)"
)


#: INFRA-515: the ``hermes-command`` profile intents -- the CLI path to
#: the same ``InstanceProfiles`` handlers the /console/profiles confirm
#: route executes.
_PROFILE_WORKER_APPLY = _cmd(
    "hermes-command --json '{{\"intent\": \"profile_apply\", "
    '"profile": "instance", "scope": "selected_workers", '
    '"implementer_model": "<model>", '
    '"workers": "<project|role|seat|generation>", '
    '"idempotency_key": "<new_key>"}}\''
)
_PROFILE_BROADCAST_APPLY = _cmd(
    "hermes-command --json '{{\"intent\": \"profile_apply\", "
    '"profile": "instance", "scope": "future_workers", '
    '"implementer_model": "<model>", "expected_revision": "<revision|base>", '
    '"idempotency_key": "<new_key>"}}\''
)
#: INFRA-516: the orchestrator-replacement apply, which names the
#: orchestrator binding generation it replaces (``roles status`` shows it).
_PROFILE_ORCHESTRATOR_APPLY = _cmd(
    "hermes-command --json '{{\"intent\": \"profile_apply\", "
    '"profile": "instance", "scope": "orchestrator_replacement", '
    '"implementer_model": "<model>", "expected_generation": "<generation>", '
    '"idempotency_key": "<new_key>"}}\''
)
_ROLES_STATUS = _cmd("roles status")
_PROFILE_RETRY = _cmd(
    "hermes-command --json '{{\"intent\": \"profile_retry\", "
    '"profile": "instance", "rollout_id": <rollout_id>}}\''
)
_PROFILE_REVERT = _cmd(
    "hermes-command --json '{{\"intent\": \"profile_revert\", "
    '"profile": "instance", "rollout_id": <rollout_id>}}\''
)

_DISPOSE = "completion-dispose {issue} --project {project} "
#: The tail of every clear for a refusal the shared restart machinery
#: raises: the same code is raised by restart-stalled-lead, adopt-hooks
#: and restore-channel/rehome-lead, so the clear re-runs whichever one
#: refused (INFRA-561 correction b433f4cd packet 1).
_SAME_RESTART = (
    "re-run the same command (restart-stalled-lead, adopt-hooks or "
    "restore-channel)"
)
_RESUME = "account-switch resume --switch-id {switch_id}"

_REGISTERED: tuple[Refusal, ...] = (
    # -- completion barrier (INFRA-274) --------------------------------
    Refusal(
        "undispositioned_residuals",
        "the issue merged but has blocking completion residuals no "
        "disposition covers, so it cannot reach Done",
        _cmd(
            _DISPOSE + "--disposition <same_scope|new_scope|obsolete> "
            "--decided-by <name>"
        ),
    ),
    Refusal(
        "follow_up_required",
        "a new_scope disposition must name the follow-up issue that "
        "carries the residual work",
        _cmd(
            _DISPOSE + "--disposition new_scope --decided-by <name> "
            "--follow-up-issue <issue_id> --follow-up-title <title> "
            "--follow-up-priority <priority> --follow-up-node <node_id>"
        ),
    ),
    Refusal(
        "evidence_required",
        "an obsolete disposition needs at least one evidence item",
        _cmd(
            _DISPOSE + "--disposition obsolete --decided-by <name> "
            "--evidence <key=value>"
        ),
    ),
    Refusal(
        "decider_required",
        "a disposition must name who decided it",
        _cmd(
            _DISPOSE + "--disposition <same_scope|new_scope|obsolete> "
            "--decided-by <name>"
        ),
    ),
    Refusal(
        "settle_unknown_issue",
        "settle, work park, work unpark or issue-release named an issue "
        "that is not admitted (to that project); nothing was written",
        RETRY_PREFIX + "correcting the issue id; to list admitted issues "
        "run " + _cmd("board"),
    ),
    Refusal(
        "residual_not_disposable",
        "settle obsoletes only stale blocking residuals with its single "
        "evidence note; live work (an open review, a started child, a "
        "reserved packet, an active claim, a live assignment or a "
        "submitted handoff) is refused by name and nothing is written",
        _cmd(
            _DISPOSE + "--disposition <same_scope|new_scope|obsolete> "
            "--decided-by <name>"
        ),
    ),
    # -- superseded issues (INFRA-570). Every refusal writes nothing. ----
    Refusal(
        "issue_in_active_cell",
        "a queued issue cannot be completed while its project has an "
        "active project cell (the cell may be dispatching it); nothing "
        "was written",
        _cmd(
            "issue complete {issue} --superseded-by <superseding_issue> "
            "--evidence <text>"
        ),
    ),
    Refusal(
        "superseded_by_invalid",
        "--superseded-by names no other admitted issue of the same "
        "project; nothing was written",
        RETRY_PREFIX + "correcting --superseded-by to the issue of the same "
        "project this one was folded into; to list issues run "
        + _cmd("board"),
    ),
    # -- candidate submission ------------------------------------------
    Refusal(
        "correction_binding_required",
        "the lease branch has an unresolved correction, so a submission "
        "must name the correction it implements",
        _cmd("issue submit {issue} --correction <correction_id>"),
    ),
    Refusal(
        "seat_runtime_thread_unavailable",
        "the channel's thread is a seat runtime cell, not a Codex task "
        "(usually a stale config/roles.yaml); no wake was registered and "
        "replay is safe",
        _cmd("--repo-root <daemon_checkout> issue submit {issue}"),
    ),
    # -- account-switch fence (INFRA-370/510) ---------------------------
    Refusal(
        "account_switch_in_progress",
        "the cell has an unfinished account switch, so dispatch, intake "
        "and rotation onto it are fenced until the switch completes or is "
        "abandoned",
        _cmd(_RESUME),
    ),
    Refusal(
        "adoption_uncertain",
        "the account switch wrote the destination credential but could "
        "not prove the seat adopted it; the switch stays open at "
        "store_adopted and the cell stays fenced (after one more "
        "successful seat turn, resume re-runs the proof; or abandon it)",
        _cmd(_RESUME),
    ),
    Refusal(
        "switch_in_progress",
        "the cell already has an open account switch; only one runs on a "
        "cell at a time",
        _cmd(_RESUME),
    ),
    Refusal(
        "rollback_pending",
        "a journaled account-switch rollback has no verified receipt yet; "
        "resume (or abandon) reconciles it first",
        _cmd(_RESUME),
    ),
    Refusal(
        "rollback_restore_failed",
        "the account-switch credential restore raised or did not read "
        "back; the intent stays durable and resume retries it",
        _cmd(_RESUME),
    ),
    Refusal(
        "superseded_by_hand_back",
        "the seat was handed back to its own account after this switch "
        "wrote its mirror; nothing can be continued or rolled back, and "
        "abandon closes the switch without touching a store",
        _cmd(
            "account-switch abandon --switch-id {switch_id} --by <name> "
            "--reason <why>"
        ),
    ),
    Refusal(
        "credential_write_pending",
        "a prior credential-store write for this switch is still running "
        "in its worker thread; nothing was written",
        RETRY_PREFIX + "that write settles (seconds), then run "
        + _cmd(_RESUME),
    ),
    # -- dashboard project write API (INFRA-560 slice B) ----------------
    Refusal(
        "invalid_request",
        "a dashboard JSON write's body (a project write or a task edit) is "
        "malformed, or names a missing, unknown or mistyped field; nothing "
        "was written",
        RETRY_PREFIX + "correcting the body: resend the same write with "
        "the fields its route documents (docs/infra-560-project-api-notes.md)",
    ),
    # -- live database guard (INFRA-482/536) ----------------------------
    Refusal(
        "live_schema_ahead",
        "the live schema is ahead of this runtime: a runtime activation "
        "has migrated but not yet flipped runtimes/ACTIVE; no operator "
        "action is needed while it is in progress",
        RETRY_PREFIX + "the in-progress runtime activation flips ACTIVE "
        "(a few seconds); only if it persists: "
        + _cmd("runtime-activate --apply"),
    ),
    Refusal(
        "activation_ambiguous",
        "a merge's runtime activation is ambiguous: nothing proved which "
        "runtime is live after it (the applier exited without a terminal "
        "record, or neither the new nor the restored runtime reported "
        "healthy), and nothing retries it on its own (INFRA-613)",
        _cmd("runtime-activate --apply --merge-sha {merge_sha}"),
        operator_action=(
            "re-attempting the activation from checkouts/<sha> "
            "(docs/operations/runtime-reattempt.md), which restarts the fleet"
        ),
    ),
    Refusal(
        "config_root_unresolved",
        "no config root could be resolved: no --repo-root, no "
        "HARNESS_CONFIG_ROOT, no installed launcher naming one, and the "
        "cwd is not a primary checkout holding config/projects.yaml",
        _cmd("env"),
    ),
    Refusal(
        "live_schema_differs",
        "the live schema differs from the active runtime's migrations; "
        "during a runtime activation this is transient",
        RETRY_PREFIX + "any in-progress runtime activation flips ACTIVE "
        "(a few seconds); only if it persists: "
        + _cmd("runtime-activate --apply"),
    ),
    Refusal(
        "live_runtime_identity_unavailable",
        "runtimes/ACTIVE is missing or unreadable, so no code may open the "
        "live database as its active runtime",
        _cmd("runtime-activate"),
    ),
    Refusal(
        "sidecar_drifted",
        "restore-channel (or rehome-lead) would re-capture the trust "
        "anchor, but the active runtime's harness-control sidecar files no "
        "longer match the content hashes runtime-activate recorded for "
        "that generation; nothing was anchored, configured or relaunched. "
        "Re-activating re-seals whatever bytes are currently on disk as "
        "the operator's deliberate decision -- it does not clean the "
        "drift. For a clean sidecar, remove runtimes/<sha> first so "
        "activation rebuilds it, or activate a different sha; then "
        "re-run the restore",
        _cmd("runtime-activate"),
    ),
    Refusal(
        "candidate_code_live_state",
        "code outside the active runtime (a worktree or candidate) may "
        "not open deployed state",
        RETRY_PREFIX + "re-running the same command through the installed "
        "launcher <state_dir>/bin/hermes-orchestrator, or against a "
        "disposable --state-dir",
    ),
    Refusal(
        "stale_runtime_copy",
        "this code bundles fewer migrations than the database records, so "
        "it cannot know the schema it would read or write",
        RETRY_PREFIX + "re-running the same command through the ACTIVE "
        "launcher <state_dir>/bin/hermes-orchestrator",
    ),
    # -- stuck states derived by explain.derive_next --------------------
    Refusal(
        "settlement_failed_after_merge",
        "a merge was attempted and its settlement failed; the merge "
        "outcome must be reconciled before anything else moves",
        _cmd(
            "merge-reconcile --project {project} --issue {issue} "
            "--event {event} --pr {pr} --resolve"
        ),
    ),
    Refusal(
        "project_paused",
        "the project is paused, so its queued issues are not dispatched; "
        "a pause is an operator decision, lifted only on operator "
        "instruction",
        _cmd(
            'hermes-command --json \'{{"intent": "resume", '
            '"project_key": "{project}"}}\''
        ),
        operator_action="resume",
    ),
    # INFRA-601 correction 62e69fab packet 4: packet reservation's own
    # refusal (``packet_admission.reservation_guard_in``) -- nothing was
    # written; the reservation succeeds once the waiting work binds.
    Refusal(
        "correction_share_full",
        "the work graph selection deferred this correction packet for the "
        "correction share: correction packets may take only part of the "
        "free worker slots while other ready work waits, so reserving it "
        "would take a slot the waiting work was given",
        RETRY_PREFIX + "the waiting work named in the refusal binds a "
        "worker (see `" + _cmd("work-graph show --project {project}") + "`)",
    ),
    Refusal(
        "admission_parked",
        "the issue's admission is blocked or paused (a Coordinator or "
        "operator parked it); the hermes-command retry returns it to "
        "queued, only on operator instruction",
        _cmd(
            'hermes-command --json \'{{"intent": "retry", '
            '"issue_id": "{issue}"}}\''
        ),
        operator_action="retry",
    ),
    Refusal(
        "admission_work_parked",
        "a work park operator hold keeps the issue paused; nothing "
        "dispatches or offers it until work unpark, only on operator "
        "instruction",
        _cmd("issue unpark {issue}"),
        operator_action="work unpark",
    ),
    Refusal(
        "review_blocked",
        "the review is blocked: a merge-refused park, a merge-precondition "
        "block (draft, head moved, not mergeable, base or branch mismatch) "
        "or an implementer-provenance block; merge-settle --review, which "
        "performs the merge, is the Merger's decision, after the cause is "
        "fixed",
        _cmd("merge settle --project {project} --review {review}"),
        operator_action="merge-settle",
        decider="Merger",
    ),
    # -- lost work (INFRA-592) -----------------------------------------
    Refusal(
        "lost_work_suspected",
        "startup reconciliation found the issue's checkout missing and "
        "could not prove every head its lease recorded is on the remote "
        "branch; only this issue is held (a gating decision whose id is "
        "the finding id), admission stays open",
        _cmd(
            "worktree-restore --project {project} --issue {issue} "
            "--finding {decision_id}"
        ),
    ),
    Refusal(
        "lost_work_finding_stale",
        "worktree-restore named a finding that is not the pending "
        "lost-work hold of the issue's live lease (unknown id, another "
        "issue, a superseded lease, or already resolved while the "
        "checkout is missing again); nothing was written",
        RETRY_PREFIX + "reading the current finding id from "
        + _cmd("explain issue {issue}")
        + " (a missing checkout is re-raised by the next daemon start)",
    ),
    Refusal(
        "lost_work_restore_failed",
        "worktree-restore could not recreate the checkout through the "
        "managed worktree path: git failed (the remote could not be "
        "reached to fetch the branch or to prove it absent, or another "
        "checkout holds the branch), or a directory that is not a "
        "registered worktree of the repo (or is registered but on the "
        "wrong branch) already stands at the lease path, or the lease is "
        "in reviewer custody with a submitted candidate still under "
        "review and the branch is gone; a branch gone both locally and "
        "on the remote when the lease is in builder custody is NOT this "
        "refusal (the checkout is started fresh from the integration "
        "branch); nothing was written and the hold stays",
        RETRY_PREFIX + "the git failure in the detail is fixed (the "
        "remote reachable again, or the holding checkout named in the "
        "detail released as its hint says), or the directory at the "
        "lease path named in the detail is moved aside, or (reviewer "
        "custody) the review settles and the custodian automatically "
        "returns the writer to the builder, then run "
        + _cmd(
            "worktree-restore --project {project} --issue {issue} "
            "--finding {decision_id}"
        ),
    ),
    Refusal(
        "lost_work_path_not_derived",
        "the lease's registered path is not the derived issue checkout "
        "path, and no worktree already sits there, correctly, on the "
        "lease's branch; the managed worktree path can only confirm an "
        "existing correct checkout at a non-derived path, never create "
        "one there; nothing was written and the hold stays",
        RETRY_PREFIX + "an operator creates a git worktree at the exact "
        "path named in the detail, on the branch named in the detail, "
        "then run "
        + _cmd(
            "worktree-restore --project {project} --issue {issue} "
            "--finding {decision_id}"
        ),
    ),
    Refusal(
        "operator_decision_pending",
        "a pending operator decision (INFRA-563: for example a "
        "graph_blocked Coordinator escalation) holds the issue open; "
        "only the operator's answer through apply_operator_decision "
        "clears it",
        _cmd(
            'hermes-command --json \'{{"intent": "apply_operator_decision", '
            '"decision_id": "{decision_id}", '
            '"status": "<approved|rejected>", "answer": "<answer>", '
            '"source_message": "<message>"}}\''
        ),
        operator_action="answer",
    ),
    Refusal(
        "binding_renewal_required",
        "a roadmap alias bound to the issue is parked on 'scope changed; "
        "explicit binding renewal required' and the automatic renewal "
        "refused (a real scope change, widened claims or a changed "
        "completion policy); an explicit work-graph bind at the binding's "
        "current revision, after checking the new scope, renews it "
        "(INFRA-563 correction e8be1591 packet 3)",
        _cmd(
            "graph bind --node-id {node} --execution-node issue:{issue} "
            "--completion {completion} --expected-revision {revision}"
        ),
        operator_action="bind",
        decider="Coordinator",
    ),
    # -- ci-repair-escalate finding append (INFRA-550) ------------------
    Refusal(
        "correction_changed",
        "the open correction was acknowledged, appended to or resolved "
        "between the escalation's read and its write; nothing was written",
        RETRY_PREFIX + "re-reading the correction: run "
        + _cmd(
            "merge ci-repair escalate --project {project} --merge-sha <merge> "
            "--reason <finding>"
        ),
    ),
    Refusal(
        "correction_reserved_by_candidate",
        "a replacement candidate already holds the correction's "
        "reservation, so appending would move the correction under a "
        "candidate built against the old payload; nothing was written",
        RETRY_PREFIX + "that candidate's review settles; raise the finding "
        "on its review, or escalate the merge it produces with "
        + _cmd(
            "merge ci-repair escalate --project {project} --merge-sha <merge> "
            "--reason <finding>"
        ),
    ),
    Refusal(
        "correction_closed",
        "the merge's correction is resolved or superseded, so nothing "
        "appends to it; the refusal detail names the successor merge or "
        "the replacement candidate still in review",
        RETRY_PREFIX + "reading the named successor: a failing successor "
        "merge takes "
        + _cmd(
            "merge ci-repair escalate --project {project} --merge-sha <successor> "
            "--reason <finding>"
        ),
    ),
    Refusal(
        "unknown_admission_state",
        "the admission row holds a state explain does not know; every "
        "IssueState value has its own branch, so the row was written "
        "outside QueueService (the column has no CHECK)",
        RETRY_PREFIX + "re-reading the row with "
        + _cmd("explain issue {issue}"),
    ),
    Refusal(
        "development_without_claim",
        "the admission says in_development but nothing works the issue: "
        "no work claim and no unresolved correction; issue-requeue returns "
        "it to queued, and refuses (writing nothing) if any work is live",
        _cmd("issue requeue --project {project} --issue {issue}"),
    ),
    Refusal(
        "review_without_wake",
        "the admission says review but no open candidate wake or live "
        "verdict exists; a wake is one per (project, status, candidate "
        "sha), so only a NEW candidate re-arms review (an empty commit is "
        "fine); candidate submit still needs exactly one open pull request "
        "for the lease branch at intake",
        RETRY_PREFIX + "pushing a new commit to the issue's lease branch "
        "(the same sha cannot re-arm; an empty commit is fine), then run "
        + _cmd("issue submit {issue}"),
    ),
    Refusal(
        "not_in_work_graph",
        "a queued admission with no issue node; the graph derives a node "
        "for EVERY admitted_issues row of the project, so this only shows "
        "when an admission lands between explain's graph snapshot and its "
        "admissions read (two statements on one read-only connection)",
        RETRY_PREFIX + "re-reading the issue with "
        + _cmd("explain issue {issue}"),
    ),
    # -- worktree reclaim (INFRA-610) -----------------------------------
    Refusal(
        "worktree_reclaim_stuck",
        "a requested worktree reclaim has failed repeatedly; the lease "
        "keeps its checkout and the automatic attempt keeps backing off. "
        "The reason names the typed cause (for example "
        "no_retention_evidence: the branch has commits neither pushed nor "
        "bundled; git_link_missing: the checkout lost its .git link while "
        "its issue is not done; unlinked_dirty: a checkout with no .git "
        "link and no registration holds files its branch head does not "
        "recreate; git_link_repair_failed: git still registers the "
        "checkout but its .git link could not be recreated and proven; "
        "no_head_evidence: neither .git link nor registration, and the "
        "lease has no branch or the local branch is gone; archive_failed; "
        "remove_refused)",
        RETRY_PREFIX + "the named cause is fixed (push or bundle the "
        "branch, finish the issue, free the path; unlinked_dirty: copy "
        "out or delete the files the checkout holds beyond its branch "
        "head; git_link_repair_failed: run git worktree repair <path> "
        "from the main checkout until git status works inside it; "
        "no_head_evidence: recreate the local branch at the checkout's "
        "commit, e.g. git branch <branch> <remote>/<branch>); then "
        + _cmd("worktree-cleanup --project {project} --ignore-backoff"),
    ),
    # -- project archive (INFRA-615) ------------------------------------
    Refusal(
        "active_work",
        "project archive refused with zero writes: the project still has "
        "an open Harness pull request or running work (a non-terminal "
        "issue, an active claim, a worktree lease, a started child, a "
        "pending wake, a packet, a review or a settlement); an idle live "
        "seat never blocks and is not stopped by archive",
        RETRY_PREFIX + "each blocker clears: `"
        + _cmd("project archive {project} --json")
        + "` lists every one under blockers (and archives once none "
        "remain), `" + _cmd("explain issue <issue_id>") + "` names the "
        "next step of the issue each belongs to, and a queued or blocked "
        "issue is cancelled in Linear or settled with `"
        + _cmd("issue complete <issue_id> --evidence <reason>")
        + "`; then " + _cmd("project archive {project}"),
    ),
    # -- operator memory writes (INFRA-618 slice 1) ----------------------
    Refusal(
        "memory_over_cap",
        "memory write refused with zero writes: the text is longer than "
        "the per-file cap of 6,000 characters",
        RETRY_PREFIX + "shortening the text under the cap (fold or drop "
        "Inbox lines first; Rules, Facts and Patterns are kept), then "
        + _cmd("memory write --role <role> --file <path>"),
    ),
    Refusal(
        "memory_sections_invalid",
        "memory write refused with zero writes: the text does not carry "
        "the fixed sections ## Rules, ## Facts, ## Patterns and ## Inbox "
        "exactly once each, in that order",
        RETRY_PREFIX + "restoring the four section headings (`"
        + _cmd("memory show --role <role>")
        + "` prints the current file, or the empty template), then "
        + _cmd("memory write --role <role> --file <path>"),
    ),
    Refusal(
        "memory_repo_unavailable",
        "memory write refused with zero writes: the config root cannot "
        "take a commit now -- it is not a git work tree, is on a detached "
        "HEAD, has a merge, rebase, cherry-pick or revert in progress, or "
        "has no git identity",
        RETRY_PREFIX + "fixing the named condition in the config checkout "
        "(check out a branch, finish or abort the operation, or set "
        "user.name and user.email), then "
        + _cmd("--repo-root <config_root> memory write --role <role> "
               "--file <path>"),
    ),
    Refusal(
        "memory_commit_failed",
        "memory write refused with zero writes: git failed while "
        "committing the file (for example a held index.lock or a failing "
        "hook), and the previous file content was restored",
        RETRY_PREFIX + "clearing the git failure named in the detail, then "
        + _cmd("memory write --role <role> --file <path>")
        + " (the same text converges: a replay writes and commits once)",
    ),
    # -- issue-requeue refusals (INFRA-544 correction 85b5532d) ---------
    Refusal(
        "requeue_live_claim",
        "an active work claim still holds the issue, so it is not orphaned; "
        "if nothing is running, issue-release releases the idle claim (it "
        "refuses, typed, while a child or other live work holds the issue)",
        _cmd("issue release --project {project} --issue {issue} --reason <why>"),
    ),
    Refusal(
        "requeue_live_lease",
        "the issue's worktree lease is reclaiming: its checkout is being "
        "removed (an active or checkpointed lease does not refuse, "
        "target-issue reattaches it)",
        RETRY_PREFIX + "the reclaim finishes; to see the lease run "
        + _cmd("explain issue {issue}"),
    ),
    Refusal(
        "requeue_process_active",
        "a registry-active process runs inside the issue's checkout, so "
        "its writer may still act",
        RETRY_PREFIX + "the process exits or its process lease is "
        "stopped; to see the checkout run " + _cmd("explain issue {issue}"),
    ),
    Refusal(
        "requeue_live_assignment",
        "a published (unacknowledged) or acknowledged lead assignment is "
        "still live for the issue; if nothing is running, issue-release "
        "releases the idle assignment (it refuses, typed, while a child or "
        "other live work holds the issue)",
        _cmd("issue release --project {project} --issue {issue} --reason <why>"),
    ),
    Refusal(
        "requeue_live_packet",
        "a planned, reserved or returned subagent packet of the issue is "
        "not yet settled",
        RETRY_PREFIX + "the packet is accepted, rejected or failed by its "
        "lead",
    ),
    Refusal(
        "requeue_live_child",
        "a reserved or started child execution is still running a packet "
        "of the issue",
        RETRY_PREFIX + "the child execution completes",
    ),
    Refusal(
        "requeue_unresolved_correction",
        "the issue has an unresolved correction on its lease branch; its "
        "rework continues through the correction, not the queue",
        _cmd("issue submit {issue} --correction <correction_id>"),
    ),
    Refusal(
        "requeue_candidate_wake_pending",
        "a submitted candidate of the issue is still awaiting review",
        RETRY_PREFIX + "the review settles; to see it run "
        + _cmd("explain issue {issue}"),
    ),
    Refusal(
        "requeue_review_open",
        "a non-terminal review of the issue is still open",
        RETRY_PREFIX + "the review reaches a terminal state; to see it run "
        + _cmd("explain issue {issue}"),
    ),
    Refusal(
        "requeue_work_node_active",
        "a roadmap work node bound to the issue is running or blocked",
        RETRY_PREFIX + "the bound node leaves running/blocked; to see it "
        "run " + _cmd("graph show --project {project}"),
    ),
    Refusal(
        "requeue_ci_repair_wake",
        "a CI-repair wake is still pending on the issue's lease branch",
        RETRY_PREFIX + "the CI repair lands or is dispositioned; to see it "
        "run " + _cmd("explain issue {issue}"),
    ),
    Refusal(
        "requeue_ci_repair_custody",
        "a CI-repair custody is still accepting or finalizing on the "
        "issue's lease branch",
        RETRY_PREFIX + "the custody settles; to see it run "
        + _cmd("explain issue {issue}"),
    ),
    Refusal(
        "requeue_issue_not_in_development",
        "issue-requeue acts only on an in_development issue, and this one "
        "is in another state",
        _cmd("explain issue {issue}"),
    ),
    Refusal(
        "requeue_issue_state_changed",
        "the issue left in_development inside issue-requeue's "
        "compare-and-set, so nothing was written",
        RETRY_PREFIX + "re-running the same command, after re-reading the "
        "issue with " + _cmd("explain issue {issue}"),
    ),
    # -- issue-release (INFRA-594) --------------------------------------
    Refusal(
        "issue_release_live_execution",
        "a live execution is on the issue (a started child, a nonterminal "
        "subagent packet, or a registry-active process in its checkout), "
        "so its claim and assignment are not idle; the payload's held_by "
        "names issue-requeue's holder code; nothing was written",
        RETRY_PREFIX + "the execution completes or is stopped; to see it "
        "run " + _cmd("explain issue {issue}"),
    ),
    Refusal(
        "issue_release_live_work",
        "work other than an idle claim, assignment or lease holds the "
        "issue (an open review or candidate wake, an unresolved "
        "correction, an active work node or a CI repair), and releasing "
        "would strand it; the payload's held_by and clear name the "
        "holder; nothing was written",
        RETRY_PREFIX + "the holder settles; to see it run "
        + _cmd("explain issue {issue}"),
    ),
    Refusal(
        "issue_release_checkout_worked",
        "the issue's leased checkout may hold work (a dirty tree, or a HEAD "
        "not on the remote integration or lane branch, or git could not "
        "prove either), and releasing would hand it to the custodian for "
        "removal; the payload's why and path name it; nothing was written",
        RETRY_PREFIX + "the work is committed and pushed to the lane branch "
        "(then re-run the same issue-release), or reattach the lane to a "
        "Builder with `"
        + _cmd(
            "target-issue {issue} --project {project} --cell <cell> "
            "--session <session> --instruction <text>"
        )
        + "`",
    ),
    Refusal(
        "issue_release_not_releasable",
        "issue-release releases only a queued or in_development issue; "
        "this one is in review, QA, post-merge acceptance, paused, blocked "
        "or done",
        _cmd("explain issue {issue}"),
    ),
    Refusal(
        "issue_release_state_changed",
        "a holder issue-release read changed inside its own "
        "compare-and-set, so the whole release rolled back and nothing "
        "was written",
        RETRY_PREFIX + "re-reading the issue with `"
        + _cmd("explain issue {issue}")
        + "`, then re-running the same issue-release",
    ),
    # -- jobs migrate-launchd (INFRA-559) -------------------------------
    Refusal(
        "jobs_config_invalid",
        "config/jobs.yaml exists but does not validate, so no entry was "
        "merged into it and nothing was written",
        RETRY_PREFIX + "fixing the field the detail names in "
        "config/jobs.yaml, then re-run "
        + _cmd("tools jobs migrate-launchd --dry-run"),
    ),
    Refusal(
        "launchd_plist_unsupported",
        "a launch-agent plist is unreadable, has no ProgramArguments, a "
        "schedule other than StartInterval or a daily Hour/Minute, or a "
        "secret-looking environment key; nothing was written",
        RETRY_PREFIX + "moving that job into config/jobs.yaml by hand and "
        "retiring its plist, then re-run "
        + _cmd("tools jobs migrate-launchd --dry-run"),
    ),
    Refusal(
        "jobs_entry_conflict",
        "config/jobs.yaml already has a different entry for the job the "
        "plist would become; nothing was written",
        RETRY_PREFIX + "removing or reconciling that entry in "
        "config/jobs.yaml, then re-run "
        + _cmd("tools jobs migrate-launchd --dry-run"),
    ),
    Refusal(
        "launchctl_bootout_failed",
        "launchctl could not prove a label unloaded (print or bootout "
        "failed, hung or could not run) or its plist could not be moved; "
        "config/jobs.yaml is not written; labels retired earlier are in "
        "<state_dir>/jobs/launchd-retired/, and that plist and every later "
        "one are left in place",
        _cmd("tools jobs migrate-launchd --apply"),
        operator_action="migrate-launchd",
    ),
    Refusal(
        "jobs_config_root_unproven",
        "--repo-root is not the config root the installed launcher (its "
        "PROJECT= line, which the daemon loads) names; nothing was run, "
        "moved or written; config_root is the root `env` reports",
        _cmd("--repo-root {config_root} tools jobs migrate-launchd --dry-run"),
        operator_action="migrate-launchd",
    ),
    # INFRA-559 follow-up: split from ``jobs_config_root_unproven`` --
    # each of these three has its own working clear, and re-running
    # ``migrate-launchd`` with the SAME arguments (the old, single
    # clear) does not clear either of them.
    Refusal(
        "jobs_launcher_unrendered",
        "the installed launcher has no PROJECT= line at all (never "
        "rendered, or rendered before the config root was known), so "
        "the daemon's config root cannot be compared to --repo-root; "
        "nothing was run, moved or written",
        RETRY_PREFIX + "re-rendering the launcher for the real config "
        "root, then re-run "
        + _cmd(
            "tools deploy install --config-repo {requested_root} --binary "
            "<binary> --service-state-dir <state_dir> --log-dir "
            "<log_dir> --rendered-dir <rendered_dir> --launch-agents-dir "
            "<launch_agents_dir> --uid <uid> --execute"
        ),
        operator_action="deploy-install",
    ),
    Refusal(
        "jobs_config_dir_missing",
        "the installed launcher's PROJECT= line already names --repo-root "
        "as the daemon's config root, but that root has no config/ "
        "directory yet; nothing was run, moved or written",
        RETRY_PREFIX + "creating {config_root}/config, then re-run "
        + _cmd("--repo-root {config_root} tools jobs migrate-launchd --dry-run"),
        operator_action="migrate-launchd",
    ),
    # -- Codex thread/read -32600 (split by what is observable) ---------
    Refusal(
        "thread_read_archived",
        "thread/read answered -32600 'is archived': the thread was "
        "archived; the owning channel's thread/resume unarchives it once "
        "(codex_merger) before its next turn",
        RETRY_PREFIX + "the owning channel's next thread/resume unarchives "
        "the thread, then re-run the same command",
    ),
    Refusal(
        "thread_read_not_loaded",
        "thread/read answered -32600 'not loaded'/'not found': the thread "
        "is not loaded in this App Server (a desktop-owned thread answers "
        "this to a standalone read even while healthy); a seat-runtime "
        "thread is typed seat_runtime_thread_unavailable instead",
        RETRY_PREFIX + "the owning desktop/App Server loads the thread "
        "(its next turn or thread/resume), then re-run the same command",
    ),
    Refusal(
        "thread_read_rejected_unknown",
        "thread/read answered -32600 with no message, or one that says "
        "neither 'is archived' nor 'not loaded'/'not found': the cause is "
        "not observable from the error",
        RETRY_PREFIX + "inspecting the thread's owner (its channel binding "
        "and the lead's Codex thread tools); to see the issue run "
        + _cmd("explain issue {issue}"),
    ),
    # -- work add (INFRA-546). A validation refusal (unknown project, no
    # Linear team, invalid input, unknown reference, reused key, terminal
    # replay) writes nothing; graph_refused, linear_pending,
    # linear_rejected and admission_refused leave the earlier steps
    # committed, and a re-run of the same command resumes from them. ----
    Refusal(
        "work_add_unknown_project",
        "work add named a project that is not registered in "
        "config/projects.yaml",
        RETRY_PREFIX + "correcting --project to a registered project key, "
        "then re-run the command",
    ),
    Refusal(
        "work_add_no_linear_team",
        "the project has no Linear team routed in config/linear.yaml, so "
        "work add cannot create its issue",
        RETRY_PREFIX + "the project's linear_team is routed in "
        "config/linear.yaml, then re-run the same command",
    ),
    Refusal(
        "work_add_invalid_input",
        "a work add field is malformed (title, description, priority or "
        "--key); the detail names the field",
        RETRY_PREFIX + "correcting the named field, then re-run the command",
    ),
    Refusal(
        "work_add_unknown_reference",
        "--after or --parent names neither an issue nor a task of the "
        "project's graph (or an issue several of its nodes carry)",
        RETRY_PREFIX + "naming an issue or node the project's graph holds; "
        "to list them run " + _cmd("graph show --project {project}"),
    ),
    Refusal(
        "work_add_key_reused",
        "the idempotency key was already used for a different work add "
        "request",
        RETRY_PREFIX + "choosing a new --key (or re-running the original "
        "input unchanged)",
    ),
    Refusal(
        "work_add_graph_refused",
        "the task graph refused a step (task_edit_code names why, e.g. the "
        "new node was edited between runs); earlier steps stay committed",
        RETRY_PREFIX + "resolving the task_edit_code; to see the node run "
        + _cmd("graph show --project {project}"),
    ),
    Refusal(
        "work_add_linear_pending",
        "the Linear issue create is journaled but has not completed (a "
        "transport error or lost response); no second issue is ever created",
        RETRY_PREFIX + "Linear is reachable, then re-run the same command: "
        "it adopts the issue by its fixed id",
    ),
    Refusal(
        "work_add_linear_rejected",
        "Linear rejected the issue create; the node stays local-only and "
        "unadmitted",
        RETRY_PREFIX + "fixing the cause in the error, then re-run the same "
        "command: the same key journals a fresh Linear create for the same "
        "node",
    ),
    Refusal(
        "work_add_replay_terminal",
        "identical input with no --key matches work already added whose "
        "issue is Done or cancelled, so it is neither replayed nor added "
        "again",
        RETRY_PREFIX + "choosing to add it again: re-run with an explicit "
        "--key",
    ),
    Refusal(
        "work_add_admission_refused",
        "the Linear issue exists but its admission or node binding was "
        "refused (the message says why)",
        RETRY_PREFIX + "resolving the admission conflict; to see the issue "
        "run " + _cmd("explain issue {issue}"),
    ),
    # -- work park / unpark (INFRA-569) ----------------------------------
    Refusal(
        "work_park_live_work",
        "work park holds only queued or idle in_development work; the "
        "issue has live work (a started child, a reserved packet, an open "
        "review or candidate wake, an unresolved correction, a managed "
        "process in its checkout, an active work node or a CI repair); "
        "the payload's held_by names issue-requeue's holder code",
        RETRY_PREFIX + "the live work settles; to see the holder run "
        + _cmd("explain issue {issue}"),
    ),
    Refusal(
        "work_unpark_redispatch_refused",
        "work unpark requeued the issue but could not compose its fresh "
        "assignment on the kept worktree lease (no active claim, no "
        "current session on the claim's cell, or targeting refused); the "
        "issue stays queued and automatic dispatch skips a leased issue",
        _cmd(
            "issue claim {issue} --project {project} --cell <cell> "
            "--session <session> --instruction <text>"
        ),
    ),
    Refusal(
        "work_park_not_parkable",
        "work park holds only queued or in_development work; the issue is "
        "in review, QA, post-merge acceptance, done or blocked",
        RETRY_PREFIX + "the issue returns to queued or in_development; to "
        "see its next step run " + _cmd("explain issue {issue}"),
    ),
    Refusal(
        "work_unpark_not_parked",
        "work unpark releases only a paused issue, and this one is not "
        "paused",
        NO_ACTION_PREFIX + "the issue is not held by a park, so there is "
        "nothing to release",
    ),
    # -- tell / seat-state addressing (INFRA-546) ------------------------
    Refusal(
        "seat_alias_unknown",
        "SEAT does not name any live lead seat: no exact session id, "
        "project:lane, lane, profile alias or project key resolves to an "
        "active cell -- nothing was written",
        RETRY_PREFIX + "naming a live seat; to list the live seats run "
        + _cmd("board"),
    ),
    Refusal(
        "seat_alias_ambiguous",
        "SEAT names more than one live project cell -- nothing was "
        "written; add --project or use the project:lane form",
        RETRY_PREFIX + "naming one seat as project:lane; to list the live "
        "seats run " + _cmd("board"),
    ),
    # -- instruction text (tell, lead-instruct, work add; INFRA-546) -----
    Refusal(
        "empty_text",
        "the instruction text is empty after stripping whitespace -- "
        "nothing was sent",
        RETRY_PREFIX + "writing the instruction: re-run with non-empty text",
    ),
    Refusal(
        "text_too_long",
        "the instruction text is over the 8000-character limit; it is "
        "stored whole or refused, never truncated -- nothing was sent",
        RETRY_PREFIX + "shortening the text to at most 8000 characters",
    ),
    # -- post-merge A/B comparison (INFRA-551) --------------------------
    Refusal(
        "post_merge_ab_attempts_exhausted",
        "the post-merge A/B comparison of the newest merged head errored "
        "(crashed, timed out, or printed no regression JSON) on every "
        "allowed attempt, so the harness stopped retrying it; an errored "
        "run is never a regression",
        _cmd("post-merge-ab-retry --project {project} --merge-sha {merge_sha}"),
    ),
    Refusal(
        "post_merge_ab_not_configured",
        "the project declares no post_merge_ab comparison, so there is no "
        "A/B run to retry",
        RETRY_PREFIX + "post_merge_ab is configured for the project in "
        "config/projects.yaml and the runtime carrying it is active",
    ),
    Refusal(
        "post_merge_ab_not_exhausted",
        "the named merge has no exhausted post-merge A/B comparison (it "
        "is not the newest merged head, is still being retried, or "
        "already has a pass or regression), so a retry grant would change "
        "nothing",
        RETRY_PREFIX + "the merge's A/B attempts are exhausted (the daemon's "
        "ci-settle report then names it with post_merge_ab_attempts_exhausted)",
    ),
    # -- self-healing merger/channel observation misses (INFRA-561) -----
    Refusal(
        "no_owner",
        "the merger's owner-routed activity probe found no live owner "
        "(or no readable owner snapshot) for the channel's thread on "
        "this one attempt; a transient read miss during the channel's "
        "own catch-up loop, never proof the candidate or channel is bad "
        "(Codex channel recovery, codex_merger.py ChannelRecoveryRefused). "
        "The merger session also answers no_owner when no owner probe is "
        "wired, or it has no database/event store: that is a runtime "
        "composition gap, and no retry clears it",
        RETRY_PREFIX + "the channel's own periodic recovery pass re-reads "
        "owner state and retries automatically -- no operator or agent "
        "command clears this (an unwired owner probe or a missing "
        "database/event store never clears by retry: report it as a "
        "runtime defect)",
    ),
    Refusal(
        "owner_unreadable",
        "the channel recovery re-read could not read the owner's "
        "transcript this attempt (MERGER_ORDINARY_REASONS, INFRA-380)",
        RETRY_PREFIX + "the channel's own periodic recovery pass re-reads "
        "it and retries automatically -- no operator or agent command "
        "clears this",
    ),
    Refusal(
        "owner_stale_entry",
        "the channel recovery re-read still found the same stale queue "
        "entry that triggered recovery (MERGER_ORDINARY_REASONS, "
        "INFRA-380)",
        RETRY_PREFIX + "the channel's own periodic recovery pass re-reads "
        "it and retries automatically -- no operator or agent command "
        "clears this",
    ),
    Refusal(
        "queue_lease_inconsistent",
        "a pending wake's worktree lease writer does not (yet) match "
        "the channel's own identity (writer_role/thread/generation); "
        "the channel's own normal lease transfer, not this check, "
        "assigns it; or the lease still holds an earlier, superseded "
        "candidate sha",
        RETRY_PREFIX + "the worktree lease transfers to this channel's "
        "identity through the ordinary claim/lease flow",
    ),
    Refusal(
        "abandon_conflict",
        "a ci-repair custody row was concurrently mutated between "
        "abandon's read and its compare-and-set write (a defensive "
        "branch: the database's BEGIN IMMEDIATE isolation makes this "
        "unreachable in practice)",
        RETRY_PREFIX + "re-reading the custody row's current state, then "
        "retrying the same abandon",
    ),
    # -- account/credential identity audits (INFRA-561) ------------------
    Refusal(
        "alias_unbound",
        "the alias has no UUID-carrying verified binding (a canonical "
        "alias never verified, or a seat alias with only legacy "
        "bindings); nothing binds it implicitly",
        _cmd(
            "account-switch verify-account --kind <seat|canonical> "
            "--alias <alias>"
        ),
    ),
    Refusal(
        "alias_reassigned",
        "the alias's durable binding names a different account than its "
        "store now verifies as; only an explicit, journaled reassignment "
        "rebinds it",
        _cmd(
            "account-switch verify-account --kind canonical "
            "--alias <alias> --reassign --reason <reason>"
        ),
        operator_action="reassign",
    ),
    Refusal(
        "account_identity_unavailable",
        "the role's login artifact (or a fresh native probe) names no "
        "account (.claude.json oauthAccount.accountUuid, or an "
        "unresolved real identity); a switch never fabricates an "
        "identity",
        RETRY_PREFIX + "logging in under the login artifact's own config "
        "directory (an interactive claude session), then run "
        + _cmd(
            "account-switch verify-account --kind <seat|canonical> "
            "--alias <alias>"
        ),
    ),
    Refusal(
        "source_identity_unverified",
        "the renewal source's alias binding or login artifact does not "
        "yet prove an account identity (never bound, no login artifact, "
        "or a binding with no UUID)",
        _cmd(
            "account-switch verify-account --kind <seat|canonical> "
            "--alias <alias>"
        ),
    ),
    Refusal(
        "source_identity_changed",
        "the renewal source's login artifact now names a different "
        "account than its durable binding (a reassigned canonical "
        "alias, a changed seat login, or a moved config directory); "
        "renewal never mirrors an unverified identity; only a canonical "
        "alias whose cause is alias_reassigned needs an operator",
        _cmd(
            "account-switch verify-account --kind <seat|canonical> "
            "--alias <alias>"
        )
        + " (for the drift causes, retry the renewal; for a canonical "
        "alias whose cause is alias_reassigned, add --reassign --reason "
        "<reason>, on operator instruction only)",
    ),
    Refusal(
        "seat_store_changed_by_login",
        "the seat's live credential store holds a complete credential "
        "written by a manual login, not by the switch; the switch is "
        "already settled (rebound or abandoned) and the store was left "
        "exactly as found",
        NO_ACTION_PREFIX + "the switch already settled by the manual login, "
        "and the store was left as the login wrote it",
    ),
    # -- lead restart / hooks adoption preconditions (INFRA-561) --------
    Refusal(
        "children_active",
        "a managed child of this lead is still active, so the shared "
        "restart machinery's child-first safety check (restart-stalled-"
        "lead, adopt-hooks, restore-channel/rehome-lead) refuses before "
        "claiming a restart",
        RETRY_PREFIX + "the active managed child finishes (or is stopped "
        "with `" + _cmd("child-stop --session <session> --child <id>")
        + "`), then " + _SAME_RESTART,
    ),
    Refusal(
        "restart_in_progress",
        "a concurrent restart attempt (restart-stalled-lead, adopt-hooks "
        "or restore-channel) for the same session already holds the "
        "restart claim",
        RETRY_PREFIX + "the concurrent attempt finishes (or its lease "
        "expires and is recovered), then " + _SAME_RESTART,
    ),
    Refusal(
        "not_stalled",
        "the corroborated stall detector found no stall for this lead; "
        "elapsed time alone is never enough, so restart-stalled-lead "
        "correctly refuses",
        NO_ACTION_PREFIX + "the lead is healthy, so it needs no restart; "
        "restart-stalled-lead acts once the detector corroborates a "
        "genuine stall",
    ),
    Refusal(
        "seat_is_stalled",
        "adopt-hooks' inverse stall check found the Seat IS "
        "corroborated stalled; a stalled lead is relaunched through "
        "restart-stalled-lead, never adopt-hooks",
        _cmd("restart-stalled-lead <cell>"),
    ),
    Refusal(
        "resume_command_unreadable",
        "reading the surface's stored resume command (cmux surface "
        "resume get, or the configured resume-prepare step) raised an "
        "error this attempt",
        RETRY_PREFIX + "the read succeeds again, then " + _SAME_RESTART,
    ),
    Refusal(
        "claim_lost",
        "a competing restart attempt (restart-stalled-lead, adopt-hooks "
        "or restore-channel) won the per-session restart claim (lease) "
        "during this attempt's resume preparation or read",
        RETRY_PREFIX + "the attempt that won the claim completes (or its "
        "lease itself expires and is recovered), then " + _SAME_RESTART,
    ),
    Refusal(
        "already_adopted",
        "hooks are already adopted for this Seat",
        NO_ACTION_PREFIX + "the hooks are already adopted for this Seat",
    ),
    # -- reviewer seat binding (INFRA-561) -------------------------------
    Refusal(
        "seat_unbound",
        "the project's reviewer cell has no active worker binding "
        "(never registered, or registered but not yet bound); the "
        "Merger's delivery and reviewer-seat bind/rotate's own "
        "precondition both name this; only reviewer-seat register "
        "creates the binding",
        _cmd(
            "reviewer-seat register --project {project} --session <session> "
            "--profile <profile>"
        ),
        operator_action="register",
        decider="Coordinator",
    ),
    Refusal(
        "seat_generation_stale",
        "the reviewer cell's active worker binding is at a different "
        "generation than the caller expected (a rotation or "
        "re-registration landed since), or register named an "
        "--expected-generation for a seat with no active registration",
        RETRY_PREFIX + "reading the seat's current active generation from "
        "the refusal detail, then re-run the same reviewer-seat "
        "register|bind|rotate --project {project} --session <session> "
        "--expected-generation <generation> (register with no active "
        "registration: omit --expected-generation)",
    ),
    # -- channel recovery (INFRA-561) -------------------------------------
    Refusal(
        "seat_not_alive",
        "restore-channel's live-seat proof failed: no live process "
        "resumes this exact session in a durable lead location, the "
        "one it found has no observable creation time to freeze, or "
        "the process table itself could not be read this attempt; "
        "restore-channel never relaunches a seat that is not running; "
        "when the detail says the process table could not be read, "
        "retry the same command first",
        _cmd("seat rotate --cell <cell>"),
    ),
    Refusal(
        "seat_unconfirmed",
        "restore-channel's no-respawn relink (INFRA-577) could not prove "
        "the lost seat's prior channel trust is this live process's: the "
        "binding has no classic-seat evidence, the session never "
        "registered a seat pid, or the live claude root is not the seat "
        "pid its last registration at the binding's generation recorded; "
        "trust is never carried to a different process or session, and "
        "nothing is written but the refusal's journal event. start-lane "
        "leaves a LIVE Reviewer seat alone and no command replaces one, so "
        "a Reviewer's clear quits the live process first",
        _cmd("seat rotate --cell <cell>")
        + " (a Reviewer seat: quit the live process the refusal names -- "
        "`kill <pid>` after `ps` still shows it -- then `"
        + _cmd("start-lane --project {project} --lane review")
        + "`)",
    ),
    # -- system hold / pull request publication (INFRA-561) --------------
    Refusal(
        "system_held",
        "the system is on hold (winddown phase/intent), so admission "
        "and automatic start/restart are gated off; a hold is an "
        "operator decision, lifted only on operator instruction",
        _cmd("system on --reason <reason>"),
        operator_action="resume",
    ),
    Refusal(
        "pull_request_publication_mismatch",
        "GitHub's own create response (or a proven discovery) named a "
        "pull request whose head/base/repository does not match what "
        "this publication requested; proven and permanent -- retrying "
        "the identical request cannot produce a different response. An "
        "owned, refused pull request with no follow-up candidate still "
        "holds the project's one-open-PR slot until it is resubmitted "
        "or closed",
        RETRY_PREFIX + "pushing a new commit to the issue's lease branch "
        "(the poisoned publication is never retried as-is). The pull "
        "request the refused create opened stays Harness-owned (INFRA-566: "
        "its number is journaled with the refusal), so when it is on the "
        "lease branch the new head adopts it -- nothing to close; only one "
        "GitHub opened on another branch must be closed first (find it with "
        "`gh pr list --base <base> --state open`, then `gh pr close <n>` -- "
        "while it stays open toward the base, a resubmission only parks as "
        "open_pull_request_occupied). Then run `"
        + _cmd("issue submit {issue}") + "`",
    ),
    Refusal(
        "foreign_pull_request_at_head",
        "a pull request no Harness record names (INFRA-532: not journaled "
        "by the publisher, not an aggregate or repair custody) is open or "
        "merged at this candidate's exact head and base; GitHub would 422 "
        "any create and the Harness never adopts, closes or comments on a "
        "pull request it did not open, so publication waits with no "
        "attempt counted. A pull request the Harness's own refused create "
        "opened is never this case (INFRA-566)",
        _cmd(
            "review withdraw --project {project} --issue {issue} "
            "--event {event} --sha {sha} --lease {lease} "
            "--writer-ref <writer_ref> --writer-generation <generation> "
            "--restored-head <restored_head> --reason <reason>"
        )
        + " (clears only a MERGED foreign pull request -- nothing is "
        "left to close; an OPEN one follows the lease branch, so "
        "withdrawing does not remove it and the block returns on the "
        "next submit: its author or the Coordinator closes it on GitHub "
        "with 'gh pr close <n>' instead, then the daemon publishes this "
        "candidate by itself)",
        decider="Coordinator",
    ),
    # INFRA-561 correction b433f4cd packet 3: the live-hit pending codes
    # the exact-value ranking surfaced (docs/infra-561-batch1-notes.md).
    Refusal(
        "no_active_lead",
        "the session this restart, recovery or restore names is no longer "
        "the active lead of its cell (another session is, or the cell has "
        "none); a raise site that knows the cell prints its own clear, "
        "which takes precedence -- when another session is now the active "
        "lead, re-run naming that session instead",
        _cmd("seat rotate --cell <cell>")
        + " (when the project has no live lead cell: `"
        + _cmd("start-lane --project {project} --issue <issue>") + "`)",
    ),
    Refusal(
        "resume_command_missing",
        "cmux has no stored resume command for the lead's surface, so a "
        "restart has nothing to relaunch the same session with; "
        "rotation replaces the session through a handoff instead",
        _cmd("seat rotate --cell <cell>"),
    ),
    Refusal(
        "workspace_not_found",
        "builder-seat-retire named a workspace cmux does not list and no "
        "prior retirement of it is recorded; nothing was closed",
        _cmd("builder-seats --project {project}")
        + " (a workspace it no longer lists is already gone; otherwise "
        "re-run builder-seat-retire with the workspace UUID it lists)",
    ),
    # -- profile rollout: replace selected workers (INFRA-515) ---------
    # Each clear names the CLI path (``hermes-command``, wired to the same
    # ``InstanceProfiles`` handlers) alongside /console/profiles.
    Refusal(
        "invalid_worker_selection",
        "a selected-workers profile apply named no worker, a malformed "
        "worker, a role no profile resolves, or one project's role twice; "
        "nothing was recorded",
        RETRY_PREFIX + "reloading /console/profiles and ticking each live "
        "worker at most once, or re-running `" + _PROFILE_WORKER_APPLY
        + "` with each live worker (project|role|seat|generation, as "
        "/console/profiles lists it) named once",
    ),
    Refusal(
        "stale_worker",
        "a selected worker no longer holds its role at the seat and "
        "generation the page showed (it rotated, relaunched or stopped); "
        "nothing was recorded",
        RETRY_PREFIX + "reloading /console/profiles and selecting the "
        "worker it lists now, or re-running `" + _PROFILE_WORKER_APPLY
        + "` naming the generation it lists now",
    ),
    Refusal(
        "worker_rollout_in_flight",
        "a selected worker already has a pending profile replacement; a "
        "second one would race it, so nothing was recorded",
        RETRY_PREFIX + "that rollout shows done or failed on "
        "/console/profiles, or revert it first (there, or `"
        + _PROFILE_REVERT + "`)",
    ),
    Refusal(
        "worker_not_running",
        "a failed worker replacement can only be retried against a worker "
        "that holds the role now, and none does; nothing was recorded",
        RETRY_PREFIX + "the project's lane or Reviewer runs again (see "
        "/console/profiles) and re-running `" + _PROFILE_RETRY
        + "`, or revert the rollout (there, or `" + _PROFILE_REVERT + "`)",
    ),
    Refusal(
        "rollout_outranked",
        "a newer future_workers or new_duo_pairs rollout outranks this "
        "selected-worker rollout in the worker's launch selection before "
        "its replacement began (no Builder checkpoint filed), so replacing "
        "the worker could not land its revision: the driver settled it "
        "failed without calling the owner, and a retry of it is refused "
        "with nothing recorded (once a Builder checkpoint is filed the "
        "rotation finishes instead, and the row settles "
        "replacement_not_adopted)",
        _PROFILE_WORKER_APPLY
        + " (a new selected-workers apply outranks the broadcast rollout; "
        "or revert that broadcast rollout: profile_revert with its "
        "rollout_id, or /console/profiles)",
    ),
    Refusal(
        "worker_replacement_unavailable",
        "a selected-workers profile apply was refused because this "
        "instance composes no worker-replacement driver (config/cmux.yaml "
        "is absent), so its rows would stay pending with nothing to drive "
        "them; nothing was recorded",
        RETRY_PREFIX + "config/cmux.yaml is configured and the daemon "
        "restarted, then re-run the same apply; or apply to future_workers "
        "instead (workers adopt it at their next launch): `"
        + _PROFILE_BROADCAST_APPLY + "`",
    ),
    # -- profile rollout: orchestrator replacement (INFRA-516) ---------
    Refusal(
        "orchestrator_rollout_in_flight",
        "the orchestrator already has a pending profile replacement (the "
        "running daemon adopts it in process on its maintenance tick, then "
        "restarts); a second apply, or a revert, would race it, so nothing "
        "was recorded",
        RETRY_PREFIX + "that rollout shows done or failed on "
        "/console/profiles (the daemon's next tick settles it, and an "
        "interrupted one resumes on the next daemon start; if the daemon is "
        "not running, start it: launchctl kickstart "
        "gui/$(id -u)/com.josystem.hermes-orchestrator)",
    ),
    Refusal(
        "orchestrator_replacement_unavailable",
        "an orchestrator_replacement profile apply was refused because this "
        "instance composes no in-process orchestrator replacement "
        "(config/cmux.yaml is absent, the orchestrator role is "
        "managed: false, or config/policies.yaml is not mode: active -- an "
        "observe daemon holds no daemon.lock, so it never adopts), so its "
        "row would stay pending with nothing to drive it; nothing was "
        "recorded",
        RETRY_PREFIX + "config/cmux.yaml is configured, the orchestrator "
        "role is managed, policies.yaml is mode: active and the daemon "
        "restarted, then re-run the same apply",
    ),
    Refusal(
        "binding_generation_stale",
        "the orchestrator binding generation the request named is no longer "
        "the active one (another adoption replaced it first); nothing was "
        "recorded, or the pending replacement row settled failed",
        RETRY_PREFIX + "reading the active generation with `"
        + _ROLES_STATUS
        + "`, then re-apply against it: `"
        + _PROFILE_ORCHESTRATOR_APPLY
        + "` (an adopt-binding re-runs with that --expected-generation)",
    ),
    Refusal(
        "orchestrator_unbound",
        "the orchestrator has no active binding generation, so there is no "
        "orchestrator to replace or adopt against; nothing was recorded, or "
        "the pending replacement row settled failed",
        RETRY_PREFIX + "binding the orchestrator with `"
        + _cmd("orchestrator-workspace ensure")
        + "` and reading its generation with `"
        + _ROLES_STATUS
        + "`, then re-apply: `"
        + _PROFILE_ORCHESTRATOR_APPLY
        + "`",
    ),
    # -- lane template profile_constraint (INFRA-579) --------------------
    Refusal(
        "profile_constraint_unsatisfied",
        "the project's resolved lane template (config/roles.yaml) names a "
        "profile_constraint -- an exact profile alias, or a max-* glob -- "
        "that no alias in config/profiles.yaml's registry satisfies at "
        "all; ProfilePool.acquire/reserve_replacement raise this before "
        "leasing or reserving anything, so it is always zero writes",
        RETRY_PREFIX + "fixing the mismatch (correct the template's "
        "profile_constraint in config/roles.yaml, or add the missing "
        "alias to config/profiles.yaml), then re-run `"
        + _cmd("start-lane --project {project} --issue <issue>") + "`",
    ),
    # -- ordinary pull request pre-merge hold (INFRA-578) ----------------
    # A zero-write ``deferred`` wait of the settle path: the review stays
    # approved, its settlement returns to recorded, and the next resume
    # (daemon tick or merge-settle) re-reads.
    Refusal(
        "integration_head_red",
        "the integration branch has an open red CI run: a merge whose CI "
        "failed (ci_merge_ledger 'failed', or 'corrected' with no later "
        "'resolved' merge); every merge except the red run's repair waits "
        "until a later merge's CI settles green; nothing merged",
        RETRY_PREFIX + INTEGRATION_HEAD_GREEN_STEP + "; a held review then "
        "merges on the next settlement resume, and a held aggregate on its "
        "next land",
    ),
    # -- ci-settle --recheck-head, per red run head (INFRA-578) ----------
    # Reported per head in ``head_rechecks``; each writes nothing.
    Refusal(
        "not_head",
        "a newer merge landed on the red run's integration branch between "
        "reading its head and re-reading that head's CI, so the merge "
        "re-read is no longer the head; nothing was written",
        RETRY_PREFIX + "re-running `"
        + INTEGRATION_HEAD_CLEAR_COMMAND
        + "`, which re-reads the branch's newest merge",
    ),
    Refusal(
        "head_unsettled",
        "the red run's head merge has not settled CI yet (its ledger row is "
        "unresolved), so the ordinary reconciliation owns it; nothing was "
        "written",
        RETRY_PREFIX + "its CI finishes: `"
        + _cmd("ci-settle --project {project}")
        + "` settles the head, then re-run `"
        + INTEGRATION_HEAD_CLEAR_COMMAND
        + "` if the run is still open",
    ),
    Refusal(
        "not_red",
        "the red run's head merge was no longer failed or corrected when "
        "its CI was re-read (another settlement resolved it first); nothing "
        "was written",
        NO_ACTION_PREFIX + "the head is already settled; a held merge "
        "releases on its next settlement resume",
    ),
    # -- aggregate land (INFRA-498) --------------------------------------
    Refusal(
        "mergeability_unknown",
        "GitHub had not finished computing the aggregate pull request's "
        "mergeability even after the merge adapter's bounded re-read; "
        "nothing merged",
        RETRY_PREFIX + "GitHub finishes computing it (seconds), then run `"
        + _cmd(
            "merge aggregate land --project {project} --pr {pr} "
            "--expected-revision <revision>"
        )
        + "` with the aggregate's current revision",
    ),
    # -- deliberate child-stop settlement (INFRA-483) --------------------
    # The prior silent no-op left an operator unable to tell "repaired"
    # from "ignored"; these codes are raised only by the deliberate
    # ``--child <agent_id>`` CLI settlement, never by the SubagentStop
    # hook path, which stays silent and fail-open exactly as before.
    Refusal(
        "child_not_found",
        "the deliberate `child-stop --child <agent_id>` (no piped hook "
        "payload) named a session+child lead_children has no row at "
        "all -- an unknown child id, or the wrong --session; zero writes",
        _cmd("child-stop --session <session> --child <id>")
        + " (the exact session and child id lead_children recorded; an "
        "unknown id or the wrong session names no row to settle)",
    ),
    Refusal(
        "child_already_completed",
        "the deliberate `child-stop --child <agent_id>` named a "
        "session+child whose lead_children row(s) are already "
        "state='completed'; settling again would forge a second "
        "completion for an execution that already closed; zero writes",
        NO_ACTION_PREFIX + "the child is already completed; running "
        "child-stop again never re-settles an execution that already "
        "closed",
    ),
    Refusal(
        "child_stop_ambiguous",
        "the deliberate `child-stop --child <agent_id>` named a child "
        "whose open execution a durable nested-conflict fence refuses "
        "(its latest lead_child.invocation_ambiguous nested_fence event "
        "is unresolved, or its resolution names a different execution "
        "or invocation); zero writes",
        RETRY_PREFIX + "the daemon's child reconciliation journals a "
        "lead_child.nested_fence_resolved naming this exact execution, "
        "then " + _cmd("child-stop --session <session> --child <id>"),
    ),
    # INFRA-579 S6: the bounded rotation relaunch and its operator abandon.
    Refusal(
        "abandon_required",
        "rotate-lead's bounded relaunch is spent: either the rotation's "
        "last allowed replacement also timed out its channel registration "
        "window the maximum number of times, or the replacement registered "
        "its channel but its claude root never matched its cmux surface "
        "within the bounded windows (a registered replacement is never "
        "relaunched); the daemon stops re-staging and re-journaling "
        "pending, and every further rotate-lead refuses with zero writes "
        "until the operator abandons the attempt (or the replacement "
        "registers, or its pid matches, late)",
        _cmd("rotate-lead --cell <cell> --abandon --handoff <handoff>"),
    ),
    Refusal(
        "no_open_attempt",
        "rotate-lead --abandon found no open rotation attempt on the cell's "
        "newest handoff (or the --handoff it named is no longer the cell's "
        "current rotation): nothing is in flight, so there is nothing to "
        "abandon; zero writes",
        NO_ACTION_PREFIX + "no rotation is in flight for this cell; a new "
        "rotation starts from request-rotation",
    ),
    Refusal(
        "replacement_active",
        "rotate-lead --abandon refused ONLY once the rotation's "
        "replacement has already been TRANSFERRED and now owns the cell "
        "as its incumbent; abandoning would retire a live lead, so "
        "nothing is written. A replacement that is merely registered but "
        "not yet transferred is not this refusal: --abandon closes "
        "(abandons) that untransferred replacement seat instead of "
        "refusing",
        _cmd("rotate-lead --cell <cell>"),
    ),
    Refusal(
        "rotation_owner_live",
        "rotate-lead --abandon refused: another rotate-lead invocation is "
        "live-owning this attempt (its journaled claim renewed within the "
        "liveness bound and it has not yielded). The early claim-phase "
        "refusal writes nothing; the late one -- another invocation took "
        "over while THIS call's --abandon was retiring the replacement "
        "seat -- still journals no rotation event, but by the time it "
        "fires that replacement seat is already retired (closed), not a "
        "zero-write outcome",
        RETRY_PREFIX + "that invocation yields or its claim expires, then "
        + _cmd("rotate-lead --cell <cell> --abandon"),
    ),
    # INFRA-579 S11: a merger runtime switch's thread/start record.
    Refusal(
        "switch_start_has_task",
        "roles switch-clear refused: the merger switch's unresolved "
        "thread/start record names the Codex task that call created; "
        "while that task exists the next switch tick adopts it by id, and "
        "only the operator's --thread assertion that it is gone clears the "
        "record; nothing was cleared (zero writes)",
        _cmd("roles switch-clear --project {project} --thread <thread>")
        + " (only once that Codex task is gone -- archived or deleted; "
        "while it exists no action is needed: the next switch tick "
        "adopts it)",
        operator_action="assert the recorded Codex task is gone",
    ),
    Refusal(
        "switch_record_not_found",
        "roles switch-clear --thread refused: no unresolved thread/start "
        "record of the project's merger switch names that Codex task; "
        "nothing was cleared (zero writes)",
        _cmd("roles status --project {project}")
        + " (its merger row's reconciling wait names the task the open "
        "record, if any, awaits)",
    ),
    # INFRA-579 S7: the replacement binds the CURRENT template.
    Refusal(
        "template_unresolved",
        "the rotation's replacement package could not be resolved from the "
        "CURRENT role template (settings.roles plus the instance-profile "
        "overlay); the replacement is never launched on the incumbent "
        "generation's bound package instead. Nothing was reserved or "
        "launched and the attempt yields; the daemon retries it",
        RETRY_PREFIX + "fixing the role template (`"
        + _cmd("roles validate")
        + "` names the failure), then `"
        + _cmd("rotate-lead --cell <cell>")
        + "`",
    ),
    # -- candidate delivery's children-accounting gate (INFRA-215 task 3,
    # INFRA-589) --------------------------------------------------------
    Refusal(
        "children_accounting_mismatch",
        "`candidate`/`candidate-ready`'s children-accounting gate found "
        "more durable `started` lead_children rows for this issue's "
        "active session than independent evidence currently proves "
        "live, even after settling whatever stale rows that evidence "
        "could already reconcile; the refusal line itself names the "
        "exact stuck child id(s); writes only what the gate itself "
        "records: any `lead_child.reconciled` settlement that reconcile "
        "pass could prove, plus one `lead_children.accounting` event",
        _cmd("child-stop --session <session> --child <id>")
        + " (run once for each child id the refusal line names; each "
        "settles that row, one execution at a time, until the durable "
        "and visible counts match again)",
    ),
    # -- the one offer command (INFRA-599) ---------------------------------
    Refusal(
        "next_session_unresolved",
        "`next` had no --session and either runs inside a sub-agent "
        "(CLAUDE_CODE_CHILD_SESSION, whose inherited session is its lead's) "
        "or found no Claude session id in the environment and no seat bound "
        "at the invoking cwd/cmux surface; zero writes",
        _cmd("next --session <session>")
        + " (your own session id: the one the Stop-hook offer named)",
    ),
    Refusal(
        "next_session_unbound",
        "`next` named a session that is no active lead cell's session and "
        "holds no seat packet, so nothing can be offered to it (a foreign, "
        "retired or mistyped session); zero writes",
        _cmd("next --session <session>")
        + " (with the exact session the Stop-hook offer named)",
    ),
    Refusal(
        "offer_activation_refused",
        "`next` could not acknowledge an assignment whose composed target "
        "is not activatable right now (e.g. admission headroom 0, a system "
        "hold, an open account switch); the activation unwound inside the "
        "delivery transaction, so the offer stays pending under its token",
        RETRY_PREFIX + "the blocker `next` printed clears (its `clear:` "
        "line names how), then `" + _cmd("next --session <session>") + "`",
    ),
    Refusal(
        "offer_held",
        "`next` could not acknowledge an assignment under a replay hold "
        "pending a corrected successor; zero writes, the offer stays "
        "pending",
        RETRY_PREFIX + "the operator supersedes the held assignment with a "
        "corrected successor, then `" + _cmd("next --session <session>") + "`",
    ),
    Refusal(
        "next_offer_mismatch",
        "`next --offer` named a token that is not a lease this session still "
        "holds (already taken, re-leased under a new token, or retired); "
        "zero writes",
        _cmd("next --session <session>")
        + " (without --offer: it takes whatever is on offer now)",
    ),
    # -- named account credentials and grants (INFRA-587) ----------------
    Refusal(
        "malformed_token",
        "credential enroll's input does not hold exactly one `claude "
        "setup-token` token (none, several, or one hard-wrapped across "
        "lines); nothing was written and the value is never echoed. The "
        "clear prompts for the token: paste it, or the whole `claude "
        "setup-token` output, at the no-echo prompt and press Enter and "
        "Ctrl-D (piping it on stdin also works)",
        _cmd("credential enroll --account <account-alias>"),
        operator_action="setup-token",
    ),
    Refusal(
        "credential_store_failed",
        "the Keychain write of an account's setup token failed; the "
        "journal records no enrolment",
        RETRY_PREFIX
        + "the Keychain is unlocked, then "
        + _cmd("credential enroll --account <account-alias>"),
        operator_action="setup-token",
    ),
    Refusal(
        "credential_not_enrolled",
        "grant named an account with no enrolled setup token (or its "
        "Keychain item could not be probed); nothing was written. The "
        "operator runs `claude setup-token` for the account and pastes "
        "the token at the clear's prompt",
        _cmd("credential enroll --account <account-alias>"),
        operator_action="setup-token",
    ),
    Refusal(
        "cell_has_grant",
        "an account switch named a cell with an account grant; the grant, "
        "not a switched stored login, names the account the seat runs "
        "as; zero writes, whichever account is granted. There is no "
        "revoke: wait for the usage limit to reset, or grant a different "
        "account then relaunch the seat (rotate-lead)",
        _cmd("grant --project {project} --cell <cell> --account <account-alias>"),
        operator_action="grant",
    ),
    # -- seat product decisions (INFRA-604) -----------------------------
    Refusal(
        "decision_not_pending",
        "the decision was already resolved or withdrawn (or no decision "
        "carries this id); the pending-only compare-and-set wrote nothing",
        NO_ACTION_PREFIX + "the decision is settled; its issue is no longer "
        "parked on it",
    ),
    Refusal(
        "decision_request_not_owner",
        "decision request named an issue whose live lane assignment is "
        "another session's; only the issue's own seat may park it, and "
        "nothing was recorded",
        RETRY_PREFIX + "checking the issue's lane, from the issue's own "
        "seat with its session id; to see the lane run "
        + _cmd("explain issue {issue}"),
    ),
    Refusal(
        "decision_request_no_lane",
        "decision request named an issue with no single live lead "
        "assignment (not admitted, unassigned, or ambiguous), so there is "
        "no seat to park or Coordinator lane to wake; nothing was recorded",
        RETRY_PREFIX + "the issue is assigned to a lane; to see it run "
        + _cmd("explain issue {issue}"),
    ),
    Refusal(
        "decision_request_invalid",
        "decision request is missing a question, a recommendation or at "
        "least two labelled options; nothing was recorded",
        RETRY_PREFIX + "re-running with the missing fields: "
        + _cmd(
            "decision request --issue {issue} --session <session> "
            "--question <question> --option <option> --option <option> "
            "--recommendation <recommendation>"
        ),
    ),
    Refusal(
        "grant_pending_relaunch",
        "a restart or restore of a granted cell could not put the stored "
        "command behind the cell's seat-credential wrapper; nothing was "
        "respawned, so the seat never drifts onto its stored login",
        _cmd("rotate-lead --cell <cell>"),
    ),
    # -- rehearsals (INFRA-605). ``rehearse plan`` is read-only, so every
    # refusal writes nothing. ---------------------------------------------
    Refusal(
        "rehearsal_manifest_missing",
        "no rehearsal manifest was found: no --manifest was given and the "
        "issue's project declares no rehearsal.manifest, or the named file "
        "does not exist; nothing was run or written",
        _cmd("tools rehearse plan {issue} --manifest <manifest>"),
    ),
    Refusal(
        "rehearsal_manifest_invalid",
        "the rehearsal manifest does not parse or validate (the detail "
        "names the field); nothing was run or written",
        RETRY_PREFIX + "correcting the manifest the detail names, then re-run `"
        + _cmd("tools rehearse plan {issue} --manifest <manifest>") + "`",
    ),
    Refusal(
        "rehearsal_checkout_missing",
        "the issue's checkout directory does not exist (no --checkout and "
        "no dedicated issue worktree); nothing was run or written",
        _cmd("tools rehearse plan {issue} --checkout <checkout>"),
    ),
    Refusal(
        "rehearsal_input_unavailable",
        "an input every key depends on is unreadable: the base digest "
        "file, an append-only set's directory, or an envelope tool's "
        "--version; nothing was run or written",
        RETRY_PREFIX + "restoring the input the detail names, then re-run `"
        + _cmd("tools rehearse plan {issue}") + "`",
    ),
    # -- rehearsal milestone store (INFRA-605 slice C) -------------------
    Refusal(
        "rehearsal_milestone_vanished",
        "the rehearsal milestone (or raw base) a restore named is no longer "
        "in the store: it was dropped by retention or never finished "
        "saving; nothing was restored into the working copy",
        RETRY_PREFIX + "re-planning the rehearsal: the next plan resumes "
        "from the highest milestone still in the store, or from the base",
    ),
    Refusal(
        "rehearsal_store_connection_missing",
        "the milestone store's connection_env variable is unset, empty, or "
        "not a loopback postgresql URL naming a database; nothing was "
        "connected and the value was not echoed",
        RETRY_PREFIX + "exporting the store's connection_env variable as a "
        "loopback postgresql URL (from the project's .env) in the "
        "rehearsal's environment",
    ),
    Refusal(
        "rehearsal_store_backend_unavailable",
        "the manifest's milestone store backend cannot be opened by this "
        "harness: the postgres-template backend needs a PostgreSQL driver "
        "the harness does not ship yet (tracked separately); nothing was "
        "connected",
        RETRY_PREFIX + "the postgres-template backend ships with a "
        "PostgreSQL driver (tracked separately); until then rehearse with a "
        "sqlite-file store",
    ),
    Refusal(
        "rehearsal_milestone_conflict",
        "a milestone already stored under the same name has unreadable "
        "metadata or another identity (key, applied prefix, base, phase or "
        "manifest); the save or restore wrote nothing",
        RETRY_PREFIX + "the entry is gone: a malformed entry is pruned "
        "by milestone retention as a reject; a valid one means two "
        "manifests share one store namespace or root, so give each its own",
    ),
    # -- rehearsal runs (INFRA-605 slice D) --------------------------------
    Refusal(
        "rehearsal_append_tail_failed",
        "the command that applies an append-only set's new tail (the "
        "migrations added since the resumed milestone) exited non-zero; no "
        "phase ran, the milestone is kept (it is still correct for its "
        "prefix) and the working copy is kept for inspection",
        RETRY_PREFIX + "fixing the new tail entry the detail names, then re-run `"
        + _cmd("tools rehearse run {issue}") + "`",
    ),
    Refusal(
        "rehearsal_run_in_progress",
        "another `tools rehearse run` holds this issue's rehearsal lock (the "
        "same manifest and issue); nothing was run or written",
        RETRY_PREFIX + "letting the running rehearsal finish (`"
        + _cmd("tools rehearse status {issue}") + "` names it), then re-run",
    ),
    Refusal(
        "rehearsal_refresh_not_integration_head",
        "`tools rehearse run --refresh` writes the manifest's green and "
        "drops milestones its tree does not match, so it runs only on a "
        "checkout whose HEAD is the project's origin/<integration_branch> "
        "(main without a project) and whose working tree is clean; this "
        "HEAD is not, either did not resolve, or `git status --porcelain` "
        "listed tracked or untracked changes (named in the detail); "
        "nothing was run or written",
        RETRY_PREFIX + "running without --refresh (a lane run), or from a "
        "clean checkout of the fetched origin/<integration_branch> head "
        "(commit or stash the listed changes, or use a fresh checkout), "
        "then re-run `" + _cmd("tools rehearse run {issue} --refresh") + "`",
    ),
)

#: The registry: every refusal code with a supported clearing path.
REFUSALS: dict[str, Refusal] = {refusal.code: refusal for refusal in _REGISTERED}


class _Placeholders(dict[str, str]):
    """``str.format_map`` context that keeps a missing value visible."""

    def __missing__(self, key: str) -> str:
        return f"<{key}>"


def render_clear(code: str, **context: object) -> str | None:
    """The registered ``clear`` for ``code`` with the concrete ids filled
    in, or ``None`` when ``code`` is not registered."""

    refusal = REFUSALS.get(code)
    if refusal is None:
        return None
    values = _Placeholders(
        {key: str(value) for key, value in context.items() if value is not None}
    )
    return refusal.clear.format_map(values)


def operator_only_text(code: str, **context: object) -> str:
    """The ``operator decision: ...`` text for an operator-only code."""

    refusal = REFUSALS[code]
    command = render_clear(code, **context)
    if refusal.decider != "operator":
        return f"{refusal.decider} decision: {command} is {refusal.decider}-only"
    return (
        f"operator decision: {refusal.operator_action} only on operator "
        f"instruction ({command})"
    )


def refusal_payload(code: str, **context: object) -> dict[str, Any] | None:
    """``{code, meaning, clear}`` for a registered ``code``, else ``None``.

    An operator-only code also carries ``operator_only: true``, so a
    reader never mistakes its ``clear`` for an agent's next command.
    """

    refusal = REFUSALS.get(code)
    if refusal is None:
        return None
    payload: dict[str, Any] = {
        "code": refusal.code,
        "meaning": refusal.meaning,
        "clear": render_clear(code, **context) or refusal.clear,
    }
    if refusal.operator_only:
        payload["operator_only"] = True
    return payload


#: Attributes an existing typed refusal carries its code in.
_ERROR_CODE_ATTRIBUTES = ("code", "reason_code", "reason", "refusal_code")


def code_of(error: BaseException) -> str | None:
    """The registered refusal code an exception carries, if any."""

    for attribute in _ERROR_CODE_ATTRIBUTES:
        value = getattr(error, attribute, None)
        if isinstance(value, str) and value in REFUSALS:
            return value
    return None


#: Payload keys an existing ``--json`` refusal puts its code under.
_PAYLOAD_CODE_KEYS = (
    "refused",
    "reason_code",
    "code",
    "error",
    "reason",
    "delivery_reason",
)
#: Payload keys that name a context value a ``clear`` template uses.
_PAYLOAD_CONTEXT_KEYS = {
    "issue": ("issue_id", "issue"),
    "project": ("project_key", "project"),
    "switch_id": ("switch_id",),
    "event": ("event_id",),
    "pr": ("pr_number",),
}


def annotate(payload: Any) -> Any:
    """``payload`` plus a ``refusal`` key when it names a registered code.

    Adds a key and nothing else: an existing ``refusal`` key, any other
    key, and a payload naming no registered code are returned unchanged.
    A success payload (``achieved`` or ``ok`` true) is never a refusal,
    even when its ``reason`` names a registered code. When the raise site
    already printed its own non-empty ``clear``, that clear is the
    refusal's clear, so the payload never carries two contradictory ones
    (INFRA-561 correction b433f4cd packets 1 and 4).
    """

    if not isinstance(payload, Mapping) or "refusal" in payload:
        return payload
    if payload.get("achieved") is True or payload.get("ok") is True:
        return payload
    code = next(
        (
            value
            for key in _PAYLOAD_CODE_KEYS
            if isinstance(value := payload.get(key), str) and value in REFUSALS
        ),
        None,
    )
    if code is None:
        return payload
    context = {
        name: next(
            (payload[key] for key in keys if payload.get(key) is not None), None
        )
        for name, keys in _PAYLOAD_CONTEXT_KEYS.items()
    }
    refusal = refusal_payload(code, **context)
    site_clear = payload.get("clear")
    if refusal is not None and isinstance(site_clear, str) and site_clear.strip():
        refusal["clear"] = site_clear
    return {**payload, "refusal": refusal}


#: The Linear issue that owns auditing every PENDING_CLEAR entry and working
#: the allowlist down (INFRA-544 correction 85b5532d, Coordinator 2026-09-25).
PENDING_CLEAR_AUDIT_ISSUE = "INFRA-561"
_AUDIT = f" (audit: {PENDING_CLEAR_AUDIT_ISSUE})"

#: The one-line reason every not-yet-audited refusal code shares.
_UNAUDITED = (
    "enumerated by INFRA-544 but no single supported clearing command is "
    "audited for it yet; its message names the condition" + _AUDIT
)

#: Refusal codes that exist today without an audited clearing command.
_UNAUDITED_CODES: tuple[str, ...] = (
    "account_identity_unverified",
    "aggregate_identity_mismatch",
    "aggregate_publication_pending",
    "aggregate_revision_drift",
    "allowlist_not_configured",
    "already_completed",
    "already_linked",
    "already_paused",
    "already_submitted",
    "ambiguous_correction",
    "ambiguous_escalation",
    "assignment_kind_not_eligible",
    "auth_required",
    "barrier_failed",
    "binding_changed",
    "builder_profile_shared",
    "builder_session",
    "canonical_credential_incomplete",
    "canonical_store_protected",
    "canonical_uuid_already_bound",
    "cas_drift",
    "cell_not_found",
    "cell_not_live",
    "cell_state_changed",
    "channel_generation_moved",
    "channel_missing",
    "ci_ledger_identity_mismatch",
    "cleanup_claimed",
    "cmux_unavailable",
    "competing_mutation",
    "completion_state_moved",
    "concurrent_update",
    "config_mismatch",
    "conflicting_claimant",
    "conflicting_lease",
    "conflicting_reservation",
    "consume_authorization_mismatch",
    "consume_conflict",
    "consume_no_authorization",
    "consume_not_authorized",
    "consume_not_finalized",
    "consume_wrong_branch",
    "consume_wrong_head",
    "consume_wrong_pr",
    "consume_wrong_repository",
    "container_conflict",
    "container_identity",
    "container_ownership",
    "container_run",
    "container_start",
    "coordinator_kickoff_invalid",
    "coordinator_profile_unresolved",
    "correction_binding_absent",
    "correction_binding_competing",
    "correction_binding_foreign",
    "correction_binding_stale",
    "correction_mismatch",
    "correction_not_active",
    "correction_release_refused",
    "corrective_is_aggregate",
    "corrective_pr_unproven",
    "credential_changed_since_probe",
    "credential_write_outcome_unknown",
    "cross_project",
    "custody_binding_conflict",
    "custody_conflict",
    "custody_conflicting_lease",
    "custody_lease_claimed",
    "custody_lease_drift",
    "custody_local_head_drift",
    "custody_probe_failed",
    "custody_proof_required",
    "custody_remote_head_drift",
    "custody_scope_indeterminate",
    "custody_tree_dirty",
    "custody_wrong_branch",
    "deadline_exhausted",
    "decision_kind_mismatch",
    "decision_mismatch",
    "decision_pending",
    "decision_unknown",
    "delivery_changed",
    "delivery_superseded",
    "delivery_unknown",
    "dependency_cycle",
    "destination_account_changed",
    "destination_capped",
    "destination_store_unavailable",
    "destination_unknown_alias",
    "docker_available",
    "duplicate_project",
    "effect_binding_mismatch",
    "escalation_not_restorable",
    "executable_missing",
    "external_close_in_flight",
    "follow_up_spec_required",
    "founder_authority",
    "founder_review_not_merged",
    "git_probe_failed",
    "github_unavailable",
    "grant_refresh_failed",
    "grant_revoked",
    "head_drift",
    "head_drift_after_review",
    "head_mismatch",
    "head_unreviewed",
    "held_custody_changed",
    "held_identity_changed",
    "hold_binding_required",
    "hold_conflict",
    "hold_released",
    "idempotency_conflict",
    "idempotency_key_conflict",
    "idempotency_key_required",
    "idempotency_key_reserved",
    "identity_ambiguous",
    "identity_drift",
    "identity_mismatch",
    "identity_probe_mismatch",
    "included_review_not_approved",
    "inclusion_identity_chain_required",
    "intent_pending",
    "invalid_branch",
    "invalid_changes",
    "invalid_document",
    "invalid_expected_revision",
    "invalid_expected_writer_generation",
    "invalid_idempotency_key",
    "invalid_issue",
    "invalid_linear_issue_id",
    "invalid_linear_project",
    "invalid_priority",
    "invalid_profile",
    "invalid_project_key",
    "invalid_reason",
    "invalid_regroup",
    "invalid_remote",
    "invalid_repository",
    "invalid_request_id",
    "invalid_title",
    "issue_already_linked",
    "issue_not_in_development",
    "issue_state_changed",
    "lease_ambiguous",
    "lease_changed",
    "lease_claimed",
    "lease_mismatch",
    "lease_missing",
    "lease_not_active",
    "lease_not_attachable",
    "lease_not_fable",
    "lease_not_relocatable",
    "lease_transferred",
    "ledger_conflict",
    "ledger_not_failed",
    "lineage_failed_use_ci_repair",
    "lineage_mismatch",
    "linear_create_pending",
    "live_writer",
    "loopback_bindings",
    "loopback_proof",
    "managed_env_unavailable",
    "managed_launch_command_invalid",
    "materialized_package_unreadable",
    "materialized_package_unsafe_path",
    "member_unapproved",
    "members_stacked",
    "merge_blocked",
    "merge_commit_pending",
    "merge_in_flight",
    "merge_intent_live",
    "merge_outcome_unknown",
    "merge_refused_reviewer_replaced",
    "merge_sha_mismatch",
    "merger_identity_mismatch",
    "merger_model_mismatch",
    "missing_failure_packet",
    "missing_wake",
    "model_mismatch",
    "move_failed",
    "native_refresh_unavailable",
    "no_active_lease",
    "no_authorized_session",
    "no_ledger_row",
    "no_live_custody",
    "no_managed_launch_command",
    "no_owner_probe",
    "no_package",
    "no_recorded_hold",
    "no_restorable_founding_review",
    "no_submitted_verdict",
    "node_not_found",
    "not_a_harness_cell",
    "not_adopted",
    "not_archived",
    "not_corrected",
    "not_failed",
    "not_in_desired_configuration",
    "not_linked",
    "not_paused",
    "not_uncertain",
    "nothing_to_unwind",
    "observation_error",
    "orchestrator_console_ambiguous_unbound_browsers",
    "orchestrator_package_conflict",
    "orchestrator_package_unbound",
    "orchestrator_pane_marked",
    "orchestrator_prebound_generations_exhausted",
    "origin_missing",
    "original_state_not_delivered",
    "outstanding_wake_ambiguous",
    "owner_changed",
    "packet_in_flight",
    "packet_not_found",
    "packet_settled",
    "packet_superseded",
    "pane_command_refused",
    "parent_cycle",
    "partial_prior_state",
    "postgres_ready",
    "predecessor_enforcement_unproven",
    "predecessor_evidence_malformed",
    "predecessor_identity_mismatch",
    "predecessor_launch_unproven",
    "predecessor_lock_held",
    "predecessor_mismatch",
    "predecessor_not_replaced",
    "predecessor_recovery_failed",
    "predecessor_replacement_unjournaled",
    "predecessor_review_identity_mismatch",
    "predecessor_settled",
    "predecessor_still_alive",
    "predecessor_wake_missing",
    "predecessor_withdrawal_receipt_mismatch",
    "prerequisite_not_holdable",
    "prerequisite_not_next",
    "prerequisite_not_queued",
    "prerequisite_not_settled",
    "preserved_credential_conflict",
    "preview_stale",
    "prior_seat_profile_conflict",
    "prior_seat_unproven",
    "prior_seat_unrestorable",
    "profile_invalid",
    "profile_unknown",
    "provision_record",
    "pull_not_open",
    "reason_not_cancelled",
    "reason_required",
    "reconciliation_required",
    "regeneration_failed",
    "rehome_root_unproven",
    "rejected",
    "relocation_in_progress",
    "remote_mismatch",
    "remote_url_mismatch",
    "renewal_in_progress",
    "replay_generation_changed",
    "replay_receipt_mismatch",
    "replay_receipt_missing",
    "request_id_reused",
    "reservation_not_held",
    "reserved_project_key",
    "resolve_attempt_lease_live",
    "resolve_effect_changed_concurrently",
    "resolve_github_read_failed",
    "resolve_identity_mismatch",
    "resolve_review_not_found",
    "resource_not_held_by_source",
    "resource_overlap",
    "resume_command_invalid",
    "review_gate_missing",
    "review_present",
    "reviewer_binding_changed",
    "reviewer_held",
    "reviewer_occupied",
    "revision_unreadable",
    "rework_group_base_missing",
    "rollout_not_current",
    "rotation_in_progress",
    "runtime_entry_unusable",
    "same_account",
    "same_alias",
    "seat_ambiguous",
    "seat_changed",
    "seat_is_current",
    "seat_moved",
    "seat_nested",
    "seat_occupied",
    "seat_outside_cmux",
    "seat_package_collision",
    "seat_profile_conflict",
    "seat_referenced",
    "seat_runtime_unsupported",
    "seat_store_changed",
    "self_prerequisite",
    "session_invalid",
    "session_managed_elsewhere",
    "session_mismatch",
    "session_not_reviewer",
    "settings_invalid",
    "sidecar_credentials_not_configured",
    "sidecar_dependencies_not_installed",
    "sidecar_exited",
    "sidecar_not_installed",
    "sidecar_not_ready",
    "sidecar_token_missing",
    "snapshot_missing",
    "source_account_changed",
    "source_credential_incomplete",
    "source_credential_rotated",
    "source_credential_unavailable",
    "source_seat_live",
    "source_store_unavailable",
    "source_unproven",
    "source_worker_active",
    "source_worker_unprovable",
    "stale_binding",
    "stale_channel",
    "stale_claim",
    "stale_custody_revision",
    "stale_destination_revision",
    "stale_generation",
    "stale_groups",
    "stale_identity",
    "stale_phase",
    "stale_revision",
    "stale_source_revision",
    "start_in_flight",
    "store_in_use",
    "submitted_not_ancestor_of_effect_head",
    "succession_edge_malformed",
    "successor_already_traversed",
    "successor_edge_mismatch",
    "successor_is_current_prerequisite",
    "successor_not_linked",
    "successor_same_candidate",
    "successor_unknown",
    "successor_wrong_issue",
    "surface_ambiguous",
    "surface_held",
    "target_occupied",
    "target_unproven",
    "task_bound_to_execution",
    "task_not_editable",
    "task_terminal",
    "telemetry_enabled",
    "telemetry_unprovable",
    "terminal_node",
    "thread_ambiguous",
    "title_mismatch",
    "token_expiring_soon",
    "transfer_provenance_ambiguous",
    "transfer_provenance_changed",
    "transfer_provenance_foreign",
    "transfer_provenance_mismatch",
    "transfer_provenance_missing",
    "transfer_provenance_stale",
    "tree_dirty",
    "unexpected_owner",
    "unknown_node",
    "unknown_operation",
    "unknown_profile",
    "unknown_project",
    "unknown_reference",
    "unknown_rollout",
    "unknown_task",
    "verdict_changed",
    "verdict_document_invalid",
    "verdict_identity_mismatch",
    "verdict_not_approved",
    "verdict_not_success",
    "verdict_outstanding",
    "verdict_present",
    "verdict_requires_merge_boundary",
    "verdict_settled_elsewhere",
    "wake_attempted",
    "wake_binding_mismatch",
    "wake_bound",
    "wake_identity_mismatch",
    "wake_mismatch",
    "wake_missing",
    "wake_not_delivered",
    "wake_not_held",
    "wake_not_pending",
    "wake_registered",
    "wake_state_changed",
    "wake_state_unexpected",
    "window_full",
    "workspace_owned",
    "worktree_held_by_lease",
    "worktree_identity_unprovable",
    "worktree_root_invalid",
    "writer_not_returned",
    "writer_transferred",
    "wrong_branch",
    "wrong_head",
    "wrong_repository",
    "wrong_shape",
    "wrong_worktree",
)

#: Codes with a specific reason they have no clearing command.
_PENDING_REASONS: dict[str, str] = {
    "admission_denied": (
        "hermes-command queue refusal; the clear depends on which "
        "admission rule denied it"
    ),
    "intent_not_allowed": (
        "hermes-command caller error: the intent is not in the "
        "allowed set; fix the request"
    ),
    "intent_unavailable": (
        "hermes-command intent has no handler in this runtime; "
        "nothing to clear locally"
    ),
    "invalid_command": (
        "hermes-command caller error: the JSON fails validation; fix "
        "the request"
    ),
    "issue_not_found": (
        "hermes-command caller error: the issue is not queued; check "
        "the issue id"
    ),
    "operator_instruction_required": (
        "hermes-command caller error: queue_issue needs "
        "operator_instruction_id; fix the request"
    ),
    "qa_routing_unavailable": (
        "QA routing is not configured in this runtime; a config "
        "change, not a command"
    ),
}

#: Every enumerated refusal code with no supported clear, and why.
PENDING_CLEAR: dict[str, str] = {
    **dict.fromkeys(_UNAUDITED_CODES, _UNAUDITED),
    **{code: reason + _AUDIT for code, reason in _PENDING_REASONS.items()},
}
