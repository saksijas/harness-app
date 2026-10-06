# INFRA-327: current user intent through continuation, compaction, restart

## Outcome

A human correction becomes the controlling revision before another
automatic continuation runs, and a lead can survive interruption,
context compaction, and process restart while continuing only the work
the user currently authorizes.

INFRA-213 already made directives freshness-aware at the assignment
boundary: a `lead_assignments` row is one *epoch*, a corrected
instruction (`assignment-supersede`) publishes a fresh epoch and
CAS-supersedes the old one, and an acknowledged epoch is consumed. What
was missing is that Hermes' own AUTOMATIC continuations carried no
memory of which intent they continued:

| Continuation | Where it is committed |
| --- | --- |
| daemon `work_ready` replenish wake | `lead_wakes.LeadTerminalWakes.commit_work_ready` |
| Stop-hook idle dispatch | `cli._dispatch_idle_lead` |
| `children.completed` / `children.refill` receipts | `lead_children.LeadChildTracker` |
| waiting continuation promise | `lead_continuations` (`record_turn_stop`) |
| operator `continue_work` nudge | `cli._hermes_handlers.continue_work` |

So a continuation queued under an older instruction could still be
offered after a correction, a pause, or a restart had changed the
controlling objective. That is the September 13 shape the issue names:
an older running goal persisted after a user correction,
compaction/continuation occurred, and the obsolete task tried to
resume. The live Hermes journal for that day holds no dedicated
evidence of the sequence (no `context.compacted`, `directive`, or
`goal` event kinds exist), so the regression in this change reproduces
the sequence at the durable Hermes boundary rather than replaying a
recorded incident.

## The intent revision (derived, never a second store)

`intent_revision.py` computes intent from the records that already
exist. Nothing new is stored except a stamp on each continuation.

`issue_intent(connection, project_key, issue_id, session_id)` returns
the current intent for one issue as seen by one seat:

* the admitted issue's durable `instruction_id` and `state`;
* the live (non-superseded) `lead_assignments` epoch for
  `(issue, session)`: `assignment_id`, `instruction_id`,
  `instruction_body`, provenance;
* whether the project is paused (`project_pauses` row);
* the ordered pending `lead_corrections` ids against the issue.

Its `revision` is a sha256 over exactly those inputs. A handoff
document, a child report, a control-operation result, a wake reason, or
any copied tool/document content never participates, so none of them
can move the revision or acquire user authority. `seat_intent` combines
every live assignment a seat carries into one seat-wide revision;
`work_ready_revision` combines the runnable set a `work_ready` wake
names.

### Provenance

Migration 0098 adds `lead_assignments.instruction_provenance`. Human
provenance is never derived from text shape or non-emptiness, because
`target-issue` is also an agent lead action and copied report text must
never acquire user authority. It is recorded only at an authenticated
origin boundary:

| Value | Written by |
| --- | --- |
| `human` | `assignment-supersede --operator-decision <id>` when an approved `operator_decisions` row for the same project, cell, issue, and session verifies inside the transaction and its approved answer, choice, or receipt digest equals the replacement instruction; or `assignment-supersede --native-input <event>` when the replacement instruction's sha256 equals a `lead_prompt.submitted` digest recorded in the seat's own session. Each decision or prompt authorizes one supersede. Project or cell membership alone never authorizes content. |
| `generated` | the deterministic `automatic_dispatch_instruction` body composed by the daemon dispatch and the Stop-hook idle dispatcher |
| `unknown` | a CLI-typed `target-issue` or `assignment-supersede` correction with no verified origin; an explicit unknown stays unknown |
| NULL | every pre-0098 row; classified on read as `generated` for the automatic body and `unknown` otherwise, never rewritten |

Handoff documents and terminal-outcome receipts are labelled
`agent_report` in orientation. They are context, not authority.

### The native boundary

A managed seat is a Claude Code TUI in the operator's own cmux pane. Its
human input arrives through the `UserPromptSubmit` hook and its
compaction or replacement through the `SessionStart` hook, both of
which already reach Hermes via the self-gating `cmux-hook` adapter every
managed launch registers. `native_intent.handle_hook_payload` now
journals, for a bound session only:

