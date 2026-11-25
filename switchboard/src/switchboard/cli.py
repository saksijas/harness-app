import argparse
import asyncio
import os
import sqlite3  # M3c final review
import sys
from pathlib import Path

from pydantic import ValidationError  # M4S final fix B

from switchboard.config import (
    Config,
    add_config_argument,
    config_error_text,  # M4S final fix B
    load_config,
)
from switchboard.core import persona_seed, persona_store
from switchboard.core.agent_setup import codex_trust_toml, describe_setup, detect_setup
from switchboard.core.persona_resolve import PersonaMismatch, choose_for_new_task
from switchboard.core.personas import MODES
from switchboard.core.service import Core
from switchboard.core.store import connect

# M4S Task 19: not needed any more (was: "Append these blocks to each Codex
# account's config.toml ... without trust Codex ignores a repo's AGENTS.md").
# Every Codex thread marks the checkout and its repository untrusted, and that
# beats these entries (runtimes/repo_context). The command is kept, unchanged
# on stdout; only the note says so.
CODEX_TRUST_NOTE = (
    "Not needed since M4S: Switchboard marks every Codex thread's checkout "
    "and repository untrusted, which beats these entries, so a repo's own "
    "AGENTS.md, .codex/ and skills never load from a checkout; agents get the "
    "base branch's AGENTS.md as data instead. Adding the blocks changes nothing."
)
# end M4S Task 19
CODEX_TRUST_HELP = (
    'Print a [projects."<repo>"] trust_level = "trusted" block per '
    "configured repo on stdout. " + CODEX_TRUST_NOTE
)


# P1 Task 10
def _report_command(args: argparse.Namespace, config: Config) -> int:
    from datetime import UTC, datetime, timedelta

    from switchboard.core.service import NotFound
    from switchboard.report import render
    from switchboard.report.digest import build_digest
    from switchboard.report.model import build_task_report

    base = config.settings.base_url
    core = _core(config)
    try:
        if args.command == "report":
            try:
                rep = build_task_report(core, args.task)
            except NotFound:
                print(f"no such task: {args.task}", file=sys.stderr)
                return 2
            print(render.render_telegram_report(rep, base))
            return 0
        now = datetime.now(UTC)
        try:
            until = datetime.fromisoformat(args.until) if args.until else now
            since = (
                datetime.fromisoformat(args.since)
                if args.since
                else until - timedelta(hours=24)
            )
            if since.tzinfo is None or until.tzinfo is None:
                raise ValueError("a time needs a zone, like 2026-10-13T08:00:00Z")
        except ValueError as exc:
            print(f"bad time: {exc}", file=sys.stderr)
            return 2
        digest = build_digest(core, since.astimezone(UTC), until.astimezone(UTC))
        if args.format == "md":
            print(render.render_markdown_digest(digest), end="")
        else:
            print(render.render_telegram_digest(digest, base))
        return 0
    finally:
        core.conn.close()


