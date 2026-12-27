"""Durable GitHub reporting outbox; never repeats agent execution."""
from __future__ import annotations
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from .dispatch import DEFAULT_STATE, _private_directory, timestamp

ISSUE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*$")


# Operator-confirmed deletions only. A GitHub 404 also conceals private
# repositories; it is never enough on its own to retire a report.
# gway-wire deletion (repository ID 1359376713) is attested by gway-remote#1011.
CONFIRMED_RETIRED_REPOSITORIES = frozenset({"arthexis/gway-wire"})


class _GitHubNotFound(RuntimeError):
    pass


def _key(issue: str, at: str) -> str:
    if not ISSUE.fullmatch(issue):
        raise ValueError("invalid issue")
    return hashlib.sha256((issue + "\n" + at).encode()).hexdigest()


def _write(path: Path, data: dict) -> None:
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".report-", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump(data, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
        dirfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _validate_report(record: dict, issue: str, at: str, *,
                     delivered: bool = False) -> dict:
    """Fail closed if a report or receipt cannot be bound to its request.

    Delivered receipts intentionally contain no issue/at; their durable
    idempotency marker binds them to the content-addressed filename instead.
    Older valid receipts may omit admin_work_state (treated as not_attested).
    """
    marker = "agent-dispatch:" + _key(issue, at)
    if (type(record) is not dict or record.get("marker") != marker
            or record.get("status") not in ("finished", "codex_failed", "interrupted")
            or ("admin_work_state" in record
                and record["admin_work_state"] != "not_attested")):
        raise ValueError("invalid report journal")
    if not delivered and (record.get("issue") != issue or record.get("at") != at):
        raise ValueError("invalid report identity")
    if "exit_code" in record and record["exit_code"] is not None and type(record["exit_code"]) is not int:
        raise ValueError("invalid report exit code")
    from .findings import REASONS
    reason = record.get("findings_reason")
    if reason is not None and (type(reason) is not str or reason not in REASONS or record.get("findings_state") != "missing_or_invalid"):
        raise ValueError("invalid findings reason")
    return record


def read_retirement(path: Path, issue: str, at: str) -> tuple[dict, str]:
    """Verify full original report and retirement evidence before using it."""
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("unsafe report retirement receipt")
    receipt = json.loads(path.read_text(encoding="utf-8"))
    return validate_retirement(receipt, issue, at)


def validate_retirement(receipt, issue, at):
    """Validate already-read historical retirement evidence."""
    if (type(receipt) is not dict or receipt.get("schema") != 1
            or receipt.get("reason") != "confirmed_repository_deleted"
            or receipt.get("repository") != issue.rsplit("#", 1)[0].lower()
            or receipt["repository"] not in CONFIRMED_RETIRED_REPOSITORIES
            or receipt.get("issue_http_status") != 404
            or receipt.get("repository_http_status") != 404
            or receipt.get("issue") != issue or receipt.get("at") != at
            or type(receipt.get("original_report_json")) is not str):
        raise ValueError("invalid report retirement receipt")
    timestamp(receipt.get("retired_at", ""))
    original = receipt["original_report_json"]
    if hashlib.sha256(original.encode("utf-8")).hexdigest() != receipt.get("original_sha256"):
        raise ValueError("invalid retired report digest")
    report = _validate_report(json.loads(original), issue, at)
    if receipt.get("marker") != report["marker"] or receipt.get("status") != report["status"]:
        raise ValueError("invalid retirement binding")
    return report, original


def enqueue(issue: str, at: str, *, state_dir: Path | None = None,
            status: str = "interrupted", exit_code: int | None = None,
            audit: bool = False, receipt_state: str | None = None, receipt: dict | None = None,
            findings: dict | None = None, findings_state: str | None = None,
            findings_reason: str | None = None, execution_started_at: str | None = None, local_only: bool = False,
            terminal_notify=None) -> dict:
    """Persist sanitized report prior to attempting network delivery."""
    root = Path(state_dir or DEFAULT_STATE)
    _private_directory(root)
    if type(local_only) is not bool:
        raise ValueError("invalid_report_scope")
    outbox = root / ("local-reports" if local_only else "outbox")
    _private_directory(outbox)
    identity = _key(issue, at)
    path = outbox / (identity + ".json")
    if path.is_symlink():
        raise ValueError("unsafe report path")
    retirement = root / "retired-report-archives" / path.name
    if not local_only and (retirement.exists() or retirement.is_symlink()):
        return read_retirement(retirement, issue, at)[0]
    if path.exists():
        # A partial or stale record must not substitute for this invocation's
        # durable process result; observe and admission use the same contract.
        return _validate_report(json.loads(path.read_text(encoding="utf-8")),
                                issue, at)
    if status not in ("interrupted", "finished", "codex_failed"):
        raise ValueError("invalid reporting status")
    # Terminal applies to Codex only, not independent host effects.
    record = {"issue": issue, "at": at, "status": status, "exit_code": exit_code,
              "admin_work_state": "not_attested",
              "marker": "agent-dispatch:" + identity, "terminal_recorded_at": timestamp()}
    if execution_started_at is not None:
        record["execution_started_at"] = timestamp(execution_started_at)
    if audit:
        from .audit_receipt import validate
        allowed = ("receipt_valid", "receipt_missing", "receipt_invalid",
                   "audit_workspace_modified", "codex_failed", "codex_timeout",
                   "codex_unavailable")
        if receipt_state not in allowed:
            raise ValueError("invalid receipt state")
        if receipt_state == "receipt_valid":
            if not isinstance(receipt, dict):
                raise ValueError("missing receipt")
            record["receipt"] = validate(receipt, issue=issue, at=at, scope=receipt.get("scope"))
        elif receipt is not None:
            raise ValueError("unvalidated receipt")
        record["audit"] = True
        record["receipt_state"] = receipt_state
    if findings_state is not None:
        if findings_state not in ("validated", "missing_or_invalid"):
            raise ValueError("invalid findings state")
        if findings_state == "validated":
            from .findings import parse_findings, MARKER
            if not isinstance(findings, dict) or parse_findings(
                    MARKER + json.dumps(findings)) is None:
                raise ValueError("invalid findings")
            record["findings"] = findings
        elif findings is not None:
            raise ValueError("unexpected findings")
        record["findings_state"] = findings_state
    elif findings is not None:
        raise ValueError("findings state required")
    if findings_reason is not None:
        from .findings import REASONS
        if findings_state != "missing_or_invalid" or type(findings_reason) is not str or findings_reason not in REASONS:
            raise ValueError("invalid findings reason")
        record["findings_reason"] = findings_reason
    _write(path, record)
    try:
        from .activity_feed import publish
        publish(issue, at, status)
    except Exception:
        pass
    # The verified job report is already durable. Notification failures
    # cannot alter reporting, release/admission or Codex results. Duplicate
    # enqueue reads the existing record above and never replays the sound.
    if terminal_notify is None:
        from .lcd_notification import notify_terminal
        terminal_notify = notify_terminal
    try:
        terminal_notify(record)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    return record


def _api(args: list[str], *, runner=subprocess.run, timeout=25):
    result = runner(["gh", "api", *args], capture_output=True, text=True,
                    timeout=timeout, check=False)
    if result.returncode:
        # Match the gh transport's diagnostic, not a substring from a body.
        if re.fullmatch(r"gh: (?:Not Found \(HTTP 404\)|HTTP 404)", result.stderr.strip()):
            raise _GitHubNotFound("github_reporting_not_found")
        raise RuntimeError("github_reporting_unavailable")
    return json.loads(result.stdout)


def deliver(record: dict, *, runner=subprocess.run, deadline=None,
            clock=time.monotonic) -> None:
    """Idempotent against successfully posted but locally unacknowledged reports."""
    repository, number = record["issue"].rsplit("#", 1)
    endpoint = f"repos/{repository}/issues/{number}/comments"
    def bounded_api(args):
        remaining = 25 if deadline is None else deadline - clock()
        if remaining <= 0:
            raise RuntimeError("report_time_budget_exceeded")
        return _api(args, runner=runner, timeout=min(25, remaining))

    # gh 2.23 does not support --slurp. Query bounded pages explicitly,
    # failing closed rather than posting when any page cannot be inspected.
    for page in range(1, 1001):
        rows = bounded_api([f"{endpoint}?per_page=100&page={page}"])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise RuntimeError("github_reporting_invalid_response")
        if any(record["marker"] in str(row.get("body", "")) for row in rows):
            return
        if len(rows) < 100:
            break
    else:
        raise RuntimeError("github_reporting_pagination_exceeded")
    message = (f"Agent invocation {record['at']}: {record['status']}."
               + (f" Codex exit code: {record['exit_code']}." if record["exit_code"] is not None else "")
               + f"\n<!-- {record['marker']} -->")
    if record.get("findings_state") == "validated":
        from .findings import parse_findings, MARKER
        report = parse_findings(MARKER + json.dumps(record.get("findings")))
        if report is None:
            raise ValueError("invalid stored findings")
        lines = [f"Agent findings for {record['at']}", "",
                 "**Summary:** " + report["summary"], "", "**Findings:**"]
        lines.extend("- " + item for item in report["findings"])
        lines.extend(["", "**Evidence:**"])
        lines.extend("- " + item for item in report["evidence"])
        lines.extend(["", "**Limitations:** " + report["limitations"],
                      "", f"<!-- {record['marker']} -->"])
        message = "\n".join(lines)
    elif record.get("findings_state") == "missing_or_invalid":
        message = (f"Agent invocation {record['at']}: Codex exited successfully, "
                   "but the required structured findings report was missing or invalid. "
                   "Work is not validated; manual review is required. "
                   + ("Reason: " + record["findings_reason"] + "." if record.get("findings_reason") else "")
                   + f"\n<!-- {record['marker']} -->")
    if record.get("audit") is True:
        state = record.get("receipt_state")
        if state == "receipt_valid":
            from .audit_receipt import validate
            receipt = record.get("receipt")
            if not isinstance(receipt, dict):
                raise ValueError("invalid stored receipt")
            receipt = validate(receipt, issue=record["issue"], at=record["at"],
                               scope=receipt.get("scope"))
            checks = " ".join(f"{name}={receipt['checks'][name]}" for name in ("T1", "T2", "T3", "T4"))
            message = (f"Agent read-only audit {record['at']}: validated receipt. "
                       f"Scope: {receipt['scope']}. {checks}. "
                       f"Summary: {receipt['summary']}."
                       f"\n<!-- {record['marker']} -->")
        else:
            if state not in ("receipt_missing", "receipt_invalid", "audit_workspace_modified",
                             "codex_failed", "codex_timeout", "codex_unavailable"):
                raise ValueError("invalid stored receipt")
            message = (f"Agent read-only audit {record['at']}: {state}; "
                       f"execution={record['status']}. No validated PASS evidence."
                       f"\n<!-- {record['marker']} -->")
    if record.get("admin_work_state") == "not_attested":
        marker_line = f"\n<!-- {record['marker']} -->"
        message = message.replace(
            marker_line,
            "\nExternal services, deployments and administrative jobs are "
            "not attested by this Codex process result." + marker_line)
    bounded_api([endpoint, "-f", f"body={message}"])


def _confirm_retired_repository(issue: str, *, runner, deadline, clock) -> bool:
    repository = issue.rsplit("#", 1)[0].lower()
    if repository not in CONFIRMED_RETIRED_REPOSITORIES:
        return False
    remaining = deadline - clock()
    if remaining <= 0:
        return False
    try:
        _api([f"repos/{repository}"], runner=runner, timeout=min(25, remaining))
    except _GitHubNotFound:
        return True
    return False


def flush(*, state_dir: Path | None = None, runner=subprocess.run,
          max_reports=4, budget_seconds=80, clock=time.monotonic) -> dict:
    """Serialize bounded outbox-only GitHub delivery across concurrent callers.

    A timer may call `agent report` repeatedly. It must never invoke Codex or
    re-submit an issue. Unsent items stay on disk; a crash after posting is
    reconciled by the existing remote marker check on the next tick.
    """
    if type(max_reports) is not int or not 1 <= max_reports <= 16:
        raise ValueError("invalid report batch size")
    if type(budget_seconds) not in (int, float) or not 0 < budget_seconds <= 300:
        raise ValueError("invalid report time budget")
    root = Path(state_dir or DEFAULT_STATE)
    outbox = root / "outbox"
    if outbox.is_symlink():
        raise ValueError("unsafe outbox path")
    if not outbox.exists():
        return {"sent": 0, "pending": 0}
    _private_directory(root)
    _private_directory(outbox)
    gate = root / "report.lock"
    if gate.is_symlink():
        raise ValueError("unsafe report lock")
    fd = os.open(gate, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("unsafe report lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Another agent report is processing this outbox; the next timer
            # tick will retry. Never race the GitHub marker-check/Post pair.
            return {"sent": 0, "pending": sum(1 for _ in outbox.glob("*.json"))}
        deadline = clock() + budget_seconds
        sent = 0
        pending = 0
        delivered = root / "delivered"
        _private_directory(delivered)
        retired = root / "retired-report-archives"
        _private_directory(retired)
        # A failed or malformed report must not monopolize the first batch
        # forever. Persist the last *attempted* filename under report.lock;
        # restart resumes at the next filename, with wrap-around.
        cursor = root / "report-cursor.json"
        if cursor.is_symlink():
            raise ValueError("unsafe report cursor")
        after = ""
        if cursor.exists():
            previous = json.loads(cursor.read_text(encoding="utf-8"))
            after = previous.get("last") if type(previous) is dict else None
            if type(after) is not str or not re.fullmatch(r"[0-9a-f]{64}\.json", after):
                raise ValueError("invalid report cursor")
        files = sorted(outbox.glob("*.json"))
        start = next((i for i, path in enumerate(files) if path.name > after), 0)
        scheduled = files[start:] + files[:start]
        for index, path in enumerate(scheduled):
            if index >= max_reports or clock() >= deadline:
                pending += 1
                continue
            # Cursor first: a crash cannot starve later entries. Retry of a
            # previously posted comment is still safe via the GitHub marker.
            if after != path.name:
                _write(cursor, {"last": path.name})
                after = path.name
            if path.is_symlink():
                pending += 1
                continue
            try:
                original = path.read_bytes().decode("utf-8")
                record = json.loads(original)
                if type(record) is not dict or type(record.get("issue")) is not str or type(record.get("at")) is not str:
                    raise ValueError("invalid report journal")
                _validate_report(record, record["issue"], record["at"])
                if path.name != _key(record["issue"], record["at"]) + ".json":
                    raise ValueError("invalid report filename")
                retirement = retired / path.name
                if retirement.is_symlink():
                    raise ValueError("unsafe report retirement receipt")
                if retirement.exists():
                    _, archived = read_retirement(retirement, record["issue"], record["at"])
                    if original != archived or (delivered / path.name).exists() or (delivered / path.name).is_symlink():
                        raise ValueError("conflicting report retirement")
                    path.unlink()
                    continue
                if not record.get("delivery_attempted"):
                    record["delivery_attempted"] = True
                    _write(path, record)
                    original = path.read_bytes().decode("utf-8")
                try:
                    deliver(record, runner=runner, deadline=deadline, clock=clock)
                except _GitHubNotFound:
                    if not _confirm_retired_repository(
                            record["issue"], runner=runner, deadline=deadline, clock=clock):
                        raise
                    if (delivered / path.name).exists() or (delivered / path.name).is_symlink():
                        raise ValueError("conflicting delivered receipt")
                    # The pre-release minimal receipts are historical evidence,
                    # not authority to discard a potentially different report.
                    # Keep them untouched; bind any present record by digest.
                    legacy = root / "retired-reports" / path.name
                    if legacy.parent.is_symlink() or legacy.is_symlink():
                        raise ValueError("unsafe legacy retirement path")
                    legacy_digest = hashlib.sha256(legacy.read_bytes()).hexdigest() if legacy.exists() else None
                    _write(retirement, {
                        "legacy_retirement_sha256": legacy_digest,
                        "schema": 1,
                        "repository": record["issue"].rsplit("#", 1)[0].lower(),
                        "issue_http_status": 404, "repository_http_status": 404,
                        "retirement_evidence": "https://github.com/arthexis/gway-remote/issues/1011#issuecomment-7595867654",
                        "original_report_json": original,
                        "original_sha256": hashlib.sha256(original.encode("utf-8")).hexdigest(),
                        "issue": record["issue"], "at": record["at"],
                        "marker": record["marker"], "status": record["status"],
                        "reason": "confirmed_repository_deleted",
                        "retired_at": timestamp(),
                    })
                    path.unlink()
                    continue
                _write(delivered / path.name, {"marker": record["marker"], "status": record["status"],
                             "exit_code": record.get("exit_code"),
                             "audit": record.get("audit", False), "receipt_state": record.get("receipt_state"),
                             "receipt": record.get("receipt"),
                             "findings_state": record.get("findings_state"),
                             "findings_reason": record.get("findings_reason"),
                             "execution_started_at": record.get("execution_started_at"),
                             "terminal_recorded_at": record.get("terminal_recorded_at"),
                             "delivered_at": timestamp(),
                             "admin_work_state": record.get("admin_work_state", "not_attested")})
                path.unlink()
                sent += 1
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                pending += 1
        return {"sent": sent, "pending": pending}
    finally:
        os.close(fd)

def recover(*, state_dir: Path | None = None, active: tuple[str, str] | None = None) -> int:
    """Validate accepted journal without automatically reporting old executions.

    This compatibility entrypoint remains under the execution lock for callers.
    Only a normal Codex return or explicit operator reconciliation can turn
    an accepted identity terminal. Lost locks and process exit are not proof
    that an uncertain old invocation should be reported as interrupted.
    """
    root = Path(state_dir or DEFAULT_STATE)
    ledger = root / "accepted.jsonl"
    if ledger.is_symlink():
        raise ValueError("unsafe dispatch journal")
    if not ledger.exists():
        return 0
    for line in ledger.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        if (type(record) is not dict or type(record.get("issue")) is not str
                or type(record.get("at")) is not str):
            raise ValueError("invalid acceptance journal")
        _key(record["issue"], record["at"])
    # Keep the active parameter for existing callers; it confers no authority
    # to synthesize terminal reports for any accepted identity.
    return 0