| Event | Meaning |
| --- | --- |
| `lead_prompt.submitted` | an authenticated human prompt, recorded by sha256 and length only, never the text |
| `lead_prompt.signal` | a Hermes wake envelope typed into the pane, which is a generated prompt and moves no revision |
| `context.compacted`, `session.resumed`, `session.started` | the native compaction or replacement boundary |

The newest human prompt is an input of every seat-scoped revision
(`seat_intent` and `work_ready_revision`). A human prompt also mints a
lead-actionable `lead_input.received` control operation, the durable
reconciliation handle. While it is published, every automatic
continuation of that seat is held: no delivery, no supersede, and no
re-mint, so an unresolved human correction can never become deliverable
by re-stamping an old receipt. The lead lifts the fence through the
supported `reconcile_input` command with a verified disposition:

| Disposition | Verified against |
| --- | --- |
| `superseded` | a live human-provenance successor assignment produced by `assignment-supersede --native-input` for that prompt, and the prompt is the newest human input of the session |
| `stale` | a newer human input exists for the session; the older input is settled without changing the directive |
| `paused` | a durable `project_pauses` row |
| `cancelled` | the referenced issue is terminal, or the seat has no continuable assignment |
| `no_change` | journaled with the lead as actor |

The fence covers ordinary continuation as well as work wakes and child
receipts: a published assignment packet, including one the Stop-hook
idle dispatcher would compose, is held while the seat has an
unreconciled input, and the idle dispatcher composes nothing for that
seat. The successor the lead publishes through the correction path
delivers as soon as reconciliation settles the input, so reconciliation
never deadlocks on its own successor.

INFRA-467 narrows the fence at exactly one edge: a `decision_resolved`
or `coordinator_action` wake (`intent_revision.DECISION_RECORD_WAKE_KINDS`)
is delivered while the fence is up. Neither continues the seat's own
work — each exists because an `operator_decisions` row does, and only
carries that record to the lane that must read it. Holding them made
the fence unclearable for an idle lead: `reconcile_input` runs only
inside a turn, and for an idle seat the only automatic source of a turn
is a delivered wake. Live 2026-09-21/22: one prompt recorded at
06:04:07Z held twelve such wakes for nine hours, until a human typed
into the pane. Everything else stays fenced — the assignment packet,
`work_ready` wakes (including slot-refill directives), `children.*`
receipts, and the idle dispatcher's own composition.

### Freshness and running assignments

The latest human correction is controlling, whichever path it arrived
through. Native prompts and approved operator decisions for a seat are
ordered on one shared axis (the prompt's recorded time, the decision's
approval time). `assignment-supersede` checks freshness inside the
successor's own transaction: the proposed origin must not be older than
the origin that established the current directive, and no other human
origin of either kind may be newer than it; anything else is refused as
`PROVENANCE_STALE`. `reconcile_input superseded` applies the same rule,
and `stale` settles an input that a newer prompt or a newer approved
decision has displaced, without touching the newer directive.

A running assignment is already acknowledged. An authenticated
correction, native prompt or approved decision, may supersede an
acknowledged epoch directly: the identities are re-proven exactly as for
a held published packet, the acknowledged epoch is CAS-superseded, and
the successor is published as a fresh epoch that the lead acknowledges
through the normal intake. No replay hold is involved, acknowledged state
is never reset to published, and in-flight children, the work claim, and
the worktree lease keep their identities. A correction with no
authenticated origin never replaces a running directive.

The `lead_input.received` operation is delivered to the lead like any
other control packet, but its transport acknowledgement, whether through
the channel or the Stop-hook fallback, is a read receipt only: the
operation stays published and the fence stays up until `reconcile_input`
settles it. After reconciliation the revision has moved, so a
continuation stamped before the prompt is superseded, and a child receipt
is re-minted only while the seat still has a continuable assignment. Orientation exposes
the latest human input, the unreconciled inputs, whether continuation is
fenced, and the last compaction.

## Stamping and admission

