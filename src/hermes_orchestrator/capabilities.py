"""INFRA-545: the capability registry and the per-role command cards.

One module-level table, :data:`CAPABILITIES`, annotates the launcher
subcommands (and ``hermes-command`` intents) a seat role actually runs:
which roles use it, its one-line purpose, whether it reads or writes
durable state, and the refusal codes it is known to answer with. Nothing
else is hand-written: the parameters come from the REAL argparse parser
(``cli._parser``) or the real ``hermes-command`` pydantic models
(``hermes_tools.HermesCommand``), and every refusal code must be one
:mod:`hermes_orchestrator.refusals` (INFRA-544) enumerates.

:func:`render_card` turns the table into a short command card per role,
and :func:`write_cards` places each card at the top of that role's
checked-in prompt file between :data:`CARD_BEGIN` / :data:`CARD_END`
markers. The prompt file is what every launch path already resolves
(``seat_packages._resolve_snapshot`` for a bound seat package, the lane
``prompt_files`` for a legacy ``--append-system-prompt-file`` launch),
so the card rides every launch with no new loader. The cards are
generated files checked into the repository;
``tests/test_capability_cards.py`` regenerates them and fails on any
difference, so a parser, model or table change that is not regenerated
fails CI.

Regenerate with ``uv run python -m hermes_orchestrator.capabilities
--write``; ``--check`` reports stale files and exits 1.
"""

from __future__ import annotations

import argparse
import sys
import types
import typing
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from hermes_orchestrator.command_names import CLI_LAUNCHER, LEGACY_INTENT_COMMAND

Access = Literal["read", "write"]

#: The roles a card is generated for. ``harness`` is the operational
#: testing lane (``start-lane --lane harness``), which is launched but is
#: not a seat-package role.
CARD_ROLES: tuple[str, ...] = ("implementer", "merger", "orchestrator", "harness")

#: The display name each card is headed with.
ROLE_TITLES: dict[str, str] = {
    "implementer": "Builder",
    "merger": "Reviewer",
    "orchestrator": "Coordinator",
    "harness": "harness lane",
}

#: Which checked-in prompt carries which role's card. Both runtimes of a
#: role carry the same card.
CARD_TARGETS: dict[str, str] = {
    "claude-lead.md": "implementer",
    "codex-lead.md": "implementer",
    "claude-merger.md": "merger",
    "codex-merger.md": "merger",
    "claude-coordinator.md": "orchestrator",
    "hermes-orchestrator.md": "orchestrator",
    "claude-harness.md": "harness",
}

CARD_BEGIN = "<!-- command-card:begin"
CARD_END = "<!-- command-card:end -->"

#: The global flags every subcommand accepts; never repeated per line.
_GLOBAL_FLAGS = frozenset({"--repo-root", "--state-dir", "-h", "--help"})


@dataclass(frozen=True, slots=True)
class Capability:
    """One annotated launcher command.

    ``command`` is the CLI subcommand path (``"merge aggregate integrate"``)
    or, for an intent, ``"hermes-command <intent>"``. ``omit`` names
    optional flags left off the card because the role never passes them.
    """

    command: str
    roles: frozenset[str]
    purpose: str
    access: Access
    refusals: tuple[str, ...] = ()
    omit: tuple[str, ...] = ()

    @property
    def intent(self) -> str | None:
        prefix = f"{LEGACY_INTENT_COMMAND} "
        if self.command.startswith(prefix):
            return self.command[len(prefix):]
        return None


def _cap(
    command: str,
    roles: str,
    purpose: str,
    access: Access = "read",
    refusals: Iterable[str] = (),
    omit: Iterable[str] = (),
) -> Capability:
    return Capability(
        command=command,
        roles=frozenset(roles.split()),
        purpose=purpose,
        access=access,
        refusals=tuple(refusals),
        omit=tuple(omit),
    )


_B, _R, _C, _H = "implementer", "merger", "orchestrator", "harness"
_ALL = f"{_B} {_R} {_C} {_H}"
_HC = LEGACY_INTENT_COMMAND