# end P1 Task 10


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="switchboard")
    sub = parser.add_subparsers(dest="command", required=True)
    # M3c final review: help text for serve and task.
    serve = sub.add_parser(
        "serve", help="run the daemon: API, dashboard, queue, Telegram, health checks"
    )
    add_config_argument(serve)  # M3c Task 6 fixes
    # 060 self-restart
    restart_cmd = sub.add_parser(
        "restart",
        help="ask the running daemon to restart itself in place (running "
        "agents are re-attached)",
    )
    add_config_argument(restart_cmd)
    # end 060 self-restart
    task = sub.add_parser("task", help="create tasks").add_subparsers(
        dest="task_command", required=True
    )
    add = task.add_parser("add", help="create a task (a draft unless --queue)")
    add_config_argument(add)  # M3c Task 6 fixes
    add.add_argument("--repo", required=True)
    add.add_argument("--title", required=True)
    add.add_argument("--body", default="")
    add.add_argument("--queue", action="store_true")
    add.add_argument(
        "--mode",
        choices=MODES,
        default="code",
        help=(
            "what the task is for; picks the role (default: code, the "
            "Builder). deliver: a composed task the orchestrator builds "
            "(031 Task 14)"
        ),
    )
    add.add_argument(
        "--persona",
        default=None,
        help="persona name (any case); default: the mode's first persona",
    )
    persona = sub.add_parser("persona", help="list personas").add_subparsers(
        dest="persona_command", required=True
    )
    plist = persona.add_parser(
        "list", help="list personas (seeds the presets on a new database)"
    )
    add_config_argument(plist)  # M3c Task 6 fixes
    plist.add_argument("--all", action="store_true", help="include archived ones")
    repo = sub.add_parser("repo", help="repository setup").add_subparsers(
        dest="repo_command", required=True
    )
    rsetup = repo.add_parser(
        "setup", help="what a worker finds in each repo (skills, hooks, MCP, roles)"
    )
    rsetup.add_argument("alias", nargs="?", default=None)
    add_config_argument(rsetup)  # M3c Task 6 fixes
    # M3c Task 9
    from switchboard import repo_cli

    repo_cli.add_parsers(repo)
    # end M3c Task 9
    # M4b Task 14: stack-review add|list|export (stack_cli.py).
    from switchboard import stack_cli

    stack_cli.add_parsers(sub)
    # end M4b Task 14
    trust = sub.add_parser(
        "codex-trust",
        help="print the Codex trust blocks for every repo",
        description=CODEX_TRUST_HELP,
    )
    add_config_argument(trust)  # M3c Task 6 fixes
    # M3c Task 6: account list|check|login|disable|enable (account_cli.py).
    account = sub.add_parser("account", help="accounts and their logins")
    account = account.add_subparsers(dest="account_command", required=True)
    from switchboard.account_cli import DESCRIPTIONS  # M3c Task 6 fixes

    for name, help_text in (
        ("list", "show accounts, status and usage (no probes)"),
        ("check", "probe logins now"),
        ("login", "log an account in and verify it (needs a terminal)"),
        ("disable", "stop using an account until `account enable`"),
        ("enable", "make an account usable again"),
        ("review-token", "store (or --remove) the Claude token PR reviews use"),
    ):
        # M3c Task 6 fixes: each command's exit codes in its --help.
        p = account.add_parser(
            name,
            help=help_text,
            description=DESCRIPTIONS[name],
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        if name == "review-token":
            p.add_argument(
                "--remove", action="store_true", help="delete the stored token"
            )
        if name == "enable":
            p.add_argument(
                "--clear-cooldown",
                action="store_true",
                help="also end a rate-limit cooldown now (an override: the "
                "limit hits again; a weekly one stays for days)",
            )
        # end M3c Task 6 fixes
        if name == "check":
            p.add_argument("alias", nargs="?", default=None)
            p.add_argument(
                "--accept-login",
                action="store_true",
                help="the alias's changed login is yours: make it the baseline",
            )
        elif name != "list":
            p.add_argument("alias")
        add_config_argument(p)  # M3c Task 6 fixes
        if name == "list":
            p.add_argument("--json", action="store_true")
        if name == "disable":
            p.add_argument("--reason", default="")
    # end M3c Task 6
    # M3c github login: github login|status|logout (github_cli.py).
    from switchboard import github_cli

    github_cli.add_parsers(sub)
    # end M3c github login
    # M5 Task 18: workflow executor <wf_id> python (workflow_cli.py).
    from switchboard import workflow_cli

    workflow_cli.add_parsers(sub)
    # end M5 Task 18
    # M4L Task 3: linear login|status|logout (linear_cli.py).
    from switchboard import linear_cli

    linear_cli.add_parsers(sub)
    # end M4L Task 3
    # M4S Task 10: egress render|status|proxy (egress_cli.py).
    from switchboard import egress_cli

    egress_cli.add_parsers(sub)
    # end M4S Task 10
    # M5 Task 6: backup (backup_cli.py).
    from switchboard import backup_cli

    backup_cli.add_parsers(sub)
    # end M5 Task 6
    # yolo mode: grants list|add|revoke (grants_cli.py).
    from switchboard import grants_cli

    grants_cli.add_parsers(sub)
    # end yolo mode
    # 088 T14: crew-loop list|launch|stop|policy (crew_loop_cli.py).
    from switchboard import crew_loop_cli

    crew_loop_cli.add_parsers(sub)
    # end 088 T14
    # 034 Task 4: gate [--json] (gate_cli.py).
    from switchboard import gate_cli

    gate_cli.add_parsers(sub)
    # end 034 Task 4
    # 054 Task 1: scorecard [--day] [--json] (scorecard_cli.py).
    from switchboard import scorecard_cli

    scorecard_cli.add_parsers(sub)
    # end 054 Task 1
    # 056 Task 5: spend [--day|--week] [--json] (spend_cli.py).
    from switchboard import spend_cli

    spend_cli.add_parsers(sub)
    # end 056 Task 5
    # review-outcome learning Task 3: review learn [--week] (review_cli.py).
    from switchboard import review_cli

    review_cli.add_parsers(sub)
    # end review-outcome learning Task 3
    # P1 Task 7: backlog add|list|move|rm (jobs/backlog.py).
    from switchboard.jobs import backlog as backlog_module

    backlog_module.add_parsers(sub)
    # end P1 Task 7
    # P5a Task 2: improve bucket show|edit|sync (improve/bucket_cli.py).
    from switchboard.improve import bucket_cli

    bucket_cli.add_parsers(sub)
    # end P5a Task 2
    # P1 Task 8: cache-ttl [--root DIR ...] [--json] (tools/cache_ttl.py).
    cache_ttl_cmd = sub.add_parser(
        "cache-ttl", help="what a 1h subagent prompt-cache TTL would save"
    )
    cache_ttl_cmd.add_argument(
        "--root",
        action="append",
        type=Path,
        default=None,
        help="a transcript dir (repeatable; default: each Claude account's projects)",
    )
    cache_ttl_cmd.add_argument("--json", action="store_true")
    cache_ttl_cmd.add_argument(
        "--now", default=None, help="ISO time to measure back from (default: now)"
    )
    add_config_argument(cache_ttl_cmd)
    # end P1 Task 8
    # P2 Task 10: audit pr-watchers [--days N] [--out PATH] [--root DIR ...].
    audit_cmd = sub.add_parser("audit", help="one-off audits of local agent history")
    audit_sub = audit_cmd.add_subparsers(dest="audit_command", required=True)
    pr_audit_cmd = audit_sub.add_parser(
        "pr-watchers", help="find hand-written PR polling loops and their flaws"
    )
    pr_audit_cmd.add_argument("--days", type=int, default=84)
    pr_audit_cmd.add_argument(
        "--out",
        default=None,
        help="report file, or - for stdout (default: research/reports)",
    )
    pr_audit_cmd.add_argument(
        "--root",
        action="append",
        type=Path,
        default=None,
        help="a transcript dir (repeatable; default: ~/.claude/projects and "
        "~/.codex/sessions)",
    )
    # end P2 Task 10
    # P2 Task 4: pr watch|list|stop|rewatch|check (prwatch/cli.py).
    from switchboard.prwatch import cli as pr_cli

    pr_cli.add_parsers(sub)
    # end P2 Task 4
    # P3 Task 1: eval check [--set PATH] (evals/cli.py).
    from switchboard.evals import cli as eval_cli

    eval_cli.add_parsers(sub)
    # end P3 Task 1
    # 077 Task 10: pr-review run|list|show|usage|learn|doctor.
    from switchboard.pr_review import cli as pr_review_cli

    pr_review_cli.add_parsers(sub)
    # end 077 Task 10
    # 079: wiki init|check|commit|select (wiki/cli.py).
    from switchboard.wiki import cli as wiki_cli

    wiki_cli.add_parsers(sub)
    # end 079
    # P2c Task 7: helpers [--task <id>] (helpers/cli.py).
    from switchboard.helpers import cli as helpers_cli

    helpers_cli.add_parsers(sub)
    # end P2c Task 7
    # 087 T8: doc-pages export|list (doc_pages_cli.py).
    from switchboard import doc_pages_cli

    doc_pages_cli.add_parsers(sub)
    # end 087 T8
    # P1 Task 10: report <task>; digest [--since --until --format].
    report_cmd = sub.add_parser("report", help="what one task did, in 12 lines")
    report_cmd.add_argument("task")
    add_config_argument(report_cmd)
    digest_cmd = sub.add_parser("digest", help="what happened since a moment")
    digest_cmd.add_argument(
        "--since", default=None, help="ISO time with a zone (default: 24 h ago)"
    )
    digest_cmd.add_argument(
        "--until", default=None, help="ISO time with a zone (default: now)"
    )
    digest_cmd.add_argument("--format", choices=("text", "md"), default="text")
    add_config_argument(digest_cmd)
    # end P1 Task 10
    doctor_cmd = sub.add_parser("doctor", help="check worker isolation (run as root)")
    add_config_argument(doctor_cmd)  # M3c Task 6 fixes
    doctor_cmd.add_argument("--env-file", type=Path, default=None)
    doctor_cmd.add_argument("--daemon-user", default="switchboard")
    doctor_cmd.add_argument("--python", default="/usr/bin/python3")
    # M3c Task 11: laptop mode only; one real model turn.
    doctor_cmd.add_argument(
        "--canary",
        action="store_true",
        help="laptop mode: run one real sandboxed `cat` of a file in $HOME",
    )
    openapi_cmd = sub.add_parser("openapi", help="print the API's OpenAPI schema")
    openapi_cmd.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.command == "openapi":  # no config: the schema does not depend on it
        from switchboard.openapi import render_schema

        text = render_schema()
        if args.out is None:
            print(text, end="")
        else:
            args.out.write_text(text)
        return 0

    # P2 Task 10: the audit reads transcripts only: no config, no state dir.
    if args.command == "audit":
        from switchboard.tools import pr_watcher_audit

        return pr_watcher_audit.run(args)
    # end P2 Task 10

    # M4S Task 10: the proxy runs as sbproxy, which cannot read the config
    # and needs none: dispatched before it is loaded, like `openapi`.
    if args.command == "egress" and args.egress_command == "proxy":
        return egress_cli.run_proxy(args)
    # end M4S Task 10

    # M4S final fix B: a refused config (an old wildcard in
    # sandbox.network_allowed_domains is the usual case after the upgrade)
    # is one clean line with its fix, never a traceback; doctor reports it
    # as its FAIL line (it cannot check anything else without a config).
    try:
        config = load_config(args.config)
    except ValidationError as exc:
        text = config_error_text(exc)
        if args.command == "doctor":
            from switchboard import doctor

            print(doctor.format_report([doctor.Check("config", False, text)]))
            return 1
        print(
            f"switchboard: the configuration in {args.config} is invalid: {text}",
            file=sys.stderr,
        )
        return 2
    # end M4S final fix B

    if args.command == "serve":
        from switchboard import app as app_module
        from switchboard.web import serve as serve_module

        # Bind first: a second daemon (live socket) is refused before build()
        # creates or migrates the database the running instance uses.
        sock = None
        if config.settings.bind_socket is not None:
            sock = serve_module.bind_unix_socket(config.settings.bind_socket)
        try:
            app, _ = app_module.build(config)  # pops the Telegram token
            # 064: uvicorn re-raises our restart's SIGTERM after shutdown
            from switchboard.core import restart as core_restart

            core_restart.install_sigterm(getattr(app.state, "restarter", None))
            # end 064
            serve_module.serve(app, config.settings, sock=sock)
        finally:
            if sock is not None:
                sock.close()
        # fullaccess: the orchestrator's restart_daemon: the same argv again
        restarter = getattr(app.state, "restarter", None)
        if restarter is not None:
            restarter.exec_if_requested()
        # end fullaccess
        return 0

    # 060 self-restart: a request file the daemon's restart watcher takes
    if args.command == "restart":
        from switchboard.core import restart as core_restart

        request_id = core_restart.write_request(config.settings.db_path.parent)
        minutes = config.settings.self_update.max_wait_minutes
        print(
            f"restart requested ({request_id}): the daemon restarts within "
            f"{core_restart.WATCH_SECONDS:.0f} s once no run is starting and no "
            f"push or publish is in flight (at most {minutes} min); nothing "
            "happens until a daemon on this config runs"
        )
        return 0
    # end 060 self-restart

    if args.command == "doctor":
        from switchboard import doctor

        environ = dict(os.environ)
        if args.env_file is not None:
            environ.update(doctor.read_env_file(args.env_file))
        # M3c Task 11
        canary = None
        if args.canary and not config.settings.worker_user:
            canary = asyncio.run(doctor.home_canary(config))
        elif args.canary:  # M3c final review: say so rather than ignore it
            print(
                "note: --canary is for laptop mode only (no worker_user); in "
                "server mode the worker users are the read boundary, probed by "
                "the checks below. The canary did not run.",
                file=sys.stderr,
            )
        checks = doctor.run_checks(
            config,
            environ,
            doctor.run_command,
            daemon_user=args.daemon_user,
            python=args.python,
            canary=canary,
            env_file=args.env_file,  # M5 final fix B: the tracing fix names it
        )
        # Fix accounts-live: each account's login, probed now.
        checks += doctor.account_login_checks(config, os.path.abspath(args.config))
        checks += doctor.orchestrator_account_checks(config)  # orchestrator failover
        print(doctor.format_report(checks))
        return 0 if all(c.ok for c in checks) else 1

    if args.command == "persona":
        core = _core(config)
        persona_seed.seed_personas(core)
        for p in persona_store.list_personas(core, include_archived=args.all):
            flag = "\tarchived" if p.archived else ""
            model = p.model or "(default model)"
            print(f"{p.name}\t{p.role}\t{p.runtime}\t{model}\t{p.capability}{flag}")
        return 0

    # M3c Task 9
    if args.command == "repo" and args.repo_command in ("add", "list"):
        return repo_cli.run(args, config)
    # end M3c Task 9
    # M4S Task 13
    if args.command == "repo" and args.repo_command == "trust-git-config":
        return repo_cli.run(args, config)
    # end M4S Task 13

    # M4S Task 12: repo subcommands that carry their own handler (repo_cli).
    if args.command == "repo" and getattr(args, "repo_handler", None) is not None:
        return args.repo_handler(args, config)
    # end M4S Task 12

    if args.command == "repo":
        known = [r.alias for r in config.repos]
        if args.alias is not None and args.alias not in known:
            print(f"unknown repo: {args.alias}", file=sys.stderr)
            return 2
        for alias in [args.alias] if args.alias else known:
            repo = config.repo(alias)
            if not repo.path.exists():
                print(f"{alias}: path does not exist ({repo.path})")
                continue
            print(f"{alias}: {describe_setup(repo, detect_setup(repo.path))}")
        return 0

    if args.command == "codex-trust":
        print(codex_trust_toml(config.repos), end="")
        print(CODEX_TRUST_NOTE, file=sys.stderr)
        return 0

    # M3c Task 6
    if args.command == "account":
        from switchboard import account_cli

        # M3c Task 6 fixes: absolute, so a fix line runs from any directory.
        try:
            return account_cli.run(args, config, os.path.abspath(args.config))
        except (sqlite3.Error, PermissionError) as exc:
            # M3c final review: one line and exit 2, not a traceback (most
            # often: not run as the daemon user).
            print(
                f"cannot open the database {config.settings.db_path}: {exc}. "
                "Run account commands as the daemon user (deploy/README.md, "
                "step 5).",
                file=sys.stderr,
            )
            return 2
    # end M3c Task 6

    # M3c github login
    if args.command == "github":
        return github_cli.run(args, config, os.path.abspath(args.config))
    # end M3c github login

    # M5 Task 18
    if args.command == "workflow":
        return workflow_cli.run(args, config)
    # end M5 Task 18

    # M4L Task 3
    if args.command == "linear":
        return linear_cli.run(args, config, os.path.abspath(args.config))
    # end M4L Task 3

    # M4b Task 14
    if args.command == "stack-review":
        return stack_cli.run(args, config)
    # end M4b Task 14

    # M4S Task 10
    if args.command == "egress":
        return egress_cli.run(args, config)
    # end M4S Task 10

    # M5 Task 6
    if args.command == "backup":
        return backup_cli.run(args, config)
    # end M5 Task 6

    # P1 Task 7
    if args.command == "backlog":
        return backlog_module.run(args, config)
    # end P1 Task 7

    # P5a Task 2
    if args.command == "improve":
        return bucket_cli.run(args, config)
    # end P5a Task 2

    # P1 Task 8
    if args.command == "cache-ttl":
        import json
        from datetime import UTC, datetime

        from switchboard.tools import cache_ttl

        roots = args.root or cache_ttl.default_roots(config)
        report = cache_ttl.analyze(
            roots, datetime.fromisoformat(args.now) if args.now else datetime.now(UTC)
        )
        if args.json:
            ok, why = cache_ttl.recommend(report)
            doc = {**report.to_json(), "enable_1h": ok, "advice": why}
            print(json.dumps(doc, indent=2, sort_keys=True))
        else:
            print(cache_ttl.format_report(report))
        return 0
    # end P1 Task 8
    # P1 Task 10
    if args.command in ("report", "digest"):
        return _report_command(args, config)
    # end P1 Task 10

    # yolo mode
    if args.command == "grants":
        return grants_cli.run(args, config)
    # end yolo mode
    # 088 T14
    if args.command == "crew-loop":
        return crew_loop_cli.run(args, config)
    # end 088 T14
    # 034 Task 4
    if args.command == "gate":
        return gate_cli.run(args, config)
    # end 034 Task 4
    # 054 Task 1
    if args.command == "scorecard":
        return scorecard_cli.run(args, config)
    # end 054 Task 1
    # 056 Task 5
    if args.command == "spend":
        return spend_cli.run(args, config)
    # end 056 Task 5
    # review-outcome learning Task 3
    if args.command == "review":
        return review_cli.run(args, config)
    # end review-outcome learning Task 3
    # P2 Task 4
    if args.command == "pr":
        return pr_cli.run(args, config)
    # end P2 Task 4
    # 077 Task 10
    if args.command == "pr-review":
        return pr_review_cli.run(args, config)
    # end 077 Task 10
    # 079
    if args.command == "wiki":
        return wiki_cli.run(args, config)
    # end 079
    # P3 Task 1
    if args.command == "eval":
        return eval_cli.run(args, config)
    # end P3 Task 1
    # P2c Task 7
    if args.command == "helpers":
        return helpers_cli.run(args, config)
    # end P2c Task 7
    # 087 T8
    if args.command == "doc-pages":
        return doc_pages_cli.run(args, config)
    # end 087 T8

    try:
        config.repo(args.repo)
    except KeyError:
        print(f"unknown repo: {args.repo}", file=sys.stderr)
        return 2
    # 031 Task 14: mode deliver is a composed task (B replaces Deliver),
    # started by the operator; the running daemon's tick gives its one wake
    if args.mode == "deliver":
        return _add_composed(args, config)
    # end 031 Task 14
    core = _core(config)
    persona_seed.seed_personas(core)
    persona_id = None
    if args.persona is not None:
        wanted = persona_store.name_key(args.persona.strip())
        named = [
            p
            for p in persona_store.list_personas(core, include_archived=True)
            if persona_store.name_key(p.name) == wanted
        ]
        # An active persona wins over an archived one of the same name.
        match = next((p for p in named if not p.archived), named[0] if named else None)
        if match is None:
            print(f"unknown persona: {args.persona}", file=sys.stderr)
            return 2
        persona_id = match.id
    try:
        chosen, runtime = choose_for_new_task(
            core,
            mode=args.mode,
            persona_id=persona_id,
            runtime=None,
            available={a.provider for a in config.accounts},
        )
    except PersonaMismatch as exc:
        print(str(exc), file=sys.stderr)
        return 2
    # As the API: a runtime with no configured account would park at once.
    if not any(a.provider == runtime for a in config.accounts):
        print(f"no account configured for runtime {runtime!r}", file=sys.stderr)
        return 2
    task_row = core.create_task(
        args.title,
        args.repo,
        body=args.body,
        runtime=runtime,
        mode=args.mode,
        persona_id=chosen.id if chosen else None,
        queued=args.queue,
        origin="dashboard",  # repolish Task 24: operator-made, like the form
    )
    print(task_row.id)
    return 0


def _core(config: Config) -> Core:
    config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    return Core(connect(config.settings.db_path))


# 031 Task 14
def _add_composed(args: argparse.Namespace, config: Config) -> int:
    """`task add --mode deliver`: a composed task, active and started by the
    operator, its brief the title and body. Its one `compose.resume` wake is
    asked for with `compose.wake_due` (the daemon's tick gives it, or its
    next start's resume). Refused (exit 2, nothing written) as admission
    refuses: compose off (a server until 036), an empty body."""
    from switchboard.compose import admit
    from switchboard.compose.wakes import DUE_EVENT
    from switchboard.workflow import intake

    core = _core(config)
    brief = intake.FormSource().capture(
        title=args.title, repo=args.repo, body=args.body or args.title,
        now=core.clock(),
    )  # fmt: skip
    got = admit.admit_composed(
        core, config, title=args.title, repo=args.repo,
        goal=admit.intake_goal(brief, "dashboard"), started_by="operator",
        origin="dashboard", brief=brief, via="cli",
    )  # fmt: skip
    if got.error is not None or got.task is None:
        print(f"task not created: {got.error}", file=sys.stderr)
        return 2
    # 091 Task 7: a native repo's task has no compose wake; the CLI holds no
    # runtime, so its session starts on the dashboard's Start
    if got.workflow_id is None:
        print("a native task: press Start on the dashboard", file=sys.stderr)
        print(got.task.id)
        return 0
    # end 091 Task 7
    core.record_task_event(
        got.task.id, DUE_EVENT, line="New task from the CLI: compose it from the goal."
    )
    print(got.task.id)
    return 0


# end 031 Task 14


if __name__ == "__main__":
    raise SystemExit(main())
