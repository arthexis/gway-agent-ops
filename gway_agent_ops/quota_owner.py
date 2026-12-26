"""Reader-only owner opt-in. No changes to execution or adoption policy."""
import hmac
import os
from pathlib import Path
import pwd
import re
import stat
import sys

from .adaptive_budget import context_id

MODE = "GWAY_AGENT_QUOTA_IDENTITY"


class IdentityUnavailable(ValueError):
    pass


def owner_path(home, env):
    value = env.get("CODEX_HOME")
    if not value:
        raise IdentityUnavailable("missing")
    path = Path(value)
    if (not path.is_absolute() or not path.is_relative_to(home) or path == home
            or str(path) != value or not re.fullmatch(r"[/a-zA-Z0-9_.-]+", value)
            or ".." in path.parts):
        raise IdentityUnavailable("unsafe")
    directory = home
    for part in ("", *path.relative_to(home).parts):
        directory /= part
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & (0o077 if directory == path else 0o022)):
            raise IdentityUnavailable("unsafe")
    return path


def require_match(original, selected):
    def account(path):
        return context_id(runtime=lambda: {"codex_home": str(path)})

    if not hmac.compare_digest(account(original), account(selected)):
        raise IdentityUnavailable("account_mismatch")


def dropin(home, env):
    """Render only a validated path. No shell evaluation or environment import."""
    selected = owner_path(home, env)
    original = home / ".local/share/gway-agent-ops/codex-home"
    require_match(original, selected)
    scratch = "%t/gway-agentops-quota-scratch"
    return (
        "[Service]\n"
        f"Environment={MODE}=owner\n"
        f"Environment=CODEX_HOME={selected}\n"
        "BindReadOnlyPaths=\n"
        f"BindReadOnlyPaths={selected}/auth.json:{scratch}/auth.json\n"
        f"BindReadOnlyPaths=%h/.local/share/gway-agent-ops/codex-home/config.toml:{scratch}/config.toml\n"
    )


if __name__ == "__main__":
    try:
        uid = os.getuid()
        home = Path(pwd.getpwuid(uid).pw_dir)
        if (not uid or uid != os.geteuid() or home != Path.home()
                or home.resolve(strict=True) != home or sys.argv[1:] != ["--print-dropin"]):
            raise IdentityUnavailable("unsafe")
        print(dropin(home, os.environ), end="")
    except (OSError, ValueError, KeyError, RuntimeError, TypeError):
        sys.exit("quota owner configuration unavailable")