#: The registry. Order is card order within each role.
CAPABILITIES: tuple[Capability, ...] = (
    # -- orientation reads, every role ---------------------------------
    _cap("env", _ALL, "live config root and state directory"),
    _cap(
        "work-context",
        f"{_B} {_C} {_H}",
        "this seat's assignment, worktree, capacity, corrections and "
        "unreconciled_inputs",
    ),
    _cap(
        "explain",
        _ALL,
        "`issue`: one issue end to end, ending in the exact next command; "
        "`job`: one background job's last run, exit status and next run",
    ),
    _cap(
        "stuck",
        _ALL,
        "every stuck state with its refusal code and clearing command",
    ),
    _cap("board", f"{_C} {_H}", "one-screen board per project"),
    # -- Coordinator reads ---------------------------------------------
    _cap("system status", _C, "daemon, seats, bindings and lost-binding notices"),
    _cap("system-status", _C, "system operating state (wind-down, holds)"),
    _cap("queue-list", _C, "admitted issues and their queue state"),
    _cap("graph show", _C, "the project's work graph"),
    _cap("graph inspect", _C, "one graph node and its evidence"),
    _cap("roles status", _C, "role bindings, adoption and binding_drift"),
    _cap("orientation", _C, "one session's orientation record"),
    _cap("observe", _C, "bounded observation pass"),
    # -- Builder -------------------------------------------------------
    # INFRA-599: the ONE command for any offer (assignment, control,
    # work, correction, seat packet); the two below stay for scripts.
    _cap(
        "next",
        f"{_B} {_R} {_H}",
        "take whatever is on offer for this session in one step: summary, "
        "acknowledgement and the exact next command",
        "write",
    ),
    _cap(
        "packet fetch",
        f"{_B} {_H}",
        "an assignment or control packet body (--offer only for a "
        "Stop-boundary offer)",
    ),
    _cap(
        "packet ack",
        f"{_B} {_H}",
        "confirm an offered packet (control packets stay pending until "
        "you do)",
        "write",
    ),
    _cap(
        "issue claim",
        _B,
        "take a work-ready issue that is not yet assigned to you",
        "write",
        omit=("--lane", "--assignment-kind"),
    ),
    _cap(
        "issue submit",
        _B,
        "submit a committed, pushed candidate (--correction names the "
        "correction it implements)",
        "write",
        refusals=("correction_binding_required", "seat_runtime_thread_unavailable"),
    ),
    _cap(
        "tools scratch-worktree add",
        _B,
        "a throwaway scratch checkout the cleanup sweep can see",
        "write",
    ),
    _cap(
        "tools scratch-worktree remove",
        _B,
        "retire a pushed scratch checkout",
        "write",
    ),
    _cap(
        "submit-handoff",
        _B,
        "return the structured handoff Harness requested",
        "write",
    ),
    _cap(
        "decision",
        _B,
        "request a product decision you may not make: records it, parks "
        "your issue, posts the Linear comment and wakes the Coordinator",
        "write",
        refusals=("decision_request_not_owner",),
    ),
    _cap(
        f"{_HC} fetch_correction",
        f"{_B} {_H}",
        "the complete correction record (the only way to read one)",
    ),
    _cap(
        f"{_HC} ack_correction",
        f"{_B} {_H}",
        "confirm a fetched correction: observed_count = its declared_count",
        "write",
    ),
    _cap(
        f"{_HC} reconcile_input",
        f"{_B} {_C}",
        "settle one unreconciled_inputs entry",
        "write",
    ),
    _cap(
        f"{_HC} create_packet",
        _B,
        "optional durable record of a child delegation",
        "write",
    ),
    # -- Reviewer ------------------------------------------------------
    _cap(
        "review-context",
        _R,
        "your project, thread/generation, the outstanding candidate and "
        "every packet you hold, in the order you work them (pending_packet: "
        "the first unfetched); packet-fetch any of them",
    ),
    _cap("packet-fetch", _R, "the exact body of an assigned packet"),
    _cap(
        "review submit",
        _R,
        "submit the verdict document for the assigned candidate",
        "write",
    ),
    _cap(
        "review fix",
        _R,
        "commit and push the one bounded reviewer-fix, with its verdict",
        "write",
    ),
    _cap(
        "advance-review",
        _R,
        "record an advance-review finding for a queued candidate",
        "write",
    ),
    _cap(
        "review hold",
        _R,
        "hold an approved review behind a prerequisite candidate",
        "write",
        refusals=("hold_conflict",),
    ),
    _cap("review-hold-revision", _R, "a hold's current revision"),
    _cap(
        "review resume",
        _R,
        "release a hold once the prerequisite merged and settled",
        "write",
        refusals=("no_recorded_hold", "wake_not_held", "prerequisite_not_settled"),
    ),
    _cap(
        "review-reassess",
        _R,
        "rebind a hold to a replaced prerequisite's successor",
        "write",
        refusals=(
            "no_recorded_hold",
            "wake_not_held",
            "stale_revision",
            "successor_unknown",
            "aggregate_revision_drift",
            "aggregate_publication_pending",
        ),
    ),
    _cap(
        "merge ci-repair merged",
        _R,
        "record a merged bounded CI repair: --merge-sha is the failed "
        "merge; --pr, --branch, --corrective-head and "
        "--corrective-merge-sha are the corrective pull request's number, "
        "branch, head commit and merge commit",
        "write",
        refusals=("corrective_pr_unproven",),
    ),
    _cap(
        "merge ci-repair escalate",
        _R,
        "return a broad CI failure to the Builder as a correction",
        "write",
        refusals=("ambiguous_escalation",),
    ),
    _cap(
        "merge aggregate open",
        _R,
        "open a Reviewer-owned aggregate",
        "write",
    ),
    _cap(
        "merge aggregate integrate",
        _R,
        "stack one approved member (build, leased push, record)",
        "write",
    ),
    _cap(
        "merge aggregate prepare",
        _R,
        "long path for a conflict-resolved head: prepare, push, stack",
        "write",
    ),
    _cap("merge aggregate stack", _R, "record a pushed combined head", "write"),
    _cap(
        "merge aggregate finalize",
        _R,
        "authorize the exact combined head to merge",
        "write",
    ),
    _cap(
        "merge aggregate land",
        _R,
        "merge a finalized Reviewer-owned aggregate once CI is green",
        "write",
        refusals=("member_unapproved", "merge_in_flight"),
    ),
    _cap(
        "merge aggregate exclude",
        _R,
        "take one member out and return it as a correction",
        "write",
    ),
    _cap(
        "merge aggregate redesignate",
        _R,
        "move the founding identity; at the tracked head (no founder "
        "change) it returns a finalized designation to accepting",
        "write",
    ),
    _cap(
        "merge aggregate release", _R, "release an aggregate designation", "write"
    ),
    _cap(
        "merge aggregate reconcile",
        _R,
        "resolve an interrupted publication (safe to repeat)",
        "write",
    ),
    # -- Coordinator writes --------------------------------------------
    _cap(
        "seat brief",
        _C,
        "durable, acknowledged lead instruction by project and lane "
        "(the form under `tell`)",
        "write",
    ),
    _cap(
        "tell",
        _C,
        "durable, acknowledged instruction to a lead seat by session id, "
        "project:lane, lane, project or profile alias (never types into "
        "a pane); the same packet as lead-instruct",
        "write",
        refusals=("seat_alias_unknown", "seat_alias_ambiguous"),
    ),
    _cap(
        "seat-state",
        _C,
        "compact, read-only seat status: busy/idle/waiting from the "
        "turn journal, held claims, active children, account and pending "
        "seat decisions; context is unknown for interactive seats (no "
        "durable source; never scrapes a pane)",
        "read",
        refusals=("seat_alias_unknown", "seat_alias_ambiguous"),
    ),
    _cap(
        "queue-add",
        _C,
        "admit an issue, binding its roadmap node in the same step",
        "write",
    ),
    _cap(
        "work add",
        _C,
        "new work in one idempotent step: Linear issue, graph node and "
        "edges, admission and a lead instruction",
        "write",
        refusals=("work_add_unknown_project", "work_add_linear_pending"),
    ),
    _cap(
        "issue park",
        _C,
        "hold a queued or idle in_development issue: pause it and "
        "supersede its idle assignment; lease and claim are kept",
        "write",
        refusals=(
            "settle_unknown_issue",
            "work_park_not_parkable",
            "work_park_live_work",
        ),
    ),
    _cap(
        "issue unpark",
        _C,
        "release a paused issue to queued and re-dispatch it on its kept "
        "worktree lease",
        "write",
        refusals=(
            "settle_unknown_issue",
            "work_unpark_not_parked",
            "work_unpark_redispatch_refused",
        ),
    ),
    _cap(
        "issue release",
        _C,
        "release an idle claimed/assigned issue in one step: supersede its "
        "assignment, close its claim, request its lease cleanup, requeue it",
        "write",
        refusals=(
            "settle_unknown_issue",
            "issue_release_live_execution",
            "issue_release_live_work",
            "issue_release_checkout_worked",
            "issue_release_not_releasable",
            "issue_release_state_changed",
        ),
    ),
    _cap(
        "issue complete",
        _C,
        "show, dispose (with --evidence) and complete an issue's "
        "blocking completion residuals in one step; --superseded-by "
        "settles a folded issue while its cell is active",
        "write",
        refusals=(
            "residual_not_disposable",
            "settle_unknown_issue",
            "issue_in_active_cell",
            "superseded_by_invalid",
        ),
    ),
    _cap(
        "graph reconcile",
        _C,
        "bounded, evidence-driven graph reconciliation",
        "write",
    ),
    _cap(
        "seat rotate",
        _H,
        "drive (or resume) one cell's lead rotation; --abandon closes a "
        "rotation whose replacement never registered, retiring that seat",
        "write",
        refusals=(
            "abandon_required",
            "no_open_attempt",
            "replacement_active",
            "rotation_owner_live",
            "template_unresolved",
        ),
    ),
    _cap(
        "roles switch-clear",
        _H,
        "resolve a merger runtime switch's unresolved thread/start "
        "record: --thread asserts the Codex task it named is gone; "
        "--release-fence instead releases the switch's channel fence "
        "(replacing, merger_switch:*), touching no thread/start record",
        "write",
        refusals=("switch_start_has_task", "switch_record_not_found"),
    ),
    _cap(f"{_HC} pending_operator_decisions", _C, "operator decision inbox"),
    _cap(f"{_HC} next_operator_decision", _C, "the highest-priority decision"),
    _cap(
        f"{_HC} apply_operator_decision",
        _C,
        "resolve a decision with a stated reason (answer + who in "
        "source_message); a product decision's issue unparks and its seat "
        "is woken",
        "write",
        refusals=("decision_not_pending",),
    ),
    _cap(
        f"{_HC} raise_operator_decision",
        _C,
        "escalate to the operator",
        "write",
    ),
    _cap(f"{_HC} pending_instructions", _C, "durable instruction inbox"),
    _cap(f"{_HC} fetch_instruction", _C, "one instruction's body"),
    _cap(
        f"{_HC} instruction_disposition",
        _C,
        "close an instruction out",
        "write",
    ),
    _cap(f"{_HC} pending_wakes", _C, "stalled wake inbox"),
    _cap(
        f"{_HC} ack_wake",
        _C,
        "acknowledge a wake only after acting on it",
        "write",
    ),
    _cap(
        f"{_HC} continue_work",
        _C,
        "continue a bound seat's assigned issue",
        "write",
    ),
    _cap(
        f"{_HC} retry",
        _C,
        "re-drive a positively transient failure",
        "write",
    ),
    _cap(f"{_HC} reprioritize", _C, "change an admitted issue's priority", "write"),
    _cap(
        f"{_HC} accept_packet",
        _C,
        "accept a subagent packet with evidence",
        "write",
    ),
    _cap(f"{_HC} reject_packet", _C, "reject a subagent packet", "write"),
    _cap(
        f"{_HC} retire_packet",
        _C,
        "retire a packet that never launched",
        "write",
    ),
    _cap(
        f"{_HC} adopt_packet",
        _C,
        "adopt an already-running invocation as the packet",
        "write",
    ),
    _cap(
        f"{_HC} relinquish_worktree_writer",
        _C,
        "answer a writer_quiesce_requested operation",
        "write",
    ),
    _cap(
        f"{_HC} request_coordinator_restart",
        _C,
        "claude-code Coordinator only: restart fresh at a boundary -- "
        "request, then rewrite handoffs/coordinator.md; cancel=true "
        "discards",
        "write",
    ),
)


