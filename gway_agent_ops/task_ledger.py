"""Durable discovery and operator authorization ledger; never invokes Codex."""
from __future__ import annotations

import sqlite3
import os
import stat
from datetime import datetime, timezone, timedelta
from pathlib import Path

from .dispatch import ISSUE, _private_directory
from .repository_registry import parse_snapshot


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class TaskLedger:
    """Independent M1 ledger. Existing dispatch admission remains authoritative."""

    def __init__(self, path: Path):
        self.path = Path(path)
        _private_directory(self.path.parent)
        # Check before SQLite opens the path: an existing symlink must never
        # redirect database creation or WAL writes to another location.
        if self.path.is_symlink():
            raise PermissionError("unsafe ledger symlink")
        if self.path.exists():
            prior = self.path.lstat()
            if (not stat.S_ISREG(prior.st_mode) or prior.st_uid != os.getuid()
                    or prior.st_nlink != 1 or prior.st_mode & 0o077):
                raise PermissionError("ledger must be an owned private regular file")
        else:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        self.db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        info = self.path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            self.db.close()
            raise PermissionError("ledger must be an owned private regular file")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY,
                issue TEXT NOT NULL UNIQUE,
                state TEXT NOT NULL CHECK(state IN
                    ('requested','approved','vetoed','withdrawn','running',
                     'interrupted','finished','failed')),
                priority INTEGER NOT NULL DEFAULT 2 CHECK(priority BETWEEN 0 AND 3),
                source TEXT NOT NULL DEFAULT 'github',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY,
                task_id INTEGER NOT NULL REFERENCES tasks(id),
                action TEXT NOT NULL,
                actor TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                at TEXT NOT NULL
            );
        """)

        self.db.execute("""CREATE TABLE IF NOT EXISTS provenance (
            task_id INTEGER NOT NULL REFERENCES tasks(id),
            origin TEXT NOT NULL,
            external_id TEXT NOT NULL,
            imported_at TEXT NOT NULL,
            PRIMARY KEY(origin,external_id)
        )""")

        self.db.execute("""CREATE TABLE IF NOT EXISTS repository_registry (
            id INTEGER PRIMARY KEY CHECK(id=1),
            revision TEXT NOT NULL,
            refreshed_at TEXT NOT NULL,
            repositories TEXT NOT NULL,
            healthy INTEGER NOT NULL
        )""")

    def refresh_repositories(self, raw):
        """Apply validated Remote export, or fail closed on invalid refresh."""
        import json
        try:
            revision, repos = parse_snapshot(raw)
        except (ValueError, TypeError):
            self.invalidate_registry()
            raise ValueError("repository registry unavailable or invalid")
        self.db.execute("""INSERT INTO repository_registry VALUES(1,?,?,?,1)
            ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,
            refreshed_at=excluded.refreshed_at,repositories=excluded.repositories,healthy=1""",
            (revision, utc_now(), json.dumps(repos)))
        return repos

    def invalidate_registry(self):
        self.db.execute("UPDATE repository_registry SET healthy=0 WHERE id=1 AND healthy<>0")

    def registry_status(self):
        import json
        row = self.db.execute("SELECT * FROM repository_registry WHERE id=1").fetchone()
        fresh = bool(row and row["healthy"] and datetime.fromisoformat(row["refreshed_at"]) >= datetime.now(timezone.utc) - timedelta(hours=1))
        return {"healthy": fresh,
                "revision": row["revision"] if row else None,
                "refreshed_at": row["refreshed_at"] if row else None,
                "repositories": json.loads(row["repositories"]) if row else [],
                "stale": bool(row and not fresh)}

    def require_eligible(self, issue):
        """Validate identity; deploy-target registry is not task authority."""
        if not isinstance(issue, str) or not ISSUE.fullmatch(issue):
            raise ValueError("invalid issue")

    def attach_provenance(self, issue, origin, external_id):
        """Idempotent linkage only; never imports authorization."""
        if origin not in ("gway-remote", "agent-ops-dispatch"):
            raise ValueError("invalid provenance origin")
        if not isinstance(external_id, str) or not external_id.strip():
            raise ValueError("invalid external id")
        task = self.get(issue)
        if task is None:
            raise ValueError("unknown task")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("INSERT OR IGNORE INTO provenance VALUES(?,?,?,?)",
                            (task["id"], origin, external_id, utc_now()))
            row = self.db.execute(
                "SELECT task_id FROM provenance WHERE origin=? AND external_id=?",
                (origin, external_id)).fetchone()
            if row["task_id"] != task["id"]:
                raise ValueError("provenance identity conflict")
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def provenance_for(self, issue):
        return [dict(row) for row in self.db.execute(
            "SELECT p.* FROM provenance p JOIN tasks t ON t.id=p.task_id "
            "WHERE t.issue=? ORDER BY p.origin,p.external_id", (issue,))]

    def list_tasks(self):
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM tasks ORDER BY priority,created_at,id")]

    def events_for(self, issue):
        return [dict(row) for row in self.db.execute(
            "SELECT e.* FROM events e JOIN tasks t ON t.id=e.task_id "
            "WHERE t.issue=? ORDER BY e.id", (issue,))]

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def get(self, issue):
        row = self.db.execute("SELECT * FROM tasks WHERE issue=?", (issue,)).fetchone()
        return dict(row) if row else None

    def _event(self, task_id, action, actor, detail=""):
        self.db.execute(
            "INSERT INTO events(task_id,action,actor,detail,at) VALUES(?,?,?,?,?)",
            (task_id, action, actor, detail, utc_now()))

    def discover(self, issue, *, priority=2):
        if not isinstance(issue, str) or not ISSUE.fullmatch(issue):
            raise ValueError("invalid issue")
        if type(priority) is not int or priority not in range(4):
            raise ValueError("invalid priority")
        self.require_eligible(issue)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            stamp = utc_now()
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO tasks(issue,state,priority,created_at,updated_at) "
                "VALUES(?,'requested',?,?,?)", (issue, priority, stamp, stamp))
            task = self.get(issue)
            if cursor.rowcount:
                self._event(task["id"], "discovered", "github")
            self.db.execute("COMMIT")
            return task
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def discover_verified(self, issue, *, resolver=None, node=None):
        """Opt-in discovery, validated against GitHub; no Codex execution."""
        from .github_issues import resolve, IssueRejected
        self.require_eligible(issue)
        check = resolver or resolve
        data = check(issue)
        if data["state"] != "open" or data["creator"].casefold() != "arthexis":
            raise IssueRejected("untrusted_issue")
        import socket
        from .pickup_policy import NODE
        node = node or socket.gethostname()
        labels = data.get("labels", [])
        if (not NODE.fullmatch(node) or node not in labels or "on-hold" in labels
                or sum(bool(NODE.fullmatch(label)) for label in labels) != 1):
            raise IssueRejected("missing_opt_in_label")
        return self.discover(issue)

    def reconcile_issue(self, issue, *, resolver=None):
        """Verify withdrawal without treating GitHub outages as removal."""
        from .github_issues import resolve, IssueRejected
        self.require_eligible(issue)
        check = resolver or resolve
        try:
            data = check(issue)
        except IssueRejected as exc:
            if exc.code != "issue_not_open":
                raise
            data = {"state": "closed", "labels": []}
        # Explicit ledger approval is independent of auto-pickup labels.
        # Only a verified closed issue withdraws existing manual authority.
        if data["state"] == "open":
            return self.get(issue)
        task = self.get(issue)
        if task is None or task["state"] not in ("requested", "approved"):
            return task
        action = "withdraw_approved" if task["state"] == "approved" else "withdraw"
        return self.decide(issue, action, actor="discovery", reason="verified issue withdrawal")

    def decide(self, issue, action, *, actor, reason=""):
        if not isinstance(actor, str) or not actor.strip() or actor == "github":
            raise ValueError("explicit operator identity required")
        transitions = {
            "approve": ("requested", "approved"),
            "veto": ("requested", "vetoed"),
            "veto_approved": ("approved", "vetoed"),
            "lift_veto": ("vetoed", "requested"),
            "withdraw": ("requested", "withdrawn"),
            "withdraw_approved": ("approved", "withdrawn"),
        }
        if action not in transitions:
            raise ValueError("invalid action")
        if action.startswith("veto") and not reason.strip():
            raise ValueError("veto requires reason")
        expected, target = transitions[action]
        if action == "approve":
            self.require_eligible(issue)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            updated = self.db.execute(
                "UPDATE tasks SET state=?,updated_at=? WHERE issue=? AND state=?",
                (target, utc_now(), issue, expected))
            if updated.rowcount != 1:
                raise ValueError("task missing or invalid state transition")
            task = self.get(issue)
            self._event(task["id"], action, actor, reason)
            self.db.execute("COMMIT")
            return task
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def next_approved(self):
        """Read-only eligible candidate view, not execution authorization."""
        rows = self.db.execute(
            "SELECT * FROM tasks WHERE state='approved' "
            "ORDER BY priority,created_at,id").fetchall()
        for row in rows:
            try:
                self.require_eligible(row["issue"])
            except ValueError:
                continue
            return dict(row)
        return None

    def recover(self):
        """Fail closed after interruption; never return running work to approved."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            rows = self.db.execute("SELECT id FROM tasks WHERE state='running'").fetchall()
            for row in rows:
                self.db.execute("UPDATE tasks SET state='interrupted',updated_at=? WHERE id=?",
                                (utc_now(), row["id"]))
                self._event(row["id"], "interrupted", "recovery")
            self.db.execute("COMMIT")
            return len(rows)
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
