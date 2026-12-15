"""Read-only dispatch observation from the durable acceptance and report journals."""
from __future__ import annotations

import json
import hashlib
from pathlib import Path

from .dispatch import DEFAULT_STATE, ISSUE, timestamp
from .reporting import _key, _validate_report, read_retirement
from .progress import read_progress
from .submission_states import DEFERRED, REASONS


def _ledger_stamp(ledger):
    meta = ledger.stat()
    return (meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns)


def _ledger_rows(ledger):
    for line in ledger.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if (type(row) is not dict
                or not isinstance(row.get("issue"), str)
                or not isinstance(row.get("at"), str)):
            raise ValueError("invalid acceptance journal")
        yield row


def display_acceptances(root):
    """Read one stable acceptance index for a single informational scan."""
    ledger = root / "accepted.jsonl"
    if ledger.is_symlink():
        raise ValueError("unsafe dispatch journal")
    try:
        stamp = _ledger_stamp(ledger)
        index = {}
        for row in _ledger_rows(ledger):
            entry = index.setdefault((row["issue"], row["at"]), {})
            if isinstance(row.get("accepted_at"), str):
                entry["accepted_at"] = row["accepted_at"]
        if _ledger_stamp(ledger) == stamp and not ledger.is_symlink():
            return ledger, stamp, index
    except FileNotFoundError:
        pass
    return None


