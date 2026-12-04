"""Bounded, authenticated cross-repository GitHub issue discovery.

Search provides a read-only candidate view, never execution authorization.
Submit and execute always re-fetch the exact issue through github_issues.resolve.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import subprocess
import time
from urllib.parse import urlencode

from .github_issues import IssueRejected, REPOSITORY

NODE_LABEL = re.compile(r"gway-[0-9]{3}", re.ASCII)
PAGE_SIZE = 100
MAX_PAGES = 3


def search_issues(*, label: str | None = None, creator: str = "arthexis",
                  runner=subprocess.run) -> list[dict]:
    if (label is not None and (not isinstance(label, str) or
            not NODE_LABEL.fullmatch(label))) or creator != "arthexis":
        raise IssueRejected("invalid_issue_search")
    query = urlencode({"q": f"is:issue is:open author:{creator}" + (f" label:{label}" if label else ""),
                       "per_page": PAGE_SIZE})
    rows, seen = [], set()
    for page in range(1, MAX_PAGES + 1):
        argv = ["gh", "api", f"search/issues?{query}&page={page}"]
        try:
            result = runner(argv, capture_output=True, text=True, timeout=30,
                            check=False, env={k: v for k, v in os.environ.items()
                                              if k not in ("GH_TOKEN", "GITHUB_TOKEN")})
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise IssueRejected("github_unavailable") from exc
        if result.returncode:
            raise IssueRejected("github_unavailable")
        try:
            payload = json.loads(result.stdout)
            if (not isinstance(payload, dict) or type(payload.get("total_count")) is not int
                    or type(payload.get("incomplete_results")) is not bool
                    or not isinstance(payload.get("items"), list)):
                raise ValueError("invalid search response")
            if (payload["total_count"] < 0 or payload["incomplete_results"]
                    or payload["total_count"] > PAGE_SIZE * MAX_PAGES):
                raise IssueRejected("issue_search_incomplete")
            if payload["total_count"] < len(rows) + len(payload["items"]):
                raise ValueError("search count mismatch")
            for item in payload["items"]:
                row = _search_row(item, creator, label)
                key = (row["repository"], row["number"])
                if key in seen:
                    raise ValueError("duplicate issue")
                seen.add(key)
                rows.append(row)
        except IssueRejected:
            raise
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            raise IssueRejected("github_unavailable") from exc
        if len(rows) == payload["total_count"]:
            return rows
        if not payload["items"]:
            raise IssueRejected("issue_search_incomplete")
    raise IssueRejected("issue_search_incomplete")


def _search_row(item, creator, label=None):
    if not isinstance(item, dict) or "pull_request" in item:
        raise ValueError("unexpected search result")
    url = item.get("repository_url")
    match = re.fullmatch(r"https://api[.]github[.]com/repos/([^/]+)/([^/]+)", url or "")
    if not match:
        raise ValueError("invalid repo URL")
    repo = f"{match.group(1)}/{match.group(2)}"
    if (not REPOSITORY.fullmatch(repo)
            or any(s in (".", "..") for s in repo.split("/"))
            or item.get("state") != "open"
            or item.get("user", {}).get("login", "").casefold() != creator
            or type(item.get("number")) is not int or item["number"] <= 0
            or type(item.get("comments")) is not int or item["comments"] < 0
            or not isinstance(item.get("title"), str)):
        raise ValueError("untrusted search result")
    labels = item.get("labels")
    if (not isinstance(labels, list)
            or any(not isinstance(x, dict) or not isinstance(x.get("name"), str)
                   for x in labels)):
        raise ValueError("invalid labels")
    names = [x["name"] for x in labels]
    if label is not None and label not in names:
        raise ValueError("missing requested label")
    return {"repository": repo, "number": item["number"],
            "title": item["title"], "state": "open",
            "creator": creator, "comments": item["comments"], "labels": names}


ASSIGNMENT_NODE = re.compile(r"gway-[0-9]+", re.ASCII)
CURSOR_FORM = re.compile(r"[A-Za-z0-9_-]{1,768}", re.ASCII)
CURSOR_TTL_SECONDS = 900
ASSIGNMENT_LIMIT = 25
MAX_ASSIGNMENT_LIMIT = 50
GITHUB_SEARCH_LIMIT = 1000
MAX_ASSIGNMENT_REPOSITORIES = 256
MAX_ASSIGNMENT_REPOSITORY_BYTES = 201


def _encode_cursor(fields):
    raw = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _cursor_fields(cursor, scope, now, limit):
    if cursor is None:
        return [1, 1, now, scope]
    try:
        if not isinstance(cursor, str) or not CURSOR_FORM.fullmatch(cursor):
            raise ValueError("invalid cursor encoding")
        fields = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if not isinstance(fields, list) or len(fields) != 4 or _encode_cursor(fields) != cursor:
            raise ValueError("invalid cursor shape")
        version, page, at, stored_scope = fields
        if (type(version) is not int or version != 1 or type(page) is not int
                or page < 2 or (page - 1) * limit >= GITHUB_SEARCH_LIMIT
                or type(at) is not int or not 0 <= now - at <= CURSOR_TTL_SECONDS
                or stored_scope != scope):
            raise ValueError("invalid cursor scope")
        return fields
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise IssueRejected("invalid_issue_cursor") from exc


def _repository_scope(repositories):
    if (not isinstance(repositories, (tuple, list))
            or not 1 <= len(repositories) <= MAX_ASSIGNMENT_REPOSITORIES
            or any(not isinstance(repo, str) or len(repo) > MAX_ASSIGNMENT_REPOSITORY_BYTES
                   or not REPOSITORY.fullmatch(repo)
                   or any(part in (".", "..") for part in repo.split("/"))
                   for repo in repositories)):
        raise IssueRejected("issue_repository_allowlist_unavailable")
    normalized = sorted({repo.casefold() for repo in repositories})
    fingerprint = hashlib.sha256("\n".join(normalized).encode("ascii")).hexdigest()
    return frozenset(normalized), fingerprint


def assignment_repositories_from_env(value):
    """Parse the trusted adapter's exact comma-separated export, not a user filter."""
    if (not isinstance(value, str) or not value
            or len(value) > MAX_ASSIGNMENT_REPOSITORIES * (MAX_ASSIGNMENT_REPOSITORY_BYTES + 1)):
        raise IssueRejected("issue_repository_allowlist_unavailable")
    repositories = tuple(value.split(","))
    _repository_scope(repositories)
    return repositories


