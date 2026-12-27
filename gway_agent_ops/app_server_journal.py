"""Private evidence for admitted managed App Server dispatches.

A journal is not a dispatch, authorization, terminal report or retry token.
Every transition is atomic and fsynced. A missing process alone cannot
establish completion. Recovery uses the local task and exact turn evidence.
"""
from pathlib import Path
import re

from . import background, continuation
from .app_server_transport import Unconfirmed
from .app_server_events import ERROR_CODES
from .dispatch import DEFAULT_STATE, ISSUE, _private_directory, timestamp
from .reporting import _key

HEX = re.compile(r"[0-9a-f]{64}\Z")
STAGES = ("prepared", "launch_pending", "acknowledged", "terminal_observed", "process_reaped")
TERMINAL = ("completed", "failed", "interrupted")


def _uuid(value):
    return type(value) is str and continuation.THREAD.fullmatch(value) is not None


def _hex(value):
    return type(value) is str and HEX.fullmatch(value) is not None


class Journal:
    """Single admitted writer, with an exclusive private transition lock."""

    def __init__(self, ref, at, *, root=None):
        if type(ref) is not str or not ISSUE.fullmatch(ref):
            raise Unconfirmed("app_server_journal_identity")
        self._binding = None
        self.ref = ref
        self.at = timestamp(at)
        self.folder = Path(root or DEFAULT_STATE) / "app-server"
        self.path = self.folder / (_key(ref, self.at) + ".json")
        self.lock = self.folder / (_key(ref, self.at) + ".lock")

    def create(self, *, workspace, codex_home, policy, account, prior=None):
        """Called after normal admission, before starting a server."""
        if not _hex(policy) or not _hex(account) or (prior is not None and not _uuid(prior)):
            raise Unconfirmed("app_server_journal_binding")
        try:
            _private_directory(self.folder)
            with background._lock(self.lock):
                if self.path.exists() or self.path.is_symlink():
                    raise Unconfirmed("app_server_journal_exists")
                record = {
                    "schema": 1, "issue": self.ref, "at": self.at,
                    "workspace": str(Path(workspace).resolve(strict=True)),
                    "codex_home": str(Path(codex_home).resolve(strict=True)),
                    "policy": policy, "account": account, "prior_thread_id": prior,
                    "phase": "prepared", "updated_at": timestamp(),
                }
                background._atomic(self.path, record)
                self._binding = {key: record[key] for key in (
                    'account', 'policy', 'workspace', 'codex_home', 'prior_thread_id')}
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise Unconfirmed("app_server_journal_unavailable") from None
        return self

    def read(self):
        """Private evidence only; do not publish raw binding fields."""
        try:
            if not self.folder.is_dir() or self.folder.is_symlink():
                raise ValueError("missing_journal_directory")
            _private_directory(self.folder)
            row = background._read(self.path)
            if (type(row) is not dict or row.get("schema") != 1
                    or row.get("issue") != self.ref or row.get("at") != self.at
                    or row.get("phase") not in STAGES
                    or not _hex(row.get("policy")) or not _hex(row.get("account"))):
                raise ValueError("invalid_journal")
            if self._binding and any(row.get(k) != v for k, v in self._binding.items()):
                raise ValueError('changed_journal_binding')
            stage = STAGES.index(row["phase"])
            if stage >= 1 and not _uuid(row.get("thread_id")):
                raise ValueError("invalid_thread")
            if stage >= 2 and not _uuid(row.get("turn_id")):
                raise ValueError("invalid_turn")
            if stage >= 3 and (row.get("terminal_status") not in TERMINAL
                    or (row.get("error_code") is not None and row["error_code"] not in ERROR_CODES)):
                raise ValueError("invalid_terminal")
            interrupt = row.get("interrupt")
            if interrupt is not None and (stage < 2 or interrupt not in ("requested", "sent", "acknowledged")):
                raise ValueError("invalid_interrupt_state")
            return row
        except (OSError, ValueError, TypeError, KeyError):
            raise Unconfirmed("app_server_journal_unavailable") from None

    def transition(self, phase, *, thread_id=None, turn_id=None, status=None, error_code=None):
        """Advance one phase, refusing duplicates, jumps or mismatched identity."""
        try:
            with background._lock(self.lock):
                row = self.read()
                if phase not in STAGES or STAGES.index(phase) != STAGES.index(row["phase"]) + 1:
                    raise Unconfirmed("app_server_journal_transition")
                if phase == "launch_pending":
                    if not _uuid(thread_id) or (row["prior_thread_id"] and thread_id != row["prior_thread_id"]):
                        raise Unconfirmed("app_server_journal_thread")
                    row["thread_id"] = thread_id
                elif phase == "acknowledged":
                    if thread_id != row["thread_id"] or not _uuid(turn_id):
                        raise Unconfirmed("app_server_journal_turn")
                    row["turn_id"] = turn_id
                elif phase == "terminal_observed":
                    if (thread_id != row["thread_id"] or turn_id != row["turn_id"]
                            or status not in TERMINAL
                            or (error_code is not None and error_code not in ERROR_CODES)):
                        raise Unconfirmed("app_server_journal_terminal")
                    row.update(terminal_status=status, error_code=error_code)
                elif phase == "process_reaped":
                    if any(value is not None for value in (thread_id, turn_id, status, error_code)):
                        raise Unconfirmed("app_server_journal_transition")
                row.update(phase=phase, updated_at=timestamp())
                background._atomic(self.path, row)
        except (OSError, ValueError, TypeError, KeyError):
            raise Unconfirmed("app_server_journal_unavailable") from None

    def request_interrupt(self):
        """Same-owner local control only; enqueue against an acknowledged dispatch.

        No process signalling, no new connection and no authorization to resume.
        The live worker is the only consumer; a dead worker cannot send the RPC.
        """
        self.read()  # never create a directory/lock for an unknown dispatch
        with background._lock(self.lock):
            row = self.read()
            if row["phase"] != "acknowledged":
                return {"state": "turn_not_interruptible", "release_authorized": False}
            if row.get("interrupt") is None:
                row.update(interrupt="requested", updated_at=timestamp())
                background._atomic(self.path, row)
            return {"state": "interrupt_" + row["interrupt"], "release_authorized": False}

    def claim_interrupt(self, thread_id, turn_id):
        """Write the single-send intent before the original pipe is used."""
        with background._lock(self.lock):
            row = self.read()
            if (row["phase"] != "acknowledged" or row["thread_id"] != thread_id
                    or row["turn_id"] != turn_id):
                raise Unconfirmed("app_server_interrupt_identity")
            if row.get("interrupt") != "requested":
                return False
            row.update(interrupt="sent", updated_at=timestamp())
            background._atomic(self.path, row)
            return True

    def acknowledge_interrupt(self, thread_id, turn_id):
        with background._lock(self.lock):
            row = self.read()
            if (row["phase"] != "acknowledged" or row["thread_id"] != thread_id
                    or row["turn_id"] != turn_id or row.get("interrupt") != "sent"):
                raise Unconfirmed("app_server_interrupt_identity")
            row.update(interrupt="acknowledged", updated_at=timestamp())
            background._atomic(self.path, row)

    def classify(self):
        """Read-only projection of validated durable execution evidence."""
        from .quota_outcome import classify_record
        return classify_record(self.read())

    def confirm(self, returncode):
        """Only a reaped, matching terminal result may enter existing reporting."""
        row = self.read()
        if (row["phase"] != "process_reaped" or type(returncode) is not int
                or returncode != (0 if row.get("terminal_status") == "completed" else 1)):
            raise Unconfirmed("app_server_journal_outcome_unconfirmed")
        return row
