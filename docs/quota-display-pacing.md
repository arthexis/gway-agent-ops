# Quota display and linear expected usage

`agent status --json` and the AgentOps MCP status retain the two `budget` keys, `five_hour` and `weekly`. A fresh, same-account authoritative live quota projection includes explicit `quota.plan` and `quota.applicable_windows`: Plus uses both windows; Pro/ProLite has only weekly and the short budget has `applicable: false`, `available: false`, null values. Missing or legacy session evidence is unknown, not proof of non-applicability.

The existing verified live quota reader publishes a private account-bound projection in per-user tmpfs. The display can read it without starting Codex. An unavailable, expired, stale (over 15 minutes), invalid or wrong-account projection is not used; the existing informational session fallback remains separate. `agent quota-diagnostic --json` can perform an explicit fresh read. The projection never authorizes admission, pickup, resume or spending.

`budget_pacing` is informational, also returned by the live quota diagnostic. For each applicable observed window, `actual_used_percent = 100 - remaining_percent` and `linear_expected_used_percent = 100 * (duration - (resets_at - observed_at)) / duration`, where duration is 300 or 10080 minutes. Both refer to the **same observation timestamp**, not a prediction or actual future quota. Missing/invalid, expired, stale, future or non-applicable windows have null pacing. Example: a weekly window with 84 hours until its observed reset, and 75% remaining, has actual used 25% and LE 50%. Neither number changes scheduling or establishes replenishment.

## Optional 001 display producer (#252)

The installer stages gway-agent-ops-quota-display.timer and its service
without activation. Coordinate any later rollout with Box. Use the existing
owner account on gway-001 only. Verify that the user manager supports the
read-only mount namespace and cgroup limits, /run/user/UID is private tmpfs,
and the approved runtime can read the active account without modifying it.
Before activation verify the existing owner-private regular lock files:

- ~/.local/state/maintenance.lock (no maintenance.uncertain alongside it)
- ~/.local/share/gway-agent-ops/.deploy.lock
- ~/.local/share/gway-agent-ops/dispatch/quota-probe.lock

The producer takes shared nonblocking locks through RPC and cleanup. The
AgentOps owner backup boundary takes the probe lock exclusively. Confirm
cooperating backup coverage before enabling. Missing locks defer the read.
No backup authority, reservation, work claim or mailbox is created.

After separate authorization reload the user manager and enable only
gway-agent-ops-quota-display.timer. Check the next two observations in
agent status --json with pickup disabled. Stop and disable that timer and
stop its service before rollback. No change to scheduler, pickup or LCD
configuration is required. A separate unit isolates the app server from
persistent writes and the scheduler's execution deadline. Output is discarded,
bytecode disabled and scratch removed by systemd. No persistent timer stamp.
Check host journal policy for system manager lifecycle messages.

Every two minutes check freshness. A valid live publication from any caller
defers refresh until age ten minutes. Keep the fifteen-minute expiry and
original observed_at even on failure. Recheck after 2, 4, then at most 8
minutes per account. The private tmpfs reader lock holds only account digest,
monotonic attempt time and retry count. Foreground reads take priority. The
timer skips in-flight reads and concurrent timers. A later foreground caller
still performs its required live RPC without waiting or trusting display data.
Skip if available RAM is below 512 MiB or one-minute load reaches 80% of
the CPU count. No thread, inference, login, session scan or retry loop.
If the protected runtime needs credential renewal, use the existing owner
procedure. Never make the Codex home writable for this timer.