# -- parameter derivation ----------------------------------------------


def _subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def find_parser(
    root: argparse.ArgumentParser, command: str
) -> argparse.ArgumentParser:
    """The argparse parser for one subcommand path; ``KeyError`` when the
    real CLI has no such command."""

    parser = root
    for word in command.split():
        choices = _subparsers(parser)
        if word not in choices:
            raise KeyError(command)
        parser = choices[word]
    return parser


def _choices_text(choices: Sequence[object]) -> str:
    return "|".join(str(choice) for choice in choices)


def argparse_params(parser: argparse.ArgumentParser, omit: Iterable[str] = ()) -> str:
    """The parameter text for one subcommand, read from its parser.

    Positionals render as ``<dest>`` (or their metavar or choices); a
    required value flag as ``--flag=`` (its value named by the flag itself) or
    ``--flag=<value>``; an optional one inside ``[...]``, and a switch as
    ``[--flag]``. ``--json`` and the global flags are
    left out (every card states them once).
    """

    omitted = set(omit) | {"--json"}
    words: list[str] = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            continue
        if action.help == argparse.SUPPRESS:
            continue
        if not action.option_strings:
            if action.choices is not None:
                words.append(_choices_text(list(action.choices)))
            elif isinstance(action.metavar, str):
                words.append(f"<{action.metavar}>")
            else:
                words.append(f"<{action.dest}>")
            continue
        flag = max(action.option_strings, key=len)
        if flag in _GLOBAL_FLAGS or flag in omitted:
            continue
        takes_value = action.nargs != 0
        if takes_value:
            if action.choices is not None and len(list(action.choices)) <= 6:
                value = f"<{_choices_text(list(action.choices))}>"
            elif isinstance(action.metavar, str):
                value = f"<{action.metavar.lower()}>"
            else:
                value = ""
            if value == f"<{flag.lstrip('-')}>":
                value = ""
            text = f"{flag}={value}"
        else:
            text = flag
        words.append(text if action.required else f"[{text}]")
    return " ".join(words)