def observe(ref: str, at: str, *, state_dir: Path | None = None,
            _display_acceptances=None, _include_progress=True) -> dict:
    if not isinstance(ref, str) or not ISSUE.fullmatch(ref):
        raise ValueError("invalid_issue_ref")
    if not isinstance(at, str):
        raise ValueError("invalid_timestamp")
    at = timestamp(at)
    root = Path(state_dir or DEFAULT_STATE)
    released = root / "released" / (hashlib.sha256((ref + "\n" + at).encode()).hexdigest() + ".json")
    if released.is_symlink():
        raise ValueError("unsafe release path")
    if released.exists():
        record = json.loads(released.read_text(encoding="utf-8"))
        if record.get("issue") != ref or record.get("at") != at or record.get("state") != "released":
            raise ValueError("invalid release journal")
        # Administrative release is not a claim of Codex success.
        delivery = {"delivery_attempted": False, "delivery_confirmed": False,
                    "execution_terminal": False, "findings_state": None}
        key = _key(ref, at) + ".json"
        for folder in ("delivered", "retired-report-archives", "outbox"):
            path = root / folder / key
            if path.is_symlink():
                raise ValueError("unsafe report path")
            if path.exists():
                report = (read_retirement(path, ref, at)[0] if folder == "retired-report-archives" else
                    _validate_report(json.loads(path.read_text(encoding="utf-8")), ref, at,
                    delivered=(folder == "delivered")))
                delivery = {"delivery_attempted": (folder == "delivered"
                            or report.get("delivery_attempted", False)),
                            "delivery_confirmed": folder == "delivered",
                            "execution_terminal": True,
                            **({"delivery_retired": True} if folder == "retired-report-archives" else {}),
                            "admin_work_state": report.get("admin_work_state", "not_attested"),
                            "findings_reason": report.get("findings_reason"), "findings_state": report.get("findings_state")}
                break
        return {"issue": ref, "at": at, "state": "released",
                "request_terminal": True, **delivery, **_provenance(root, ref, at)}
    ledger = root / "accepted.jsonl"
    if ledger.is_symlink():
        raise ValueError("unsafe dispatch journal")
    if not ledger.exists():
        return _pending_request(root, ref, at)
    accepted = False
    admission = {}
    if _display_acceptances is not None:
        snapshot_path, stamp, index = _display_acceptances
        matched = index.get((ref, at))
        # Reuse only a positive acceptance from this same, unchanged ledger.
        # Missing or changed entries get the normal live lookup.
        if matched is not None and snapshot_path == ledger and _ledger_stamp(ledger) == stamp:
            accepted, admission = True, matched
    if not accepted:
        for row in _ledger_rows(ledger):
            if row["issue"] == ref and row["at"] == at:
                accepted = True
                if isinstance(row.get("accepted_at"), str):
                    admission = {"accepted_at": row["accepted_at"]}
    if not accepted:
        return _pending_request(root, ref, at)
    key = _key(ref, at) + ".json"
    # A crash may leave both records after writing the delivered receipt but
    # before unlinking the outbox entry. Durable delivery evidence wins.
    for folder in ("delivered", "retired-report-archives", "outbox", "local-reports"):
        path = root / folder / key
        if path.is_symlink():
            raise ValueError("unsafe report path")
        if path.exists():
            if folder == "delivered":
                report = _validate_report(
                    json.loads(path.read_text(encoding="utf-8")), ref, at,
                    delivered=True)
                state = report.get("status")
                if state not in ("finished", "codex_failed", "interrupted"):
                    return {"issue": ref, "at": at, "state": "reported_unknown", **_provenance(root, ref, at)}
                return {"issue": ref, "at": at, "state": state,
                        "reported": True, "execution_terminal": True, **admission, **_report_times(report),
                        "admin_work_state": report.get("admin_work_state", "not_attested"),
                        "receipt_state": report.get("receipt_state", "not_requested"),
                        "receipt_retained": report.get("receipt_state") == "receipt_valid",
                        "findings_reason": report.get("findings_reason"), "findings_state": report.get("findings_state"),
                        "delivery_attempted": True, "delivery_confirmed": True,
                        "exit_code": report.get("exit_code"),
                        **_provenance(root, ref, at)}
            report = (read_retirement(path, ref, at)[0] if folder == "retired-report-archives" else
                _validate_report(json.loads(path.read_text(encoding="utf-8")), ref, at))
            return {"issue": ref, "at": at, "state": report["status"],
                    "execution_terminal": True, **admission, **_report_times(report),
                    **({"delivery_retired": True} if folder == "retired-report-archives" else {}),
                    **({"report_scope": "local", "findings": report.get("findings")}
                       if folder == "local-reports" else {}),
                    "admin_work_state": report.get("admin_work_state", "not_attested"),
                    "receipt_state": report.get("receipt_state", "not_requested"),
                    "receipt_retained": report.get("receipt_state") == "receipt_valid",
                    "findings_reason": report.get("findings_reason"), "findings_state": report.get("findings_state"),
                    "delivery_attempted": report.get("delivery_attempted", False), "delivery_confirmed": False,
                    "exit_code": report.get("exit_code"), **_provenance(root, ref, at)}
    from .native_wait import for_dispatch as native_wait_projection
    from .quota_resume import record_for as resume_record, execution_projection
    resumed = resume_record(ref, at, root)
    if resumed is not None and resumed["phase"]!="suspended":
        state={"queued":"quota_resume_queued","preflight":"quota_resume_preflight",
               "retryable":"quota_resume_preflight_failed"}.get(resumed["phase"],"quota_resume_uncertain")
        return {"issue":ref,"at":at,"state":state,**execution_projection(resumed),
                "execution_terminal":False, **admission, **_provenance(root,ref,at),
                **(native_wait_projection(root,ref,at,resumed["generation"]) if resumed.get("generation") else {})}
    from .quota_suspension import record_for as suspended_record
    suspended = suspended_record(ref, at, root)
    if suspended is not None:
        return {"issue": ref, "at": at, "state": "external_waiting" if suspended["reason"]=="external_receipt" else "quota_suspended",
                "exit_code": 0 if suspended["reason"]=="external_receipt" else 1, "segment_terminal": True, "execution_terminal": False,
                "suspended_at": suspended["suspended_at"], "reason": suspended["reason"],
                **(execution_projection(resumed) if resumed is not None else {}),
                **admission, **_provenance(root, ref, at)}
    from .initial_await import read as initial_await_record
    intent=initial_await_record(root,ref,at)
    if intent is not None and intent["phase"]!="ordinary":
        return {"issue":ref,"at":at,"state":"quota_resume_uncertain","execution_terminal":False,**admission,**_provenance(root,ref,at),**native_wait_projection(root,ref,at)}
    from .continuation import record_for
    yielded = record_for(ref, at, root)
    if yielded is not None:
        return {"issue": ref, "at": at, "state": "yielded", "exit_code": 0,
                "segment_terminal": True, "execution_terminal": False,
                "task_id": yielded["task_id"], "continuation_at": yielded["next_at"],
                **({"wait_state": yielded.get("stopped") or ("operator_answered" if yielded.get("answer_digest") else "waiting_for_operator"),
                    "request_id": yielded["task_id"]} if yielded.get("kind") == "operator" else {}),
                **admission, **_provenance(root, ref, at)}
    result = {"issue": ref, "at": at, "state": "accepted", **admission,
              **_provenance(root, ref, at), **native_wait_projection(root,ref,at)}
    progress = read_progress(ref, at, state_dir=root) if _include_progress else None
    if progress is not None:
        result["progress"] = progress
    return result


