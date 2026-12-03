"""Small CLI; tokens passed via stdin or environment, never command arguments."""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from .core import Store, Busy, ReservationError, resource_key


def _agent():
    # A bundled CLI must use its own release's adapter, not an older PATH entry.
    candidate = Path(sys.executable).parent / "agent"
    if sys.prefix != sys.base_prefix and candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return "agent"


def main(argv=None):
    p = argparse.ArgumentParser(prog="gway-reserve")
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="action", required=True)
    for name in ("acquire", "renew", "release", "status", "reconcile", "run", "list"):
        q = sub.add_parser(name)
        if name != "list":
            q.add_argument("resource")
        if name in ("acquire", "renew"):
            q.add_argument("--ttl", type=int, default=1800, help="seconds, maximum 86400")
        if name == "acquire":
            q.add_argument("--owner", required=True)
        if name in ("acquire", "renew", "release", "run"):
            q.add_argument("--token-stdin", action="store_true")
        if name == "list":
            q.add_argument("--repositories", action="store_true", help="List local repository leases via AgentOps")
        if name == "run":
            q.add_argument("--actor", choices=("terminal", "remote"), default="terminal")
            q.add_argument("--cwd")
            q.add_argument("command", nargs=argparse.REMAINDER)
    a = p.parse_args(argv)
    store = Store()
    token = None
    if getattr(a, "token_stdin", False):
        token = sys.stdin.readline(66).strip()
    elif a.action in ("acquire", "renew", "release", "run"):
        token = os.environ.get("GWAY_RESERVATION")
    try:
        if a.action == "run":
            command = a.command
            if command[:1] == ["--"]:
                command = command[1:]
            if not command:
                raise ReservationError("missing_command")
            key = resource_key(a.resource)
            env = dict(os.environ)
            env.pop("GWAY_RESERVATION", None)
            if key.startswith("repo:"):
                if token is not None:
                    env["GWAY_RESERVATION"] = token
                # The legacy admission adapter checks durable accepted and
                # suspended dispatches under the very same repository flock.
                adapter = [_agent(), "workspace-run"]
                if a.actor != "terminal":
                    adapter += ["--actor", a.actor]
                if a.cwd:
                    adapter += ["--cwd", a.cwd]
                rc = subprocess.run([*adapter, key[5:], "--", *command],
                                    env=env, check=False).returncode
                return rc if rc >= 0 else 128 - rc
            with store.hold(key, token=token) as fd:
                rc = subprocess.run(command, pass_fds=(fd,), env=env, cwd=a.cwd, check=False).returncode
                return rc if rc >= 0 else 128 - rc
        if a.action == "list" and a.repositories:
            return subprocess.run([_agent(), "workspace-lease", "list"], check=False).returncode
        if a.action != "list" and resource_key(a.resource).startswith("repo:"):
            command = [_agent(), "workspace-lease", a.action, resource_key(a.resource)[5:]]
            if a.action in ("acquire", "renew"):
                command += ["--ttl", str(a.ttl)]
            if a.action == "acquire":
                command += ["--owner", a.owner]
            env = dict(os.environ)
            env.pop("GWAY_RESERVATION", None)
            if token is not None:
                env["GWAY_RESERVATION"] = token
            return subprocess.run(command, env=env, check=False).returncode
        if a.action == "acquire":
            if token is not None:
                raise ReservationError("caller_token_requires_repository")
            result = store.acquire(a.resource, owner=a.owner, ttl=a.ttl)
        elif a.action == "renew":
            result = store.renew(a.resource, token=token, ttl=a.ttl)
        elif a.action == "release":
            result = store.release(a.resource, token=token)
        elif a.action == "list":
            result = store.list()
        else:
            result = getattr(store, a.action)(a.resource)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (Busy, ReservationError, OSError, ValueError, KeyError, TypeError) as exc:
        code = str(exc) if isinstance(exc, ReservationError) else "reservation_unavailable"
        print(json.dumps({"error": code}), file=sys.stderr)
        return 2 if isinstance(exc, Busy) else 1


if __name__ == "__main__":
    raise SystemExit(main())