Migration 0098 also adds `lead_terminal_wakes.intent_revision` and
`lead_continuations.intent_revision`; `children.*` receipts carry
`intent_revision` inside `result_json`. Each automatic continuation is
stamped with the revision current when it was committed. Every
`work_ready` wake, whether the daemon's replenish wake or an operator
`continue_work`, is stamped with the one canonical `work_ready_revision`
over its issue set, and admission recomputes exactly that function. The
`work_ready` turn key becomes `work-ready:<ids>#<revision prefix>`, so a
superseded stale wake is re-committed as a new turn identity when the
set is still runnable under the new revision.

`admit_continuation` is the ONE predicate every delivery path runs,
inside the delivery transaction on the same connection: the Stop-hook
fallback poll's claim in `LeadIntakePoll._acquire`, and the channel
hub's enqueue transaction in `_send_event`, which both new sends and
reconnect replay pass through. The hub's `publish` pre-check only avoids
minting events; the enqueue transaction is authoritative, so a pause or
correction committed between the two sends no bytes. Because a
correction, a pause, or a supersession is itself a write, it cannot
land between the check and the delivery write, and a refused transport
never rolls back the stale or held state the admission recorded.

A `children.completed` or `children.refill` receipt separates the fact
from the authority: the child rows and the receipt's result are
retained unconditionally, but the receipt is delivered only while the
seat has at least one continuable assignment. A seat whose every
assignment is cancelled, terminal, or on hold gets its receipt
superseded without a re-mint, with the non-continuable issues named;
a mixed seat still delivers and re-orients through work-context.

| Packet | Not paused | Project paused |
| --- | --- | --- |
| `HERMES_CORRECTION_READY` | deliver | deliver |
| `HERMES_ASSIGNMENT_READY` | deliver | held |
| `HERMES_WORK_READY`, unstamped | deliver | held |
| `HERMES_WORK_READY`, stamped and current | deliver | held |
| `HERMES_WORK_READY`, stamped and stale, or any issue no longer continuable | wake CAS-superseded, `continuation.stale_superseded` journaled | held |
| control `children.*`, stamped and stale | receipt superseded and re-minted under the current revision (`refreshed_from`) | held |
| every other control kind | deliver | deliver |

A missing or terminal source packet, such as a superseded or already
delivered wake, an acknowledged or superseded receipt, or a
non-published assignment, is never an admission no-op. Admission
refuses transport with no writes, the hub supersedes its own channel
event, and the fallback poll offers nothing, so a reconnect replay can
never resend a packet another supported path already settled.

`held` writes nothing but a single `continuation.held_paused` (or
`continuation.held_unreconciled`) event per packet; the packet stays
pending and is re-evaluated after `resume` or reconciliation. A
pause is a durable row, so it holds across daemon and session restart,
and `commit_work_ready`, `_dispatch_idle_lead`, and `continue_work` all
refuse to mint new automatic continuations while it exists.

## Orientation and checkpoints

`work-context` reports, per assignment, the instruction provenance and
the full `IssueIntent`, and at the top level the seat revision, the
pause, and `stale_continuations`: each superseded continuation with the
ORIGINAL identities of the effects it covered (children in flight,
children completed, the live assignment, any submitted candidate SHA).
Nothing is mutated by that projection: cancellation stops future
automatic work; completed effects stay completed and uncertain effects
stay listed until their own evidence settles them. The
`worktree.checkpointed` receipt carries the controlling owner's issue
revision, the seat revision, the owner session, and the assignment id,
so the last checkpoint and the next orientation name the same
controlling revision, and both move on a native human correction or an
assignment supersede.

## What this change does not do

* It does not add a goal store or re-inject content at compaction. The
  native `SessionStart` compaction boundary is journaled, and after
  compaction or restart the seat re-reads `work-context` (INFRA-245),
  which carries the current revision, provenance, latest human input,
  and last compaction; every continuation admission re-reads the
  current revision regardless.
* It does not interrupt a running native turn. Pause and cancellation
  prevent FUTURE automatic execution; in-flight children finish and are
  reported against their original identities.
* It does not reopen INFRA-213's epoch mechanics; `assignment-supersede`
  remains the correction path and now records `human` provenance.
