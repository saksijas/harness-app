"""The worker's bookkeeping and the outbox, ported from Harness ``worker.py``.

What a finished review leaves behind: the run row, the request's state and
every effect (the GitHub review, Slack replies and reactions), written in
one transaction by :meth:`PrReviewStore.finish`. The outbox then sends each
effect once. Before every GitHub post the PR's reviews are read for this
run's marker (:meth:`GhGitHub.post_review`), so a crash between the post and
the journal write never posts twice.

Everything here touches the store, so it runs on the daemon's event loop
(Core's thread). The review itself and the ``gh`` calls run in worker
threads; :mod:`switchboard.pr_review.service` schedules them.

Changed from Harness: no ``ExternalWriteGate`` (Switchboard has none; the
review posts through the daemon's own ``gh`` login), the replay-by-marker,
own-PR and 422 fallbacks live in :meth:`GhGitHub.post_review`, and Slack
calls are async.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol

from switchboard.channels.slack import SlackError
from switchboard.config import Config
from switchboard.pr_review.config import ExecutionProfile, PrReviewConfig
from switchboard.pr_review.github import GhGitHub, GitHubError, PrRef
from switchboard.pr_review.grammar import EMOJI, QUIET_EMOJI
from switchboard.pr_review.logins import provider_accounts
from switchboard.pr_review.review import ReviewOutcome
from switchboard.pr_review.status import canonical_status
from switchboard.pr_review.store import Effect, PrReviewStore, ReviewRequest, new_id

#: A pending effect is abandoned (``failed``) after this many attempts.
MAX_EFFECT_ATTEMPTS: Final = 5
#: Seconds a GitHub review post waits after its Nth failed attempt. The
#: first retry is immediate (it finds a post whose response was lost); then
#: 1, 5 and 10 minutes. The last attempt moves the findings into the body.
POST_BACKOFF_SECONDS: Final = {2: 60, 3: 300, 4: 600}

#: ``review_event: verdict``: the GitHub event each final status posts.
#: ``gated`` and ``incomplete`` are absent on purpose: a COMMENT. The legacy
#: names (``merge-ready``, ``needs-changes``) still map for queued effects.
VERDICT_EVENTS: Final = {
    "ready": "APPROVE",
    "changes-needed": "REQUEST_CHANGES",
    "merge-ready": "APPROVE",
    "needs-changes": "REQUEST_CHANGES",
}
#: What the Slack reply adds for a review that is more than a comment.
_EVENT_NOTES: Final = {"APPROVE": "approved", "REQUEST_CHANGES": "changes requested"}

_LOGGER = logging.getLogger(__name__)


def review_event(cfg: PrReviewConfig, final_status: str | None) -> str:
    """The event a review asks to post. On the poster's own PR
    :meth:`GhGitHub.post_review` turns it into a COMMENT."""

    if cfg.review_event != "verdict":
        return "COMMENT"
    return VERDICT_EVENTS.get(final_status or "", "COMMENT")


def reply_link(url: str, label: str) -> str:
    return f"<{url}|{label}>"


def ref_of(repo: str, number: int) -> PrRef:
    owner, name = repo.split("/", 1)
    return PrRef(owner, name, number)


class ProfileUnknown(Exception):
    pass


def choose_profile(
    cfg: PrReviewConfig, config: Config, requested: str | None
) -> tuple[str, ExecutionProfile]:
    """The profile id and profile a review uses. ``auto`` is ``mixed`` when
    a Codex account can verify, else ``claude``. Whether a login is free is
    the failover's question, asked call by call."""

    profiles = cfg.all_profiles()
    wanted = requested or cfg.default_profile
    if wanted == "auto":
        codex = [a for _, a in provider_accounts(cfg, config, "codex") if a]
        wanted = "mixed" if codex else "claude"
    profile = profiles.get(wanted)
    if profile is None:
        raise ProfileUnknown(
            f"no profile {wanted!r}; defined: {', '.join(sorted(profiles))}"
        )
    return wanted, profile