def _literal_choices(annotation: object) -> tuple[object, ...] | None:
    origin = typing.get_origin(annotation)
    if origin is Literal:
        return typing.get_args(annotation)
    if origin in (typing.Union, types.UnionType):
        for arg in typing.get_args(annotation):
            found = _literal_choices(arg)
            if found is not None:
                return found
    if origin is typing.Annotated:
        return _literal_choices(typing.get_args(annotation)[0])
    return None


def intent_models() -> dict[str, type]:
    """``intent`` -> its pydantic command model, from the real
    ``hermes-command`` discriminated union."""

    from hermes_orchestrator.hermes_tools import HermesCommand

    union = typing.get_args(HermesCommand)[0]
    models: dict[str, type] = {}
    for model in typing.get_args(union):
        intent = typing.get_args(model.model_fields["intent"].annotation)[0]
        models[str(intent)] = model
    return models


def _bound(metadata: Iterable[object], names: tuple[str, ...]) -> object:
    for item in metadata:
        for name in names:
            value = getattr(item, name, None)
            if value is not None:
                return value
    return None


def _shape(annotation: object, metadata: Iterable[object] = ()) -> str | None:
    """The value shape a field needs beyond its name, read from its
    annotation: a fixed choice ``a|b``, an integer range ``0-3``, a list
    ``[...]`` (of a nested model's ``{fields}``; ``1+`` when it may not
    be empty) or a mapping ``{str:str}``. ``None`` for a plain value."""

    metadata = tuple(metadata)
    choices = _literal_choices(annotation)
    if choices is not None:
        return _choices_text(choices)
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        members = [a for a in typing.get_args(annotation) if a is not type(None)]
        return _shape(members[0], metadata) if len(members) == 1 else None
    if origin is typing.Annotated:
        inner, *extra = typing.get_args(annotation)
        return _shape(inner, (*metadata, *extra))
    if annotation is int:
        low = _bound(metadata, ("ge",))
        high = _bound(metadata, ("le",))
        if low is not None and high is not None:
            return f"{low}-{high}"
        return f"{low}+" if low is not None else None
    if origin is list:
        (item,) = typing.get_args(annotation)
        fields = getattr(item, "model_fields", None)
        if fields:
            inner = "{" + " ".join(fields) + "}"
        else:
            base = item
            if typing.get_origin(item) is typing.Annotated:
                base = typing.get_args(item)[0]
            inner = getattr(base, "__name__", "value")
        least = _bound(metadata, ("min_length",))
        return f"[{inner},...]" + (f"{least}+" if least else "")
    if origin is dict:
        key, value = typing.get_args(annotation)
        return f"{{{key.__name__}:{value.__name__}}}"
    return None


