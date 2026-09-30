import argparse
import sys
from pathlib import Path

from switchboard.config import load_config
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
    args = parser.parse_args(argv)
    config = load_config(args.config)

    if args.command == "serve":
        import uvicorn

        from switchboard.app import build

        app, _ = build(config)
        uvicorn.run(app, host=config.settings.bind_host, port=config.settings.bind_port)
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