def requester_label(request: ReviewRequest) -> str:
    name = request.requester_name or request.requester
    if request.source == "slack":
        return f"{name} via Slack"
    return f"{name} via the Switchboard CLI"


def slack_effects(
    request: ReviewRequest, text: str, *, outcome: str
) -> list[tuple[str, dict[str, Any]]]:
    """The thread reply and the final mark. ``outcome`` is a
    :data:`QUIET_EMOJI` key. ``review-emoji`` shows it as the mark instead
    of replying, and ``review-silent`` sends nothing; a failure or a
    refusal is never the normal path, so both still mark it (❌, 🚫) and
    reply with the reason (077 F11)."""

    if request.source != "slack" or not request.slack_channel:
        return []
    failed = outcome == "failed"
    loud = failed or outcome == "refused"
    if request.notify == "silent" and not loud:
        return []
    effects: list[tuple[str, dict[str, Any]]] = []
    if request.notify == "thread":
        final_mark = (
            EMOJI["failed"]
            if failed
            else QUIET_EMOJI["refused"]
            if outcome == "refused"
            else EMOJI["posted"]
        )
    else:
        final_mark = QUIET_EMOJI[outcome]
    if request.notify == "thread" or loud:
        effects.append(
            (
                "slack_reply",
                {
                    "channel": request.slack_channel,
                    "thread_ts": request.reply_thread,
                    "text": text,
                },
            )
        )
    if request.slack_ts:
        effects.append(
            (
                "slack_reaction_add",
                {
                    "channel": request.slack_channel,
                    "ts": request.slack_ts,
                    "name": final_mark,
                },
            )
        )
        # ``review-silent`` never claimed with 👀.
        if request.notify != "silent":
            effects.append(
                (
                    "slack_reaction_remove",
                    {
                        "channel": request.slack_channel,
                        "ts": request.slack_ts,
                        "name": EMOJI["claim"],
                    },
                )
            )
    return effects


def _dry_run_summary(request: ReviewRequest, outcome: ReviewOutcome, event: str) -> str:
    """The thread reply for a dry run: status and every finding's title."""

    lines = [
        f"🧪 Dry run: nothing was posted to GitHub. "
        f"{len(outcome.findings)} finding(s) · `{outcome.final_status}`"
        f" · would post {event}",
    ]
    for finding in outcome.findings[:15]:
        where = (
            f" `{finding.path}:{finding.line}`" if finding.path and finding.line else ""
        )
        lines.append(f"• *{finding.severity}* {finding.id}: {finding.title}{where}")
    lines.append(f"Full review: `switchboard pr-review show {request.request_id}`")
    return "\n".join(lines)


def _duplicate_reply(
    request: ReviewRequest, outcome: ReviewOutcome, url: str, cfg: PrReviewConfig
) -> str:
    """The Slack reply for a head that was already reviewed.

    A plain mention is told how to force a review. A forced ``re-review`` is
    refused only when this exact release (code, prompts and profile) already
    reviewed the head, so telling it to say ``re-review`` again would loop:
    it is told why, and which other profiles would review it anew."""

    link = reply_link(url, "review ↗")
    if not request.force:
        return (
            f"Already reviewed this head: {link}. "
            "Say `re-review` in this thread to review it again."
        )
    profile = outcome.profile_id or "auto"
    head = (outcome.head_sha or "")[:8] or "this head"
    others = sorted(p for p in cfg.all_profiles() if p != profile)
    if others:
        examples = ", ".join(f"`@reviewer re-review profile:{p}`" for p in others)
        ask = f"Push a new commit, or ask for a different profile: {examples}."
    else:
        ask = "Push a new commit to review it again."
    return (
        f"This exact reviewer (same code, prompts and profile `{profile}`) "
        f"already reviewed head `{head}`: {link}. A re-review would repeat it. " + ask
    )