def intent_params(model: type) -> str:
    """The field text for one intent: ``name`` required, ``[name]``
    optional, ``name=<shape>`` when the value has a shape (see
    :func:`_shape`)."""

    words: list[str] = []
    for name, field in model.model_fields.items():  # type: ignore[attr-defined]
        if name == "intent":
            continue
        shape = _shape(field.annotation, field.metadata)
        text = name if shape is None else f"{name}={shape}"
        words.append(text if field.is_required() else f"[{text}]")
    return " ".join(words)


def _cli_parser() -> argparse.ArgumentParser:
    from hermes_orchestrator import cli

    return cli._parser()


def params_for(
    capability: Capability,
    *,
    parser: argparse.ArgumentParser | None = None,
    models: dict[str, type] | None = None,
) -> str:
    intent = capability.intent
    if intent is not None:
        models = intent_models() if models is None else models
        return intent_params(models[intent])
    parser = _cli_parser() if parser is None else parser
    return argparse_params(find_parser(parser, capability.command), capability.omit)


# -- rendering ---------------------------------------------------------


def capabilities_for(role: str) -> tuple[Capability, ...]:
    return tuple(c for c in CAPABILITIES if role in c.roles)


def has_clear(code: str) -> bool:
    """Whether a refusal ``code`` prints a supported ``refusal.clear``
    (an INFRA-544 :data:`~hermes_orchestrator.refusals.PENDING_CLEAR`
    code has none)."""

    from hermes_orchestrator.refusals import PENDING_CLEAR

    return code not in PENDING_CLEAR


