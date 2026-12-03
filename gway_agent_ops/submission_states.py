"""Private explicit queue states and allowlisted public reason codes."""

EXPLICIT = frozenset({("remote-api", "mcp-submit")})
DEFERRED = frozenset({"awaiting_grant", "awaiting_dispatch", "coordination_unavailable",
                      "cancelled_unsettled"})
REASONS = frozenset({"coordination_contention", "coordination_unavailable",
                     "coordination_identity_owned", "explicit_wait_expired", "explicit_cancelled",
                     "capacity_full", "legacy_executor_active", "repository_active",
                     "suspended_continuation", "maintenance", "on_hold", "budget_unknown",
                     "budget_stale", "budget_exhausted", "submission_preflight_unavailable",
                     "issue_no_longer_trusted", "workspace_changed"})