def search_issue_page(*, allowed_repositories=None, limit=ASSIGNMENT_LIMIT, cursor=None, node_filter=None,
                      issue_label=None, creator="arthexis", runner=subprocess.run,
                      clock=time.time):
    """Fetch one upstream page; a cursor is only a bounded read position."""
    if (creator != "arthexis" or type(limit) is not int or not 1 <= limit <= MAX_ASSIGNMENT_LIMIT
            or (node_filter is not None and (not isinstance(node_filter, str)
                or (node_filter != "unassigned" and (len(node_filter) > 16
                    or not ASSIGNMENT_NODE.fullmatch(node_filter)))))
            or (issue_label is not None and (not isinstance(issue_label, str)
                or not 1 <= len(issue_label) <= 64 or issue_label != issue_label.strip()
                or not issue_label.isprintable() or '"' in issue_label or "\\" in issue_label))):
        raise IssueRejected("invalid_issue_search")

    allowed, repository_scope = _repository_scope(allowed_repositories)
    scope = [creator, limit, node_filter, issue_label, repository_scope]
    fields = _cursor_fields(cursor, scope, int(clock()), limit)
    _, page, at, _ = fields
    cutoff = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    terms = ["is:issue", "is:open", f"author:{creator}", f"created:<={cutoff}"]
    explicit_node = node_filter if node_filter != "unassigned" else None
    if explicit_node:
        terms.append(f"label:{explicit_node}")
    if issue_label:
        terms.append(f'label:"{issue_label}"')
    query = urlencode({"q": " ".join(terms), "per_page": limit, "page": page,
                       "sort": "created", "order": "desc"})
    try:
        result = runner(["gh", "api", f"search/issues?{query}"], capture_output=True,
                        text=True, timeout=30, check=False,
                        env={k: v for k, v in os.environ.items()
                             if k not in ("GH_TOKEN", "GITHUB_TOKEN")})
        if result.returncode:
            raise IssueRejected("github_unavailable")
        payload = json.loads(result.stdout)
        total = payload["total_count"]
        items = payload["items"]
        offset = (page - 1) * limit
        if (type(total) is not int or total < 0 or not isinstance(items, list)
                or type(payload["incomplete_results"]) is not bool):
            raise ValueError("invalid search response")
        if (payload["incomplete_results"] or total > GITHUB_SEARCH_LIMIT
                or len(items) != min(limit, max(0, total - offset))):
            raise IssueRejected("issue_search_incomplete")

        rows, seen, previous = [], set(), cutoff
        for item in items:
            row = _search_row(item, creator, explicit_node)
            created = item.get("created_at")
            if (not isinstance(created, str) or not re.fullmatch(
                    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", created)
                    or created > previous):
                raise ValueError("unstable search order")
            previous = created
            key = (row["repository"].casefold(), row["number"])
            if key in seen or (issue_label is not None and issue_label not in row["labels"]):
                raise ValueError("untrusted search result")
            seen.add(key)
            if row["repository"].casefold() not in allowed:
                continue
            if node_filter != "unassigned" or not any(
                    ASSIGNMENT_NODE.fullmatch(label) for label in row["labels"]):
                rows.append(row)
        fields[1] += 1
        return rows, (_encode_cursor(fields) if offset + len(items) < total else None)
    except IssueRejected:
        raise
    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError, KeyError, AttributeError) as exc:
        raise IssueRejected("github_unavailable") from exc
