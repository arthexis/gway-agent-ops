"""CLI surface for deterministic background tasks."""
import json
import sys

from . import background
from .contracts import envelope, json_line


def add_arguments(parser):
    sub = parser.add_subparsers(dest="task_action", required=True)
    for name in ("download", "extract"):
        command = sub.add_parser(name)
        command.add_argument("source")
        command.add_argument("--target", required=True)
        command.add_argument("--task-id")
        command.add_argument("--profile", choices=("slow",), default="slow")
        command.add_argument("--policy", type=json.loads, default={})
        command.add_argument("--sha256")
        if name == "download":
            command.add_argument("--extract", choices=("auto", "none"), default="auto")
        modes = command.add_mutually_exclusive_group()
        modes.add_argument("--wait", action="store_true")
        modes.add_argument("--yield", dest="yield_task", action="store_true")
        command.add_argument("--json", action="store_true")
    for name in ("status", "cancel", "wait", "list", "yield"):
        command = sub.add_parser(name)
        if name != "list":
            command.add_argument("task_id")
        command.add_argument("--json", action="store_true")


def run(args):
    action = args.task_action
    try:
        if action == "yield":
            from .continuation import yield_marker
            data = {"yield_marker": yield_marker(args.task_id), "task_id": args.task_id}
        elif action in ("download", "extract"):
            if args.yield_task:
                from .continuation import enabled
                if not enabled():
                    background.fail("continuations_disabled")
            data = background.start(action, args.source, args.target, task_id=args.task_id,
                                    policy=args.policy, sha256=args.sha256,
                                    extract=getattr(args, "extract", "auto") != "none")
            if args.wait:
                data = background.wait(data["task_id"])
            elif args.yield_task:
                from .continuation import yield_marker
                data["yield_marker"] = yield_marker(data["task_id"])
        elif action == "list":
            data = background.list_tasks()
        else:
            data = getattr(background, action)(args.task_id)
        code = 1 if data.get("state") in ("failed", "cancelled") else 0
        result = envelope("task " + action, "ok" if code == 0 else "error", data=data)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        code = 1
        error = str(exc) if type(exc) is background.TaskError else "background_unavailable"
        result = envelope("task " + action, "error", error={"code": error})
    print(json_line(result) if args.json else json.dumps(result, indent=2))
    return code
