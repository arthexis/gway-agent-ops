"""Read-only cross-repository projection of trusted issues."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .contracts import issue_row
from .dispatch import DEFAULT_STATE, ISSUE, timestamp
from .github_issues import IssueRejected
from .github_search import ASSIGNMENT_LIMIT, search_issue_page, search_issues


def _history(state_dir: Path) -> dict:
    ledger = state_dir / "accepted.jsonl"
    latest = {}
    if not ledger.exists():
        return latest
    if ledger.is_symlink():
        raise ValueError("unsafe dispatch journal")
    with ledger.open(encoding="utf-8") as entries:
        for line in entries:
            record = json.loads(line)
            identity = record["issue"]
            if identity not in latest or record["at"] > latest[identity]["at"]:
                latest[identity] = record
    return latest


def list_issues(*, allowed_repositories: tuple[str, ...] | None = None,
                state_dir: Path | None = None, runner=None,
                creator: str = "arthexis") -> list[dict]:
    """Search GitHub, never the deploy-target inventory. The old arg is ignored.

    Search is bounded. Incomplete or invalid responses fail closed; no partial
    list is presented as complete. Discovery is not execution authorization.
    """
    history = _history(Path(state_dir or DEFAULT_STATE))
    opts = {"creator": creator}
    if runner is not None:
        opts["runner"] = runner
    return sorted(_project(search_issues(**opts), history),
                  key=lambda row: (row["repository"], row["number"]))


def list_issue_page(*, allowed_repositories=None, limit=ASSIGNMENT_LIMIT, cursor=None, node_filter=None,
                    issue_label=None, state_dir: Path | None = None, runner=None,
                    creator="arthexis", clock=None) -> dict:
    """One stable candidate page; local accepted evidence is not fleet history."""
    opts = {"allowed_repositories": allowed_repositories, "limit": limit,
            "cursor": cursor, "node_filter": node_filter,
            "issue_label": issue_label, "creator": creator}
    if runner is not None:
        opts["runner"] = runner
    if clock is not None:
        opts["clock"] = clock
    items, next_cursor = search_issue_page(**opts)
    keys = {_identity(item) for item in items}
    submitted = _submitted(Path(state_dir or DEFAULT_STATE), keys) if keys else set()
    return {"issues": _project((item for item in items if _identity(item) not in submitted), {}),
            "next_cursor": next_cursor}


def _identity(item):
    return f"{item['repository']}#{item['number']}".casefold()


def _submitted(root, keys):
    """Exclude only local durable submission evidence, not routing labels."""
    accepted, requests = root / "accepted.jsonl", root / "requests"
    seen = set()

    def receipt(raw):
        row = json.loads(raw)
        issue, at = row["issue"], row["at"]
        if (not isinstance(issue, str) or not ISSUE.fullmatch(issue)
                or not isinstance(at, str) or timestamp(at) != at):
            raise ValueError("invalid dispatch receipt")
        return issue, at

    try:
        if accepted.is_symlink() or requests.is_symlink():
            raise ValueError("unsafe dispatch receipts")
        if accepted.exists():
            if not accepted.is_file() or accepted.stat().st_size > 4 * 1024 * 1024:
                raise ValueError("unavailable acceptance ledger")
            with accepted.open(encoding="utf-8") as ledger:
                for line in ledger:
                    issue, _ = receipt(line)
                    if issue.casefold() in keys:
                        seen.add(issue.casefold())
        if requests.exists() and not requests.is_dir():
            raise ValueError("invalid request receipt directory")
        for i, path in enumerate(requests.glob("*.json")):
            if (i >= 1000 or path.is_symlink() or not path.is_file()
                    or path.stat().st_size > 16384):
                raise ValueError("unavailable bounded request receipts")
            issue, at = receipt(path.read_text(encoding="utf-8"))
            digest = hashlib.sha256((issue + "\n" + at).encode()).hexdigest()
            if path.name != digest + ".json":
                raise ValueError("invalid dispatch receipt identity")
            if issue.casefold() in keys:
                seen.add(issue.casefold())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise IssueRejected("issue_receipts_unavailable") from exc
    return seen


def _project(items, history):
    rows = []
    for item in items:
        repository, number = item["repository"], item["number"]
        key = f"{repository}#{number}"
        accepted = history.get(key)
        state = "open"
        if accepted:
            baseline = accepted.get("comment_baseline")
            state = ("attended" if type(baseline) is int and item["comments"] > baseline
                     else "sent")
        rows.append(issue_row(repository=repository, number=number,
                              title=item["title"], state=state,
                              comments=item["comments"],
                              sent_at=accepted["at"] if accepted else None,
                              labels=item["labels"], eligible=True,
                              ineligible_reason=None))
    return rows
