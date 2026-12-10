#!/usr/bin/env python3
"""Record goals and observations and recover unfinished work in a local workspace."""
import argparse
import json
from pathlib import Path
import sys
from types import SimpleNamespace

sys.dont_write_bytecode = True
from journal import identifier, operate
from workspace import locate, package, redirected


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--workspace", type=Path, default=Path.cwd())
    subs = cli.add_subparsers(dest="command", required=True)
    subs.add_parser("route", help="detect new, legacy, or ambiguous state without writing")
    start = subs.add_parser("start")
    start.add_argument("--goal", required=True)
    start.add_argument("--target", required=True)
    start.add_argument("--id", help="reuse a caller-assigned 32-hex task ID on start retry")
    start.add_argument("--require-review", action="store_true")
    status = subs.add_parser("status", help="get a task handoff, or list unfinished tasks")
    status.add_argument("task", nargs="?")
    commands = {}
    for name in ("resume", "note", "intent", "handle", "result", "checks", "finish"):
        p = commands[name] = subs.add_parser(name)
        p.add_argument("task")
        p.add_argument("generation", type=int, help="expected generation returned by start or resume")
    note = commands["note"]
    note.add_argument("text")
    note.add_argument("--next", default="")
    note.add_argument("--issue", type=identifier)
    note.add_argument("--resolved", action="store_true")
    note.add_argument("--require-review", action="store_true", help="make fresh review required for this task")
    intent = commands["intent"]
    intent.add_argument("key", type=identifier)
    intent.add_argument("kind", choices=("local", "external", "review"))
    intent.add_argument("description")
    intent.add_argument("--replace", action="store_true")
    intent.add_argument("--file", action="append", default=[])
    handle = commands["handle"]
    handle.add_argument("key", type=identifier)
    handle.add_argument("attempt")
    handle.add_argument("handle")
    result = commands["result"]
    result.add_argument("key", type=identifier)
    result.add_argument("attempt")
    result.add_argument("outcome", choices=("done", "not-run", "failed", "approved", "changes"))
    result.add_argument("--reviewer", type=identifier)
    result.add_argument("--file", required=True, action="append")
    commands["checks"].add_argument("manifest")
    finish = commands["finish"]
    finish.add_argument("result")
    finish.add_argument("--file", action="append", default=[])
    finish.add_argument("--basis")
    finish.add_argument("--passing-run", action="append", default=[])
    return cli


def execute(args):
    args.workspace = args.workspace.resolve(strict=True)
    root, route = locate(args.workspace)
    if args.command == "route" or route != "new":
        return {"workspace": str(root), "route": route}, 0 if args.command == "route" else 2
    if args.command == "status" and not args.task:
        tasks = root / ".refinery" / "state" / "tasks"
        pending = []
        for folder in sorted(tasks.iterdir()) if tasks.is_dir() else ():
            if not folder.is_dir() or redirected(folder):
                continue
            try:
                state = operate(root, SimpleNamespace(command="status", task=folder.name), None)
            except (ValueError, OSError, KeyError, TypeError) as error:
                pending.append({"task": folder.name, "status": "unreadable", "warning": str(error)})
                continue
            if state["status"] != "finished":
                keys = ("task", "status", "goal", "generation", "workspace", "updated", "next", "warning")
                pending.append({k: state[k] for k in keys if k in state})
        return {"workspace": str(root), "unfinished": pending}, 0
    state = operate(root, args, package() if args.command == "start" else None)
    if args.command in ("resume", "status"):
        return state, 0
    response = {key: state[key] for key in ("task", "generation", "status")}
    if args.command == "intent":
        response.update(state["actions"][args.key])
    if args.command == "start":
        response.update(package=state["package"], workspace=state["workspace"])
    if args.command == "checks":
        response["checks"] = state["checks"]
    return response, 0


if __name__ == "__main__":
    args = parser().parse_args()
    try:
        data, code = execute(args)
        print(json.dumps(data, ensure_ascii=True))
        sys.exit(code)
    except (ValueError, OSError, KeyError, TypeError) as error:
        sys.exit(f"refinery-next: {error}")
