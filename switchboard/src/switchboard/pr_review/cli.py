"""``switchboard pr-review run|list|show|usage|learn|doctor``.

Ported from Harness ``pr_review/cli.py``. There is no ``serve``: the
gateway, workers and outbox run in the Switchboard daemon
(:mod:`switchboard.pr_review.service`). The read commands open the state
database like ``switchboard pr`` does; ``run`` reviews one PR from the
command line, in this process, under the operator's ``gh`` login.

``run`` is the thread rule's second user: ``run_review`` verifies on pool
threads, so its model sessions reach the fleet through a
:class:`~switchboard.pr_review.logins.LoopFleet` over a ``CoreFleet`` built
on a small event-loop thread, and the store callbacks it is handed hop onto
that loop too. This thread uses Core only before and after the review.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import json
import os
import socket
import sys
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from switchboard.config import Config, add_config_argument
from switchboard.core.service import Core
from switchboard.core.store import checkpoint_passive
from switchboard.pr_review.config import (
    PrReviewConfig,
    PrReviewConfigError,
    load_pr_review_config,
)
from switchboard.pr_review.github import (
    GhGitHub,
    GitHubError,
    configure_gh,
    parse_pr_ref,
)
from switchboard.pr_review.logins import CoreFleet, LoopFleet, session_factory
from switchboard.pr_review.review import ReviewOutcome, run_review
from switchboard.pr_review.sessions import Session
from switchboard.pr_review.shadow import add_shadow_parser
from switchboard.pr_review.store import LeaseLost, PrReviewStore, ReviewRequest, new_id
from switchboard.pr_review.worker import (
    Poster,
    ProfileUnknown,
    choose_profile,
    drain_effects,
    record_outcome,
    ref_of,
    requester_label,
)
from switchboard.pr_review.workspace import Workspaces

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2

T = TypeVar("T")
SessionsFor = Callable[[Any], Callable[[str], Session]]


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser(
        "pr-review",
        help="the Slack PR reviewer (the service itself runs in the daemon)",
    )
    noun = top.add_subparsers(dest="pr_review_command", required=True)

    run = noun.add_parser(
        "run",
        help=(
            "review one PR now (outside Slack) and post a review under the "
            "daemon's gh login; --dry-run prints it and posts nothing"
        ),
    )
    run.add_argument("pr", help="a PR link or owner/repo#number")
    run.add_argument(
        "--profile", default=None, help="an execution profile id (default: auto)"
    )
    run.add_argument(
        "--context",
        action="append",
        default=[],
        help="a repository path to read at the merge base (repeatable)",
    )
    run.add_argument(
        "--force",
        action="store_true",
        help="review the PR's head even if it was already reviewed",
    )
    run.add_argument(
        "--full",
        action="store_true",
        help=(
            "review the whole PR even when it has an earlier posted review "
            "(default: review only what changed since that review)"
        ),
    )
    run.add_argument("--dry-run", action="store_true")
    run.add_argument(
        "--replay",
        action="store_true",
        help=(
            "review a merged or closed PR's final head; implies --dry-run, "
            "--force and --full, so nothing is posted"
        ),
    )
    run.add_argument(
        "--guidance-ref",
        default=None,
        help=(
            "with --replay: read the repository's guidance files at this ref "
            "(e.g. main) instead of the PR's merge base, to try a docs rule "
            "change on PRs merged before it"
        ),
    )
    run.add_argument("--json", action="store_true")

    listing = noun.add_parser("list", help="recent PR review requests; read-only")
    listing.add_argument("--state", default=None)
    listing.add_argument("--limit", type=int, default=20)
    listing.add_argument("--json", action="store_true")

    show = noun.add_parser(
        "show",
        help="one PR review request with its runs, calls and full findings; read-only",
    )
    show.add_argument("request_id")
    show.add_argument("--json", action="store_true")

    doctor = noun.add_parser(
        "doctor",
        help=(
            "check Slack tokens, gh login and repo access, review knowledge, "
            "Claude/Codex accounts and the sandbox; changes nothing"
        ),
    )
    doctor.add_argument("--no-sandbox-probe", action="store_true")
    doctor.add_argument(
        "--live",
        action="store_true",
        help=(
            "also make one small real call per configured login under the review "
            "isolation, told to read a canary file outside the review (it must not)"
        ),
    )
    doctor.add_argument("--json", action="store_true")

    usage = noun.add_parser(
        "usage",
        help=(
            "model calls and tokens (fresh, cached, output) per day, repository, "
            "review scope (full / incremental) and role, and the shell commands "
            "Codex sessions ran (calls, output size, failures); read-only"
        ),
    )
    usage.add_argument("--days", type=int, default=7)
    usage.add_argument("--json", action="store_true")

    learn = noun.add_parser(
        "learn",
        help=(
            "the calibration brief: what became of each finding (resolved, "
            "withdrawn, still open), what the verifier refuted and what a later "
            "round raised late; read-only, writes files only with --out"
        ),
    )
    learn.add_argument("--days", type=int, default=7)
    learn.add_argument(
        "--out",
        type=Path,
        default=None,
        help="a directory to write <date>-pr-review-brief.md and .json into",
    )
    learn.add_argument("--json", action="store_true")
    for parser in noun.choices.values():
        add_config_argument(parser)
    # The shadow parser adds its own --config; register it after the loop.
    add_shadow_parser(noun)


def _emit(payload: Any, *, as_json: bool, human: str) -> None:
    print(
        json.dumps(payload, indent=2, sort_keys=True, default=str) if as_json else human
    )


class LoopThread:
    """An event loop on its own thread: where Core's fleet calls run while the
    review engine works on other threads (the thread rule)."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self.loop.run_forever, name="pr-review-cli-loop", daemon=True
        )
        self._thread.start()

    def call(self, fn: Callable[[], T], timeout: float = 60.0) -> T:
        async def run() -> T:
            return fn()

        return asyncio.run_coroutine_threadsafe(run(), self.loop).result(timeout)

    def run_async(self, coro: Any, timeout: float = 600.0) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def every(self, seconds: float, fn: Callable[[], object]) -> None:
        """Call ``fn`` on the loop every ``seconds`` until :meth:`stop`."""

        async def tick() -> None:
            while True:
                await asyncio.sleep(seconds)
                with contextlib.suppress(Exception):
                    fn()

        async def start() -> asyncio.Task[None]:
            return asyncio.create_task(tick(), name="pr-review-cli-lease")

        self._ticker: asyncio.Task[None] | None = self.run_async(start(), 60)

    def stop(self) -> None:
        """Cancel the ticker and wait for it to end (077 F4: no "Task was
        destroyed but it is pending"), then stop and close the loop."""

        ticker = getattr(self, "_ticker", None)
        if ticker is not None:

            async def cancelled() -> None:
                ticker.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await ticker

            with contextlib.suppress(Exception):
                self.run_async(cancelled(), timeout=5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(5)
        if not self._thread.is_alive():
            self.loop.close()


def run(
    args: argparse.Namespace,
    config: Config,
    *,
    core: Core | None = None,
    github: GhGitHub | None = None,
    review: Callable[..., ReviewOutcome] = run_review,
    sessions: SessionsFor | None = None,
    doctor_options: dict[str, Any] | None = None,
    renew_every: float | None = None,
) -> int:
    """Dispatch one ``pr-review`` command. ``core``, ``github``, ``review``,
    ``sessions`` and ``doctor_options`` are seams tests replace."""

    command = args.pr_review_command
    if command == "shadow":
        # Loads its own config and opens its own state; returns an exit code.
        return int(args.handler(args))
    as_json = bool(getattr(args, "json", False))
    config_dir = Path(args.config)
    try:
        cfg = load_pr_review_config(config_dir)
    except PrReviewConfigError as error:
        _emit(
            {"error": "pr_review_config_invalid", "detail": str(error)},
            as_json=as_json,
            human=f"pr-review: pr-review.yaml does not load: {error}",
        )
        return EXIT_CONFIG
    present = cfg is not None
    state_dir = config.settings.db_path.parent
    if command == "doctor":
        from switchboard.pr_review import doctor

        if github is None:
            configure_gh(config)
        checks = doctor.run_doctor(
            cfg=cfg or PrReviewConfig(),
            config=config,
            present=present,
            config_dir=config_dir,
            state_dir=state_dir,
            github=github,
            probe_sandbox=not args.no_sandbox_probe,
            live=args.live,
            **(doctor_options or {}),
        )
        _emit(
            [check.__dict__ for check in checks],
            as_json=as_json,
            human="\n".join(check.line() for check in checks),
        )
        return EXIT_FAILED if doctor.failed(checks) else EXIT_OK

    owned = core is None
    if core is None:
        from switchboard.prwatch.cli import open_core

        opened = open_core(config)
        if isinstance(opened, str):
            print(f"error: {' '.join(opened.split())}", file=sys.stderr)
            return EXIT_CONFIG
        core = opened
    try:
        store = PrReviewStore(core)
        if command == "list":
            return _list(args, store, as_json=as_json)
        if command == "show":
            return _show(args, store, as_json=as_json)
        if command in ("usage", "learn"):
            return _learning(args, core, as_json=as_json)
        assert command == "run"
        if cfg is None:
            _emit(
                {"error": "pr_review_config_absent"},
                as_json=as_json,
                human=f"pr-review: {config_dir / 'pr-review.yaml'} is absent",
            )
            return EXIT_CONFIG
        code = _run(
            args,
            config=config,
            cfg=cfg,
            core=core,
            store=store,
            state_dir=state_dir,
            github=github,
            review=review,
            sessions=sessions,
            renew_every=renew_every,
        )
        checkpoint_passive(core.conn)
        return code
    finally:
        if owned:
            core.conn.close()


def _list(args: argparse.Namespace, store: PrReviewStore, *, as_json: bool) -> int:
    rows = store.list_requests(state=args.state, limit=args.limit)
    _emit(
        {"requests": rows},
        as_json=as_json,
        human="\n".join(
            f"{r['request_id']}  {r['state']:<9}  "
            f"{r['repo']}#{r['pr_number']}  "
            f"{r['requester_name'] or r['requester']}  {r['created_at']}"
            + (f"  ({r['detail']})" if r["detail"] else "")
            for r in rows
        )
        or "no PR review requests",
    )
    return EXIT_OK


def _show(args: argparse.Namespace, store: PrReviewStore, *, as_json: bool) -> int:
    request = store.request(args.request_id)
    if request is None:
        _emit(
            {"error": "pr_review_request_unknown", "request_id": args.request_id},
            as_json=as_json,
            human=f"no PR review request {args.request_id}",
        )
        return EXIT_FAILED
    runs = store.runs_for(request.request_id)
    _emit(
        {"request": request.__dict__, "runs": runs},
        as_json=as_json,
        human=_show_human(request.__dict__, runs),
    )
    return EXIT_OK


def _call_line(call: dict[str, Any]) -> str:
    usage = call.get("usage") or {}
    tokens = ""
    if usage:
        total = int(usage.get("input_tokens") or 0)
        tokens = f"  in {total} / out {int(usage.get('output_tokens') or 0)}"
    line = (
        f"  {call.get('role', '?')}  {call.get('provider', '?')}/"
        f"{call.get('model') or '?'}  on {call.get('account') or '-'}  "
        f"{call.get('outcome', '?')}{tokens}"
    )
    if call.get("detail"):
        line += f"  ({call['detail']})"
    return line


def _show_human(request: dict[str, Any], runs: list[dict[str, Any]]) -> str:
    lines = [
        f"{request['request_id']}  {request['state']}  "
        f"{request['repo']}#{request['pr_number']}",
        f"requested by {request['requester_name'] or request['requester']} "
        f"({request['source']}); attempts {request['attempts']}",
    ]
    if request.get("detail"):
        lines.append(f"detail: {request['detail']}")
    for item in runs:
        lines.append("")
        lines.append(
            f"run {item['run_id']}  {item['outcome']}  head {item['head_sha'][:7]}  "
            f"release {item['release_id']}  profile {item['profile_id']}"
        )
        if item.get("final_status"):
            lines.append(f"status: {item['final_status']}")
        if item.get("github_review_url"):
            lines.append(f"review: {item['github_review_url']}")
        if item.get("error"):
            lines.append(f"error: {item['error']}")
        try:
            calls = json.loads(item.get("calls_json") or "[]")
        except ValueError:
            calls = []
        calls = [c for c in calls if isinstance(c, dict)]
        if calls:
            lines.append("calls:")
            lines += [_call_line(c) for c in calls]
        if item.get("body_markdown"):
            lines += ["", item["body_markdown"]]
    return "\n".join(lines)


def _learning(args: argparse.Namespace, core: Core, *, as_json: bool) -> int:
    from switchboard.pr_review import learning

    database = core.conn
    if args.pr_review_command == "usage":
        rows = learning.usage_rows(database, days=args.days)
        tools = learning.tool_rows(database, days=args.days)
        reads = learning.read_rows(database, days=args.days)
        human = learning.usage_table(rows) if rows else "no model calls"
        if tools:
            human += "\n\nShell commands in Codex sessions:\n" + learning.tool_table(
                tools
            )
        if reads:
            human += "\n\nLargest command outputs (what filled the context):\n"
            human += learning.read_table(reads)
        _emit(
            {"usage": rows, "tools": tools, "reads": reads},
            as_json=as_json,
            human=human,
        )
        return EXIT_OK
    now = datetime.now(UTC).isoformat(timespec="seconds")
    briefs = learning.build_brief(database, days=args.days)
    markdown = learning.brief_markdown(briefs, days=args.days, now=now)
    data = {"generated_at": now, "days": args.days, **learning.brief_json(briefs)}
    written: list[str] = []
    if args.out is not None:
        args.out.mkdir(parents=True, exist_ok=True)
        stem = args.out / f"{now[:10]}-pr-review-brief"
        stem.with_suffix(".md").write_text(markdown, encoding="utf-8")
        stem.with_suffix(".json").write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        written = [str(stem.with_suffix(".md")), str(stem.with_suffix(".json"))]
    _emit(
        {**data, "written": written},
        as_json=as_json,
        human=markdown + ("\nwrote " + ", ".join(written) if written else ""),
    )
    return EXIT_OK


# -- run -----------------------------------------------------------------------


def _owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:cli-{uuid.uuid4().hex[:6]}"


def _claim_now(
    store: PrReviewStore, request_id: str, owner: str, lease: timedelta
) -> ReviewRequest | None:
    return store.claim_next(owner, lease=lease, request_id=request_id)


def apply_replay(args: argparse.Namespace) -> None:
    """A replay is a read-only rerun of a finished PR: never post, never skip
    a head already reviewed, never review only the delta."""

    if getattr(args, "guidance_ref", None) and not getattr(args, "replay", False):
        raise SystemExit("--guidance-ref only works with --replay")
    if getattr(args, "replay", False):
        args.dry_run = args.force = args.full = True


def _run(
    args: argparse.Namespace,
    *,
    config: Config,
    cfg: PrReviewConfig,
    core: Core,
    store: PrReviewStore,
    state_dir: Path,
    github: GhGitHub | None,
    review: Callable[..., ReviewOutcome],
    sessions: SessionsFor | None,
    renew_every: float | None = None,
) -> int:
    as_json = bool(args.json)
    apply_replay(args)
    try:
        ref = parse_pr_ref(args.pr)
    except ValueError as error:
        _emit(
            {"error": "pr_review_bad_ref", "detail": str(error)},
            as_json=as_json,
            human=str(error),
        )
        return EXIT_CONFIG
    repo = cfg.serves(ref.owner, ref.repo)
    if repo is None:
        detail = f"{ref.full_name} is not served (repos: {', '.join(cfg.repos)})"
        _emit(
            {"error": "pr_review_repo_not_served", "detail": detail},
            as_json=as_json,
            human=detail,
        )
        return EXIT_CONFIG
    if github is None:
        configure_gh(config)
        github = GhGitHub()
    try:
        login = github.viewer()
    except GitHubError as error:
        _emit(
            {"error": "gh_unavailable", "detail": str(error)},
            as_json=as_json,
            human=str(error),
        )
        return EXIT_FAILED
    try:
        profile_id, profile = choose_profile(cfg, config, args.profile)
    except ProfileUnknown as error:
        _emit(
            {"error": "profile_unknown", "detail": str(error)},
            as_json=as_json,
            human=str(error),
        )
        return EXIT_CONFIG

    # Inserted already claimed and flagged: a daemon worker must never take a
    # CLI request, and a dry run is dry whoever ends up recording it.
    lease = timedelta(minutes=cfg.limits.lease_minutes)
    owner = _owner()
    request = store.insert_claimed(
        owner,
        lease,
        source="cli",
        requester=f"cli:{login}",
        requester_name=f"@{login}",
        repo=repo,
        pr_number=ref.number,
        profile_id=args.profile,
        context_paths=tuple(args.context),
        force=args.force,
        scope="full" if args.full else "auto",
        dry_run=args.dry_run,
    )
    request_id = request.request_id

    loop = LoopThread()
    loop.every(
        renew_every or lease.total_seconds() / 3,
        lambda: store.renew_lease(request_id, owner, lease=lease),
    )
    try:
        fleet = LoopFleet(loop.call(lambda: CoreFleet(core)), loop.loop)
        build = (
            sessions(profile)
            if sessions is not None
            else session_factory(profile, cfg, config, fleet)
        )

        def hop(call: Callable[..., Any]) -> Callable[..., Any]:
            return lambda *a: loop.call(lambda: call(*a))

        while True:
            started = store.clock().isoformat(timespec="seconds")
            try:
                outcome = review(
                    config=cfg,
                    state_dir=state_dir,
                    ref=ref_of(repo, ref.number),
                    requester_label=requester_label(request),
                    profile_id=profile_id,
                    profile=profile,
                    sessions=build,
                    github=github,
                    workspaces=Workspaces(state_dir / "pr-review"),
                    scratch_dir=state_dir / "pr-review" / "runs" / new_id("scratch"),
                    lifecycle={
                        "owner_role": "pr_review_worker",
                        "owner_ref": request_id,
                        "purpose": "pr_review",
                        "phase": f"{repo}#{ref.number}:attempt-{request.attempts}",
                        "isolation_reason": "different_base",
                        "closeout": "function_exit",
                    },
                    context_paths=request.context_paths,
                    force=request.force,
                    scope=request.scope,
                    # A replay never posts: it only runs inside a dry run.
                    replay=bool(getattr(args, "replay", False)) and args.dry_run,
                    guidance_ref=getattr(args, "guidance_ref", None),
                    previous_review=hop(
                        lambda head: store.previous_review(repo, ref.number, head)
                    ),
                    unposted_review=hop(
                        lambda head, rel: store.unposted_review(
                            repo, ref.number, head, rel
                        )
                    ),
                    latest_review=hop(
                        lambda head: store.latest_posted(repo, ref.number, head)
                    ),
                    already_posted=hop(
                        lambda head, rel: _already_posted(
                            store, repo, ref.number, head, rel, ref.url
                        )
                    ),
                )
            except Exception as error:
                detail = f"internal error: {type(error).__name__}: {str(error)[:300]}"
                loop.call(
                    lambda detail=detail: store.abandon_claim(request_id, owner, detail)
                )
                break
            finished = store.clock().isoformat(timespec="seconds")
            # Every Core write runs on the loop thread, where the lease
            # ticker also writes: one thread per connection.
            try:
                state = loop.call(
                    functools.partial(
                        record_outcome,
                        store,
                        cfg,
                        request,
                        outcome,
                        started=started,
                        finished=finished,
                        dry_run=args.dry_run,
                        owner=owner,
                    )
                )
            except LeaseLost:
                break  # the lease expired and was taken: its outcome stands
            if state != "received":
                break
            claimed = loop.call(lambda: _claim_now(store, request_id, owner, lease))
            if claimed is None:
                break
            request = claimed
        if not args.dry_run:
            poster = Poster(github, cfg)
            for _ in range(3):
                # Only this request's post (077 F6): the daemon's outbox
                # (its Slack sends, its posts) is the daemon's.
                loop.run_async(
                    drain_effects(store, poster, None, only_request=request_id)
                )
                pending = loop.call(
                    lambda: store.pending_effects(request_id=request_id)
                )
                if not any(e.operation == "github_review" for e in pending):
                    break
    finally:
        # Whatever ended the review (an error, Ctrl-C), the row is never
        # left for the daemon: finished as failed unless already finished.
        # A failure here still stops the loop (077 F4); the lease expiry
        # then requeues the row.
        try:
            loop.call(
                lambda: store.abandon_claim(
                    request_id, owner, "interrupted before it finished"
                )
            )
        except Exception as error:
            print(f"pr-review: could not finish {request_id}: {error}", file=sys.stderr)
        finally:
            loop.stop()
    return _report(args, store, request_id, repo, ref.number)


def _already_posted(
    store: PrReviewStore,
    repo: str,
    number: int,
    head: str,
    release: str | None,
    url: str,
) -> str | None:
    row = store.posted_run(repo, number, head, release)
    return (row[1] or url) if row else None


def _report(
    args: argparse.Namespace,
    store: PrReviewStore,
    request_id: str,
    repo: str,
    number: int,
) -> int:
    final = store.request(request_id)
    runs = store.runs_for(request_id)
    last = runs[-1] if runs else {}
    payload = {
        "request_id": request_id,
        "state": final.state if final else None,
        "detail": final.detail if final else None,
        "final_status": last.get("final_status"),
        "findings": len(json.loads(last.get("findings_json") or "[]")),
        "review_url": last.get("github_review_url"),
        "release": last.get("release_id"),
        "profile": last.get("profile_id"),
    }
    human = f"{payload['state']}: {repo}#{number}"
    if payload["final_status"]:
        human += f" · {payload['findings']} finding(s) · {payload['final_status']}"
    if payload["review_url"]:
        human += f"\n{payload['review_url']}"
    if payload["detail"] and payload["state"] not in ("posted", "dry_run"):
        human += f"\n{payload['detail']}"
    if args.dry_run and last.get("body_markdown"):
        human += "\n\n" + last["body_markdown"]
    _emit(payload, as_json=bool(args.json), human=human)
    return (
        EXIT_OK
        if payload["state"] in ("posted", "dry_run", "duplicate")
        else EXIT_FAILED
    )
