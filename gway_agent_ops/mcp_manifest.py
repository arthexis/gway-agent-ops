"""Emit the installed AgentOps MCP provider manifest for administrative deployment.

The output is data only. The deployment orchestrator publishes it to the
root-controlled provider installation directory after verifying the release.
"""
import argparse
import json
from pathlib import Path

from .release_publication import provider_fields


def manifest(release, *, active=False):
    release = Path(release).resolve(strict=True)
    revision = release.name
    launcher = release
    if active:
        launcher = release.parent.parent / "current"
        if (release.parent.name != "releases" or not launcher.is_symlink()
                or launcher.resolve(strict=True) != release):
            raise ValueError("requested release is not active")
    fields = provider_fields(launcher, revision)
    executable = release / "bin" / "agent-mcp"
    if executable.is_symlink() or not executable.is_file() or not executable.stat().st_mode & 0o111:
        raise ValueError("installed MCP executable missing")
    return fields


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--release", required=True)
    parser.add_argument("--active", action="store_true",
                        help="require current to point at this release and show the active launcher")
    args = parser.parse_args()
    print(json.dumps(manifest(args.release, active=args.active), sort_keys=True))


if __name__ == "__main__":
    main()
