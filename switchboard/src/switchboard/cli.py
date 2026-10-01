import argparse
import os
import sys
from pathlib import Path

from switchboard.config import load_config
from switchboard.core import capacity
from switchboard.core.service import Core
from switchboard.core.store import connect


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="switchboard")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--config", type=Path, required=True)
    task = sub.add_parser("task").add_subparsers(dest="task_command", required=True)
    add = task.add_parser("add")
    add.add_argument("--config", type=Path, required=True)
    add.add_argument("--repo", required=True)
    add.add_argument("--title", required=True)
    add.add_argument("--body", default="")
    add.add_argument("--queue", action="store_true")
    account = sub.add_parser("account").add_subparsers(
        dest="account_command", required=True
    )
    enable = account.add_parser("enable", help="make an unusable account usable")
    enable.add_argument("alias")
    enable.add_argument("--config", type=Path, required=True)
    doctor_cmd = sub.add_parser("doctor", help="check worker isolation (run as root)")
    doctor_cmd.add_argument("--config", type=Path, required=True)
    doctor_cmd.add_argument("--env-file", type=Path, default=None)
    doctor_cmd.add_argument("--daemon-user", default="switchboard")
    doctor_cmd.add_argument("--python", default="/usr/bin/python3")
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

    config = load_config(args.config)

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
            serve_module.serve(app, config.settings, sock=sock)
        finally:
            if sock is not None:
                sock.close()
        return 0

    if args.command == "doctor":
        from switchboard import doctor

        environ = dict(os.environ)
        if args.env_file is not None:
            environ.update(doctor.read_env_file(args.env_file))
        checks = doctor.run_checks(
            config,
            environ,
            doctor.run_command,
            daemon_user=args.daemon_user,
            python=args.python,
        )
        print(doctor.format_report(checks))
        return 0 if all(c.ok for c in checks) else 1

    if args.command == "account":
        if args.alias not in {a.alias for a in config.accounts}:
            print(f"unknown account: {args.alias}", file=sys.stderr)
            return 2
        config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        core = Core(connect(config.settings.db_path))
        capacity.sync_accounts(core, config.accounts)
        capacity.enable_account(core, args.alias)
        print(f"enabled {args.alias}")
        return 0

    try:
        config.repo(args.repo)
    except KeyError:
        print(f"unknown repo: {args.repo}", file=sys.stderr)
        return 2
    config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(config.settings.db_path))
    task_row = core.create_task(
        args.title, args.repo, body=args.body, queued=args.queue
    )
    print(task_row.id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
