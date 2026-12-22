"""Required developer-continuation bindings and private replay invariants."""


def validate(r, row, deps):
    r.fields(row, ("worktrees", "codex-primary", "codex-agent", "sessions", "tasks"))
    for key in ("worktrees", "codex-primary", "codex-agent"):
        r.hashes(row[key], labels=r.labels[key])
    r.sha(row["sessions"])
    r.restart(row["tasks"])


def build_authorities():
    members = {
        "worktrees": ("repository-owners", "git-worktree"),
        "codex-primary": ("gway-agent-ops", "sqlite-discovery"),
        "codex-agent": ("gway-agent-ops", "sqlite-discovery"),
        "agent-state": ("gway-agent-ops", "owner-contract"),
    }
    return "developer-continuation", members, ('system-rebuild',), validate


def session_digest(selected, streams):
    """Check independently selected session files without interpreting their content."""
    import hashlib
    import json
    import re

    if type(selected) is not dict or len(selected) > 100000:
        raise ValueError("invalid session selection")
    measured = {}
    for key, stream in streams:
        if (type(key) is not str or not re.fullmatch("[0-9a-f]{64}", key)
                or key not in selected or key in measured):
            raise ValueError("unexpected session")
        digest = hashlib.sha256()
        while True:
            block = stream.read(1024 * 1024)
            if type(block) is not bytes:
                raise ValueError("invalid session stream")
            if not block:
                break
            digest.update(block)
        measured[key] = digest.hexdigest()
    if measured != selected:
        raise ValueError("session coverage mismatch")
    return hashlib.sha256(json.dumps(sorted(measured.items()), separators=(",", ":")).encode()).hexdigest()


def verify_roundtrip(rules, captured, restored):
    """Compare selected Git and database manifests, session bytes and task recovery."""
    for row in (captured, restored):
        validate(rules, row, {})
        for key in ("worktrees", "codex-primary", "codex-agent"):
            rules.require(bool(row[key]))
    rules.require(captured == restored)
