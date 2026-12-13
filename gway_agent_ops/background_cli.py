"""CLI surface for deterministic background tasks."""
import argparse
import json
import sys

from . import background
from .contracts import envelope, json_line


def add_arguments(parser):
    sub = parser.add_subparsers(dest="task_action", required=True)
    for name in ("download", "extract", "compute"):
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
    for name in ("await-ci","await-background","await-ansible","await-render"):
        command=sub.add_parser(name,help="Await an already-started exact external receipt")
        command.add_argument("watch_id")
        command.add_argument("repository")
        if name=="await-ci":
            command.add_argument("run_id",type=int)
            command.add_argument("attempt",type=int)
            command.add_argument("head_sha")
        elif name=="await-ansible":
            command.add_argument("application")
            command.add_argument("request_id")
            command.add_argument("revision")
        elif name=="await-render":
            command.add_argument("job_id")
            command.add_argument("midi_sha256")
        else:
            command.add_argument("task_id")
        command.add_argument("--json",action="store_true")
    ask = sub.add_parser("ask", help="Retired for managed tasks; returns a non-interactive policy error")
    ask.add_argument("title")
    ask.add_argument("--message", required=True)
    ask.add_argument("--request-id", required=True)
    ask.add_argument("--expires-at", required=True)
    ask.add_argument("--choice", action="append", default=[])
    ask.add_argument("--multiple", action="store_true")
    ask.add_argument("--allow-text", action="store_true")
    ask.add_argument("--json", action="store_true")
    slow = sub.add_parser("slow-run", help="Run a trusted local command under a hard CPU cap")
    slow.add_argument("--cpu-percent", type=int)
    slow.add_argument("--wait-resources", type=int, default=0)
    slow.add_argument("argv", nargs=argparse.REMAINDER)
    for name in ("status", "cancel", "wait", "list", "yield"):
        command = sub.add_parser(name)
        if name != "list":
            command.add_argument("task_id")
        command.add_argument("--json", action="store_true")


def run(args):
    action = args.task_action
    if action == "slow-run":
        from .slow_mode import run_local
        command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        try:
            return run_local(command, cpu_percent=args.cpu_percent,
                             wait_resources=args.wait_resources)
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"slow-mode: {exc}", file=sys.stderr)
            return 1
    try:
        if action in ("await-ci","await-background","await-ansible","await-render"):
            from .external_receipts import register
            from .workspace_access import _repo
            kinds={"await-ci":("github_actions",("run_id","attempt","head_sha")),"await-background":("background",("task_id",)),
                   "await-ansible":("ansible",("application","request_id","revision")),"await-render":("render",("job_id","midi_sha256"))}
            kind,fields=kinds[action]
            spec={"repository":_repo(args.repository),"kind":kind,**{k:getattr(args,k) for k in fields}}
            data=register(args.watch_id,spec)
        elif action == "ask":
            from .operator_requests import ask
            data = {"yield_marker": ask(request_id=args.request_id, expires_at=args.expires_at,
                    title=args.title, message=args.message, choices=args.choice,
                    multiple=args.multiple, allow_text=args.allow_text), "request_id": args.request_id}
        elif action == "yield":
            from .continuation import yield_marker
            data = {"yield_marker": yield_marker(args.task_id), "task_id": args.task_id}
        elif action in ("download", "extract", "compute"):
            if action == "compute" and args.yield_task:
                background.fail("compute_use_await_background")
            if args.yield_task:
                from .continuation import require_yield_context
                require_yield_context()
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
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, __import__("subprocess").SubprocessError) as exc:
        code = 1
        error = str(exc) if type(exc) is background.TaskError else "background_unavailable"
        result = envelope("task " + action, "error", error={"code": error})
    print(json_line(result) if args.json else json.dumps(result, indent=2))
    return code
