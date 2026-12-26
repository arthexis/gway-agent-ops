"""Cancel only authenticated, never-launched queue entries at release cutover."""
import json
from .dispatch import _private_directory, preparation_gate, timestamp
from .background import _private_file
from .nonblocking import _bound_mailbox, _is_explicit, _request_files, _set_state
from .observation import observe
from .reporting import _key, _write
from .restore_issue import CUTOFF, predates_cut
from .submission_states import DEFERRED
from .unit_effect import sync


def _compact_restored(root, cutoff):
    """The durable cutoff supersedes exact legacy non-resume markers."""
    directory = root / "restored-issues"
    try:
        _private_directory(directory, create=False)
    except FileNotFoundError:
        return
    for path in directory.glob("*.json"):
        _private_file(path)
        data = json.loads(path.read_bytes())
        ref, at = data["issue"], data["at"]
        if (set(data) == {"issue", "at", "automatic_resume"}
                and data["automatic_resume"] is False and timestamp(at) == at
                and at <= cutoff and path.name == _key(ref.casefold(), at) + ".json"):
            path.unlink()
    sync(directory)


def cut_pending(root, *, home):
    """Called only by the installer, after build verification, before activation."""
    from .release_policy import require_idle
    from .scheduler import pending_schedules
    with pending_schedules(home) as discard, preparation_gate(root) as fd:
        require_idle(preparing_cut=True, state_dir=root, _gate_fd=fd)
        cutoff = timestamp()
        if predates_cut(root, cutoff):
            raise ValueError("dispatch clock did not advance")
        requests = root / "requests"
        pending = []
        for marker, record in _request_files(requests):
            if record.get("state") not in DEFERRED:
                continue
            ref, at = record["issue"], record["at"]
            if (not _is_explicit(record) or "launch_attempted_at" in record
                    or marker.name != _key(ref, at) + ".json"
                    or timestamp(at) != at or at > cutoff
                    or observe(ref, at, state_dir=root)["state"] not in (*DEFERRED, "released")):
                raise ValueError("ambiguous dispatch during upgrade")
            box = _bound_mailbox(root, record)
            pending.append((marker, record, box))

        # Even an older scheduler must see cancellation if interrupted here.
        for marker, record, _ in pending:
            _set_state(marker, record, "cancelled_unsettled", "explicit_cancelled")
        _write(root / CUTOFF, {"cutoff": cutoff})
        scheduled = discard(cutoff)
        for marker, record, box in pending:
            ref, at = record["issue"], record["at"]
            if record.get("coordination_mode") != "node-local":
                # A grant already received is returned with its exact token.
                # A still-pending exchange is settled on delivery by Mailbox.apply.
                state, claim = box.submission(ref, at, create=False, exact_ref=True)
                if state == "reserved":
                    box.terminal(ref, at, claim)
                elif state not in ("absent", "pending", "contended", "terminal", "released", "replayed"):
                    raise ValueError("unverified coordination identity")
            marker.unlink()
        sync(requests)
        _compact_restored(root, cutoff)
        return len(pending) + scheduled