def _gates_unchanged_reply(outcome: ReviewOutcome, url: str) -> str:
    """A gate re-check that changed nothing: which gates are still open.
    Nothing was posted to GitHub and nothing is for the author to code."""

    link = reply_link(url, "review ↗")
    still = outcome.open_gates
    lines = [
        f"No new commit since the last review ({link}), and none of its "
        f"{len(still)} gate(s) cleared, so nothing was posted. Nothing to code: "
        "these wait on people or a release, not on a commit.",
    ]
    for gate in still[:10]:
        asked = "requested" if gate.requested else "not requested"
        lines.append(f"• {gate.kind} ({asked}): {gate.text[:300]}")
    return "\n".join(lines)


def _until(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def unavailable_reply(ref: PrRef, outcome: ReviewOutcome) -> str:
    """Every login was held: when the soonest one frees itself, if any."""

    if outcome.available_at is not None:
        return (
            f"⚠️ Review of {ref} is unavailable until {_until(outcome.available_at)}"
            " (every reviewer login is at its usage limit). "
            "Say `re-review` in this thread after that."
        )
    return f"⚠️ Review of {ref} is unavailable right now. Try again later."


def run_row(
    request: ReviewRequest,
    outcome: ReviewOutcome,
    run_outcome: str,
    started: str,
    finished: str,
) -> dict[str, Any] | None:
    if outcome.pr is None or outcome.release is None:
        return None
    draft = outcome.draft
    body = None
    if draft is not None and run_outcome != "blocked":
        # A blocked body may carry the secret the guard found: not stored.
        body = draft.body_without_inline
    return {
        "run_id": new_id("prrun"),
        "request_id": request.request_id,
        "repo": f"{outcome.pr.ref.owner}/{outcome.pr.ref.repo}",
        "pr_number": outcome.pr.ref.number,
        "head_sha": outcome.pr.head_sha,
        "merge_base": outcome.merge_base,
        "release_id": outcome.release,
        "profile_id": outcome.profile_id or "",
        "profile_hash": outcome.profile_hash or "",
        "prompts_hash": outcome.prompts_hash or "",
        "code_hash": outcome.code or "",
        "outcome": run_outcome,
        "final_status": outcome.final_status,
        "status_reasons_json": json.dumps(list(outcome.status_reasons)),
        "findings_json": json.dumps([f.to_json() for f in outcome.findings]),
        "coverage_json": json.dumps(outcome.coverage, sort_keys=True),
        # The pipeline's calls: every model call and every login passed over.
        "calls_json": json.dumps([c.to_json() for c in outcome.calls]),
        "body_markdown": body,
        "github_review_id": None,
        "github_review_url": outcome.duplicate_url,
        "error": outcome.detail if run_outcome in ("failed", "blocked") else None,
        "started_at": started,
        "finished_at": finished,
    }


def record_outcome(
    store: PrReviewStore,
    cfg: PrReviewConfig,
    request: ReviewRequest,
    outcome: ReviewOutcome,
    *,
    started: str,
    finished: str,
    dry_run: bool = False,
    owner: str | None = None,
) -> str:
    """Record what one review produced (Harness ``process_request`` after
    ``run_review``). Returns the request's new state. ``owner`` (the
    claiming worker): every write needs its lease (store.LeaseLost)."""

    ref = ref_of(request.repo, request.pr_number)

    def finish(
        state: str, detail: str, run: dict[str, Any] | None, effects: list[Any]
    ) -> str:
        store.finish(
            request.request_id,
            request_state=state,
            detail=detail,
            run=run,
            effects=effects,
            owner=owner,
        )
        return state

    # The request's own flag, whoever claimed it: a dry-run request never
    # produces a github_review effect.
    dry_run = dry_run or request.dry_run
    if outcome.outcome == "repost" and request.dry_run:
        return finish(
            "dry_run",
            "dry run: a finished review of this head exists; nothing was posted",
            None,
            [],
        )
    if outcome.outcome == "repost" and outcome.repost_effect is not None:
        store.repost(
            outcome.repost_effect,
            request,
            detail="posting a finished review of this head again (no new review)",
            owner=owner,
        )
        return "posted"
    if outcome.outcome == "closed":
        state = outcome.pr.state if outcome.pr else "closed"
        return finish(
            "refused",
            outcome.detail,
            None,
            slack_effects(
                request,
                f"⏭️ Skipped {ref}: it is already {state}, so nothing was reviewed.",
                outcome="refused",
            ),
        )
    if outcome.outcome == "duplicate":
        url = outcome.duplicate_url or ref.url
        return finish(
            "duplicate",
            "this head was already reviewed",
            run_row(request, outcome, "duplicate", started, finished),
            slack_effects(
                request,
                _duplicate_reply(request, outcome, url, cfg),
                outcome="duplicate",
            ),
        )
    if outcome.outcome == "gates-unchanged":
        return finish(
            "duplicate",
            outcome.detail,
            run_row(request, outcome, "duplicate", started, finished),
            slack_effects(
                request,
                _gates_unchanged_reply(outcome, outcome.duplicate_url or ref.url),
                outcome="duplicate",
            ),
        )
    if outcome.outcome == "failed":
        if outcome.retryable and request.attempts < cfg.limits.max_attempts:
            run = run_row(request, outcome, "failed", started, finished)
            if run is not None:
                return finish("received", outcome.detail, run, [])
            store.release(
                request.request_id,
                state="received",
                detail=outcome.detail,
                owner=owner,
            )
            return "received"
        return finish(
            "failed",
            outcome.detail,
            run_row(request, outcome, "failed", started, finished),
            slack_effects(
                request,
                (
                    unavailable_reply(ref, outcome)
                    if outcome.unavailable
                    else f"⚠️ Review of {ref} failed: {outcome.detail}"
                ),
                outcome="failed",
            ),
        )
    if outcome.outcome == "blocked":
        return finish(
            "blocked",
            outcome.detail,
            run_row(request, outcome, "blocked", started, finished),
            slack_effects(
                request,
                f"⚠️ Review of {ref} was not posted: {outcome.detail}. "
                "Nothing reached GitHub.",
                outcome="failed",
            ),
        )
    assert outcome.draft is not None and outcome.pr is not None
    event = review_event(cfg, outcome.final_status)
    if dry_run:
        return finish(
            "dry_run",
            outcome.detail,
            run_row(request, outcome, "dry_run", started, finished),
            slack_effects(
                request,
                _dry_run_summary(request, outcome, event),
                outcome="dry_run",
            ),
        )
    run = run_row(request, outcome, "posted", started, finished)
    assert run is not None
    return finish(
        "posted",
        outcome.detail,
        run,
        [
            (
                "github_review",
                {
                    "repo": request.repo,
                    "pr": request.pr_number,
                    "commit_id": outcome.draft.commit_id,
                    "event": event,
                    "author": outcome.pr.author,
                    "body": outcome.draft.body,
                    "body_without_inline": outcome.draft.body_without_inline,
                    "comments": list(outcome.draft.comments),
                    "head_sha": outcome.pr.head_sha,
                    "release": outcome.release,
                    "summary": (
                        f"{len(outcome.findings)} finding(s) · `{outcome.final_status}`"
                    ),
                    "final_status": outcome.final_status,
                    "slack": {
                        "channel": request.slack_channel,
                        "thread_ts": request.reply_thread,
                        "ts": request.slack_ts,
                    }
                    if request.source == "slack"
                    else None,
                },
            )
        ],
    )


def record_internal_error(
    store: PrReviewStore,
    cfg: PrReviewConfig,
    request: ReviewRequest,
    error: Exception,
    *,
    owner: str | None = None,
) -> None:
    """Never leave a request stuck in ``reviewing``: back to ``received``
    while attempts are left, else ``failed`` with the reason in its thread."""

    detail = f"internal error: {type(error).__name__}: {str(error)[:300]}"
    if request.attempts < cfg.limits.max_attempts:
        store.release(request.request_id, state="received", detail=detail, owner=owner)
        return
    store.finish(
        request.request_id,
        request_state="failed",
        detail=detail,
        run=None,
        effects=slack_effects(request, f"⚠️ Review failed: {detail}", outcome="failed"),
        owner=owner,
    )


def announce_claim(store: PrReviewStore, request: ReviewRequest) -> None:
    """Right after a claim: tell each folded request it was folded, and move
    each retaken failed request's ⚠️ (❌ when quiet) to 👀."""

    for folded in store.superseded_by(request.request_id):
        # Idempotent (one key per folded request): a retried claim re-lists them.
        for operation, payload in slack_effects(
            folded,
            f"Folded into a newer request for {folded.repo}#{folded.pr_number}: "
            "one review of the PR's latest head answers both.",
            outcome="duplicate",
        ):
            store.enqueue(
                folded.request_id, f"superseded-{operation}", operation, payload
            )
    for retaken in store.retake_failed(request):
        # This request's final marks are then mirrored onto it (drain).
        failed_mark = (
            EMOJI["failed"] if retaken.notify == "thread" else QUIET_EMOJI["failed"]
        )
        for operation, name in (
            ("slack_reaction_remove", failed_mark),
            ("slack_reaction_add", EMOJI["claim"]),
        ):
            store.enqueue(
                retaken.request_id,
                f"retake-{request.request_id}",
                operation,
                {
                    "channel": retaken.slack_channel,
                    "ts": retaken.slack_ts,
                    "name": name,
                },
            )


def announce_lease_failures(store: PrReviewStore, failed_ids: list[str]) -> None:
    for failed_id in failed_ids:
        failed = store.request(failed_id)
        if failed is None:
            continue
        for operation, payload in slack_effects(
            failed, "⚠️ Review failed: the worker stopped responding.", outcome="failed"
        ):
            store.enqueue(failed_id, f"lease-{operation}", operation, payload)


# -- the outbox ----------------------------------------------------------------


class SlackSender(Protocol):
    async def reply(self, channel: str, thread_ts: str | None, text: str) -> str: ...
    async def react(self, channel: str, ts: str, name: str) -> None: ...
    async def unreact(self, channel: str, ts: str, name: str) -> None: ...


def retryable(error: Exception) -> bool:
    if isinstance(error, SlackError):
        return error.retryable
    if isinstance(error, GitHubError):
        return error.status is None or error.status >= 500 or error.status == 429
    return False


def post_due(effect: Effect, now: datetime) -> bool:
    """Whether a retried GitHub post has waited out its backoff."""

    wait = POST_BACKOFF_SECONDS.get(int(effect.attempts), 0)
    if wait == 0 or not effect.updated_at:
        return True
    try:
        last = datetime.fromisoformat(str(effect.updated_at))
    except ValueError:
        return True
    return now >= last + timedelta(seconds=wait)


class Poster:
    """The GitHub side of the outbox (synchronous: run in a worker thread).
    Knows the ``gh`` login it posts as, for the own-PR rule."""

    def __init__(self, github: GhGitHub, cfg: PrReviewConfig) -> None:
        self.github = github
        self.cfg = cfg
        self._login: str | None = None

    def own_pr(self, author: str) -> bool:
        """Whether the posting login wrote the PR (asked only with
        ``review_event: verdict``: a COMMENT is allowed on one's own PR)."""

        if self.cfg.review_event != "verdict" or not author:
            return False
        if self._login is None:
            self._login = self.github.viewer()
        return self._login.lower() == author.lower()

    def post(self, payload: dict[str, Any], *, inline: bool) -> dict[str, Any]:
        """One attempt. ``inline`` False (the last attempt) moves every
        finding into the body."""

        ref = ref_of(str(payload["repo"]), int(payload["pr"]))
        # An effect queued before ``event`` existed is a COMMENT.
        event = str(payload.get("event") or "COMMENT")
        own = event != "COMMENT" and self.own_pr(str(payload.get("author") or ""))
        comments = list(payload.get("comments") or []) if inline else []
        body = str(payload["body"] if inline else payload["body_without_inline"])
        review_id, url, kept_inline = self.github.post_review(
            ref,
            commit_id=str(payload["commit_id"]),
            release=str(payload["release"]),
            body=body,
            body_without_inline=str(payload["body_without_inline"]),
            comments=comments,
            event=event,
            own_pr=own,
        )
        return {
            "review_id": review_id,
            "url": url,
            "inline": bool(comments) and kept_inline,
            "event": "COMMENT" if own else event,
        }


PostRunner = Callable[[str, Callable[[], dict[str, Any]]], Awaitable[dict[str, Any]]]


async def _post_in_thread(
    label: str, call: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    return await asyncio.to_thread(call)


async def drain_effects(
    store: PrReviewStore,
    poster: Poster,
    slack: SlackSender | None,
    *,
    run_post: PostRunner | None = None,
    only_request: str | None = None,
    may_post: Callable[[], bool] | None = None,
) -> int:
    """Send every pending effect once. Returns how many completed.

    ``only_request`` (the CLI): only that request's GitHub post. A CLI run
    never touches the daemon's outbox: its Slack sends would burn their
    attempts, and a post the daemon is also sending could go out twice.

    ``may_post`` (the service, 077 F9): False while a restart is pending or
    the service stops: no new GitHub post starts (it stays pending), so a
    restart never cuts one off between the POST and its journal.

    ``run_post(label, call)`` runs one GitHub post (synchronous ``call``)
    off the loop; the service holds the restart for it under ``label``
    (``pr-review post <repo>#<n>``), so a restart never cuts a POST off
    after it left and before its review id is journaled."""

    runner = run_post or _post_in_thread

    done = 0
    now = store.clock()
    for effect in store.pending_effects(request_id=only_request):
        if only_request is not None and effect.operation != "github_review":
            continue
        if effect.operation == "github_review" and not post_due(effect, now):
            continue
        if (
            effect.operation == "github_review"
            and may_post is not None
            and not may_post()
        ):
            continue
        if effect.operation == "github_review":
            owner_request = store.request(effect.request_id)
            if owner_request is not None and owner_request.dry_run:
                store.fail_effect(
                    effect.effect_id,
                    "refused: the request is a dry run",
                    permanent=True,
                )
                continue
        try:
            if effect.operation == "github_review":
                # The last attempt moves the findings into the body: an
                # inline anchor GitHub cannot take must not lose the review.
                payload = effect.payload
                inline = effect.attempts + 1 < MAX_EFFECT_ATTEMPTS
                label = (
                    f"pr-review post {str(payload['repo']).split('/', 1)[-1]}"
                    f"#{payload['pr']}"
                )
                response = await runner(
                    label,
                    lambda payload=payload, inline=inline: poster.post(
                        payload, inline=inline
                    ),
                )
                if effect.run_id:
                    store.record_github_review(
                        effect.run_id, int(response["review_id"]), str(response["url"])
                    )
            else:
                response = await _send_slack(slack, effect.operation, effect.payload)
        except (GitHubError, SlackError) as error:
            permanent = effect.attempts + 1 >= MAX_EFFECT_ATTEMPTS or not retryable(
                error
            )
            store.fail_effect(effect.effect_id, str(error), permanent=permanent)
            if permanent and effect.operation == "github_review":
                _post_failed(store, effect, error)
            continue
        except Exception as error:
            # 077 F16: anything else (a bad payload, a bug) is one failed
            # attempt of this effect; the pass goes on with the others. A
            # retried post replays a review already on GitHub (its marker).
            _LOGGER.warning(
                "pr-review effect %s failed: %s",
                effect.effect_id,
                type(error).__name__,
            )
            permanent = effect.attempts + 1 >= MAX_EFFECT_ATTEMPTS
            store.fail_effect(
                effect.effect_id,
                f"internal error: {type(error).__name__}: {str(error)[:200]}",
                permanent=permanent,
            )
            if permanent and effect.operation == "github_review":
                _post_failed(store, effect, error)
            continue
        store.complete_effect(effect.effect_id, response)
        done += 1
        if effect.operation == "github_review":
            if effect.run_id:
                store.mark_run_posted(effect.run_id)  # a repost succeeded
            _after_post(store, effect.request_id, effect.payload, response)
        if effect.operation in ("slack_reaction_add", "slack_reaction_remove"):
            _mirror_to_retaken(store, effect)
    return done


def _post_failed(store: PrReviewStore, effect: Effect, error: Exception) -> None:
    """Every attempt failed: the request fails, the review is kept (the next
    request for this head and release posts it without a model call)."""

    if effect.run_id:
        store.mark_run_failed(effect.run_id, f"posting failed: {error}")
    request = store.request(effect.request_id)
    store.release(effect.request_id, state="failed", detail=f"posting failed: {error}")
    if request is None:
        return
    for operation, payload in slack_effects(
        request,
        f"⚠️ The review could not be posted to GitHub: {error}",
        outcome="failed",
    ):
        store.enqueue(effect.request_id, f"post-{operation}", operation, payload)


def _mirror_to_retaken(store: PrReviewStore, effect: Effect) -> None:
    """A mark on a request's message also goes on the failed requests it
    retook, so an earlier ⚠️ for the same PR ends with this review's
    outcome. The 👀 they got at the retake is removed when this request's
    👀 is."""

    if (
        effect.operation == "slack_reaction_add"
        and effect.payload.get("name") == EMOJI["claim"]
    ):
        return  # the retake already put 👀 on them
    for retaken in store.retaken_by(effect.request_id):
        if not retaken.slack_ts:
            continue
        store.enqueue(
            retaken.request_id,
            f"mirror-{effect.effect_id}",
            effect.operation,
            {
                **effect.payload,
                "channel": retaken.slack_channel,
                "ts": retaken.slack_ts,
            },
        )


def _after_post(
    store: PrReviewStore,
    request_id: str,
    payload: dict[str, Any],
    response: dict[str, Any],
) -> None:
    slack = payload.get("slack")
    if not isinstance(slack, dict) or not slack.get("channel"):
        return
    request = store.request(request_id)
    if request is None:
        return
    summary = str(payload.get("summary") or "")
    note = _EVENT_NOTES.get(str(response.get("event") or ""))
    if note:
        summary += f" · {note}"
    link = reply_link(str(response.get("url")), "review ↗")
    text = f"💬 {summary} · {link}"
    # An effect queued before ``final_status`` existed counts as findings.
    status = canonical_status(payload.get("final_status"))
    outcome = status if status in ("ready", "gated") else "findings"
    for operation, effect_payload in slack_effects(request, text, outcome=outcome):
        store.enqueue(request_id, f"done-{operation}", operation, effect_payload)


async def _send_slack(
    slack: SlackSender | None, operation: str, payload: dict[str, Any]
) -> dict[str, Any]:
    if slack is None:
        raise SlackError("Slack is not configured for this process", retryable=True)
    if operation == "slack_reply":
        ts = await slack.reply(
            str(payload["channel"]), payload.get("thread_ts"), str(payload["text"])
        )
        return {"ts": ts}
    channel, ts, name = (
        str(payload["channel"]),
        str(payload["ts"]),
        str(payload["name"]),
    )
    if operation == "slack_reaction_add":
        await slack.react(channel, ts, name)
    else:
        await slack.unreact(channel, ts, name)
    return {"ok": True}
