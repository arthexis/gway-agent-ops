"""Read observed Codex quota snapshots without invoking Codex or guessing values."""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .contracts import budget_window, unavailable_budget


def _sessions(root):
    if root is not None:
        return Path(root)
    from .runtime import runtime_context
    try:
        return Path(runtime_context()["codex_home"]) / "sessions"
    except (OSError, ValueError):
        # Legacy status remains informational when no adopted runtime exists.
        return Path.home() / ".codex" / "sessions"


def _account(root):
    from .adaptive_budget import context_id
    try:
        return context_id(runtime=lambda: {"codex_home": root.parent})
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def _scan_file(path, account=None):
    latest = {}
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                # A valid JSON token_count value must contain that literal
                # or a Unicode escape (the token uses only ASCII letters
                # and an underscore). Escaped candidates still go through
                # the full parser; no quota freshness or ordering changes.
                if "token_count" not in line and "\\u" not in line:
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(event, dict) or event.get("type") != "event_msg":
                    continue
                payload = event.get("payload")
                if not isinstance(payload, dict) or payload.get("type") != "token_count":
                    continue
                # Recent Codex sessions record limits beside 'info'; older
                # sessions stored them inside 'info'. Prefer the direct format.
                limits = payload.get("rate_limits")
                if not isinstance(limits, dict):
                    info = payload.get("info")
                    limits = info.get("rate_limits") if isinstance(info, dict) else None
                if not isinstance(limits, dict):
                    continue
                timestamp = event.get("timestamp")
                try:
                    observed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                    if observed.tzinfo is None:
                        continue
                except (AttributeError, ValueError):
                    continue
                if limits.get("limit_id", limits.get("limitId", "codex")) != "codex":
                    continue
                aid = limits.get("account_id", limits.get("accountId", payload.get("account_id")))
                if aid is not None:
                    if (not isinstance(aid, str) or not aid or len(aid) > 256 or
                            hashlib.sha256(("gway-agentops-quota-account-v1:" + aid).encode()).hexdigest() != account):
                        continue
                elif account is not None:
                    continue
                snapshot = {}
                for key in ("primary", "secondary"):
                    window = limits.get(key)
                    if not isinstance(window, dict):
                        continue
                    used = window.get("used_percent")
                    minutes = window.get("window_minutes")
                    if (type(used) not in (int, float) or not 0 <= used <= 100
                            or type(minutes) not in (int, float)
                            or minutes not in (300, 10080)):
                        continue
                    name = "five_hour" if minutes == 300 else "weekly"
                    if name in snapshot:
                        snapshot = {}
                        break
                    reset = window.get("resets_at")
                    try:
                        reset_at = datetime.fromtimestamp(reset, timezone.utc).isoformat().replace("+00:00", "Z") if type(reset) in (int, float) else None
                    except (OverflowError, ValueError, OSError):
                        reset_at = None
                    snapshot[name] = (observed, 100 - used, reset_at)
                if snapshot and (not latest or observed > next(iter(latest.values()))[0]):
                    latest = snapshot
    except (OSError, UnicodeError):
        # Preserve any observations already read, but never index a partial scan.
        return latest, False
    return latest, True


def _read_budgets(root, index=None, account=None):
    result = {"five_hour": unavailable_budget(), "weekly": unavailable_budget()}
    if not root.is_dir():
        return result
    try:
        files = sorted(root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:20]
    except OSError:
        return result
    latest = {}

    def scan(path):
        return _scan_file(path, account)

    for path in files:
        try:
            if not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
                continue
            observations = index.observe(path, scan) if index else scan(path)[0]
            if observations and (not latest or next(iter(observations.values()))[0] > next(iter(latest.values()))[0]):
                latest = observations
        except (OSError, UnicodeError):
            continue
    if account != _account(root):
        return result
    now = datetime.now(timezone.utc)
    for name, (observed, remaining, reset) in latest.items():
        # Do not present old session observations as current quota.
        if 0 <= (now - observed).total_seconds() <= 3600:
            result[name] = budget_window(
                remaining_percent=remaining, resets_at=reset,
                source="codex_session_rate_limits",
                observed_at=observed.isoformat().replace("+00:00", "Z"))
    return result


def read_budgets(root=None):
    """Uncached informational snapshot from one event only."""
    root = _sessions(root)
    return _read_budgets(root, account=_account(root))


def read_display_budgets(root=None, *, cache_dir=None):
    """MCP informational projection only; cache failure falls back to source."""
    from .codex_quota_index import QuotaIndex
    use_live = root is None and cache_dir is None
    root = _sessions(root)
    if use_live:
        from .quota_display import read
        observed = read(_account(root))
        if observed is not None:
            return observed
    cache_dir = Path(cache_dir) if cache_dir is not None else Path.home() / ".cache" / "gway-agent-ops-quota"
    try:
        account = _account(root)
        with QuotaIndex(root, cache_dir, account) as index:
            return _read_budgets(root, index, account)
    except (OSError, ValueError, TypeError):
        return _read_budgets(root, account=_account(root))