def observe_summary(ref: str, at: str, *, state_dir: Path | None = None) -> dict:
    """Bounded projection of an exact invocation; never return its report."""
    if not isinstance(ref, str) or len(ref) > 220:
        raise ValueError("invalid_issue_ref")
    if not isinstance(at, str) or len(at) > 27:
        raise ValueError("invalid_timestamp")
    full = observe(ref, at, state_dir=state_dir, _include_progress=False)
    return {
        "schema": "agentops/observe-summary/v1",
        "issue": full["issue"],
        "at": full["at"],
        "state": full["state"],
        **{key: full[key] for key in ("resume_phase","execution_state","capacity_state","reservation_state","resume_diagnostic") if key in full},
        **{key: full[key] for key in (
            "delivery_attempted", "delivery_confirmed", "execution_terminal",
            "request_terminal", "segment_terminal", "reported", "delivery_retired",
        ) if type(full.get(key)) is bool},
    }


def _pending_request(root: Path, ref: str, at: str) -> dict:
    digest = hashlib.sha256((ref + "\n" + at).encode()).hexdigest()
    path = root / "requests" / (digest + ".json")
    if path.is_symlink():
        raise ValueError("unsafe request path")
    if not path.exists():
        return {"issue": ref, "at": at, "state": "unknown"}
    request = json.loads(path.read_text(encoding="utf-8"))
    if request.get("issue") != ref or request.get("at") != at:
        raise ValueError("invalid request journal")
    state = request.get("state", "requested")
    if state not in (*DEFERRED, "requested", "launch_unconfirmed", "provisioning",
                     "preacceptance_failed", "released"):
        raise ValueError("invalid request state")
    pending_cleanup = state == "cancelled_unsettled"
    if pending_cleanup:
        state = "released"
    reason = request.get("submission_reason")
    return {"issue": ref, "at": at, "state": state,
            **({"reason": reason} if reason in REASONS else {}),
            **({"coordination_release_pending": True} if pending_cleanup else {}),
            **({"failure_code": request.get("failure_code"), "request_terminal": True}
               if state == "preacceptance_failed" else {}),
            **({"request_terminal": True} if state == "released" else {}),
            **_provenance(root, ref, at)}


def _provenance(root: Path, ref: str, at: str) -> dict:
    digest = hashlib.sha256((ref + "\n" + at).encode()).hexdigest()
    path = root / "requests" / (digest + ".json")
    if path.is_symlink() or not path.is_file():
        return {}
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("issue") != ref or record.get("at") != at:
        return {}
    fields = {key: record[key] for key in ("source", "trigger", "submitted_at", "submission_trace_id", "schedule_trace_id")
              if isinstance(record.get(key), str)}
    if record.get("execution_mode") == "automatic":
        fields["execution_mode"] = "automatic"
    if record.get("coordination_mode") == "node-local":
        fields["admission_owner"] = "node"
    return fields


def _report_times(record: dict) -> dict:
    return {key: record[key] for key in ("execution_started_at", "terminal_recorded_at", "delivered_at")
            if isinstance(record.get(key), str)}