def _line(capability: Capability, params: str, *, json_flag: bool = True) -> str:
    mark = "R" if capability.access == "read" else "W"
    intent = capability.intent
    if intent is not None:
        call = f"{intent} {{{params}}}" if params else intent
    else:
        call = f"{capability.command} {params}".rstrip()
    line = f"- {mark} `{call}` -- {capability.purpose}"
    if not json_flag:
        line += " (no `--json`)"
    if capability.refusals:
        codes = [c if has_clear(c) else f"{c}*" for c in capability.refusals]
        line += f"; refuses {', '.join(codes)}"
    return line


def _takes_json(parser: argparse.ArgumentParser, capability: Capability) -> bool:
    sub = find_parser(parser, capability.command)
    return any("--json" in action.option_strings for action in sub._actions)


def render_card(
    role: str,
    *,
    parser: argparse.ArgumentParser | None = None,
    models: dict[str, type] | None = None,
) -> str:
    """The generated command card for ``role`` (with its markers)."""

    parser = _cli_parser() if parser is None else parser
    models = intent_models() if models is None else models
    entries = capabilities_for(role)
    cli_lines = [
        _line(
            c,
            params_for(c, parser=parser, models=models),
            json_flag=_takes_json(parser, c),
        )
        for c in entries
        if c.intent is None
    ]
    intent_lines = [
        _line(c, params_for(c, parser=parser, models=models))
        for c in entries
        if c.intent is not None
    ]
    launcher = f"$HOME/.local/share/hermes-orchestrator/bin/{CLI_LAUNCHER}"
    lines = [
        f"{CARD_BEGIN} role={role}; generated: python -m "
        "hermes_orchestrator.capabilities --write -->",
        f"## Command card: {ROLE_TITLES[role]}",
        f"Run as `{launcher} <command>`, never a checkout's own CLI. "
        "R reads, W writes durable state; `--flag=` takes a value; "
        "`[...]` is optional; add "
        "`--json` for JSON. A refusal's `refusal.clear`, when it prints one, is "
        "the fix; a `*` code has none, so follow the prose.",
        *cli_lines,
    ]
    if intent_lines:
        lines += [
            f"Intents: `{LEGACY_INTENT_COMMAND} --json "
            "'{\"intent\":\"<intent>\",\"<field>\":<value>,...}'` "
            "(exact field names, else `invalid_command`):",
            *intent_lines,
        ]
    lines.append(CARD_END)
    return "\n".join(lines) + "\n"


