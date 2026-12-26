"""Cancel only authenticated, never-launched queue entries at release cutover."""
import json
from .dispatch import _private_directory, preparation_gate, timestamp
from .background import _private_file
from .nonblocking import _is_explicit, _request_files, _set_state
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
            pending.append((marker, record))

        # Even an older scheduler must see cancellation if interrupted here.
        for marker, record in pending:
            _set_state(marker, record, "cancelled_unsettled", "explicit_cancelled")
        _write(root / CUTOFF, {"cutoff": cutoff})
        scheduled = discard()
        # No terminal handoff or late grants for pre-cut requests. Preserve
        # account effects and checkout journals, which have separate owners.
        from .coordination import configured
        box = configured(root)
        if box is not None:
            with box.tx() as db:
                db.execute("DELETE FROM intent_contention WHERE identity IN (SELECT identity FROM intents)")
                db.execute("DELETE FROM intents")
        for marker, record in pending:
            marker.unlink()
        sync(requests)
        _compact_restored(root, cutoff)
        return len(pending) + scheduled