def strip_card(text: str) -> str:
    """``text`` with its generated card (and the blank line after it)
    removed; ``text`` unchanged when it carries none."""

    start = text.find(CARD_BEGIN)
    if start < 0:
        return text
    end = text.find(CARD_END, start)
    if end < 0:
        return text
    rest = text[end + len(CARD_END):].lstrip("\n")
    return text[:start] + rest


def card_of(text: str) -> str | None:
    """The generated card carried by ``text``, markers included."""

    start = text.find(CARD_BEGIN)
    if start < 0:
        return None
    end = text.find(CARD_END, start)
    if end < 0:
        return None
    return text[start:end + len(CARD_END)] + "\n"


def with_card(text: str, card: str) -> str:
    """``text`` with ``card`` at its top, replacing any card it carries."""

    return f"{card}\n{strip_card(text).lstrip(chr(10))}"


def prompts_dir(repo_root: Path | None = None) -> Path:
    root = Path(__file__).resolve().parents[2] if repo_root is None else repo_root
    return root / "prompts"


def expected_prompts(repo_root: Path | None = None) -> dict[Path, str]:
    """Every card-carrying prompt path and the text it must hold."""

    parser = _cli_parser()
    models = intent_models()
    cards = {
        role: render_card(role, parser=parser, models=models)
        for role in CARD_ROLES
    }
    directory = prompts_dir(repo_root)
    expected: dict[Path, str] = {}
    for name, role in CARD_TARGETS.items():
        path = directory / name
        expected[path] = with_card(path.read_text(encoding="utf-8"), cards[role])
    return expected


def stale_prompts(repo_root: Path | None = None) -> list[Path]:
    return [
        path
        for path, text in expected_prompts(repo_root).items()
        if path.read_text(encoding="utf-8") != text
    ]


def write_cards(repo_root: Path | None = None) -> list[Path]:
    written: list[Path] = []
    for path, text in expected_prompts(repo_root).items():
        if path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
            written.append(path)
    return written


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m hermes_orchestrator.capabilities")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--repo-root", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.write:
        for path in write_cards(args.repo_root):
            print(f"wrote {path}")
        return 0
    stale = stale_prompts(args.repo_root)
    for path in stale:
        print(f"stale command card: {path}", file=sys.stderr)
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
