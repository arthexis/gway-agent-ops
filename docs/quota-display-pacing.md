# Quota display and linear expected usage

`agent status --json` and the AgentOps MCP status retain the two `budget` keys, `five_hour` and `weekly`. A fresh, same-account authoritative live quota projection includes explicit `quota.plan` and `quota.applicable_windows`: Plus uses both windows; Pro/ProLite has only weekly and the short budget has `applicable: false`, `available: false`, null values. Missing or legacy session evidence is unknown, not proof of non-applicability.

The existing verified live quota reader publishes a private account-bound projection in per-user tmpfs. The display can read it without starting Codex. An unavailable, expired, stale (over 15 minutes), invalid or wrong-account projection is not used; the existing informational session fallback remains separate. `agent quota-diagnostic --json` can perform an explicit fresh read. The projection never authorizes admission, pickup, resume or spending.

`budget_pacing` is informational, also returned by the live quota diagnostic. For each applicable observed window, `actual_used_percent = 100 - remaining_percent` and `linear_expected_used_percent = 100 * (duration - (resets_at - observed_at)) / duration`, where duration is 300 or 10080 minutes. Both refer to the **same observation timestamp**, not a prediction or actual future quota. Missing/invalid, expired, stale, future or non-applicable windows have null pacing. Example: a weekly window with 84 hours until its observed reset, and 75% remaining, has actual used 25% and LE 50%. Neither number changes scheduling or establishes replenishment.

## Optional 001 display producer (#252)

The installer stages gway-agent-ops-quota-display.timer and its service
without activation. Use the existing
owner account on gway-001 only. Verify that the user manager supports the
read-only mount namespace and cgroup limits, /run/user/UID is private tmpfs,
and the approved runtime can read the active account without modifying it.
Before activation verify the existing owner-private regular lock files:

- ~/.local/share/gway-agent-ops/.deploy.lock
- ~/.local/share/gway-agent-ops/dispatch/quota-probe.lock

The producer holds both shared nonblocking locks in that order through RPC
and cleanup. Missing, unsafe or busy files defer the read. Remote publication
and Box markers have no authority over this sandboxed, read-only projection.

### Blocked until owner authorization and sandbox verification

CI parses the installed units with systemd-analyze --user verify and tests
account matching with synthetic auth. Only a real smoke test can confirm
kernel namespace policy, delegated cgroups and the installed Codex runtime.
Keep the timer disabled until all checks pass on 001.

1. In the approved idle window verify deployment SHA, user unit contents,
   hostname, owner UID, existing locks, volatile journal policy and no backup.
   Confirm the user manager supports PrivateUsers=yes and unprivileged user
   namespaces. See [systemd sandboxing](https://man7.org/linux/man-pages/man5/systemd.exec.5.html#SANDBOXING).
   Reload the user manager after authorized installation. Check the installed
   pair with systemd-analyze --user verify. Never disable sandbox protections.
2. With pickup disabled and no other quota readers, record only plan,
   applicable windows and observed_at from agent status --json. Wait until
   the projection is absent or ten minutes old. Do not delete it or run
   quota-diagnostic, which would mask a broken producer.
3. As the installation owner start gway-agent-ops-quota-display.service
   once via systemctl --user. Verify ConditionResult, Result and
   ExecMainStatus. Inspect effective CPU, memory and task limits. A zero
   exit can mean deferral. Require a new live observed_at within this run,
   coherent plan/windows and pacing on status, and no scratch directory
   after exit. The child uses temporary HOME and CODEX_HOME. Codex 0.179
   exited with EROFS during initialize with a read-only CODEX_HOME. Only
   auth.json and config.toml from the canonical adopted home are mounted
   into scratch. Both must be the original inodes on read-only mounts.
   No credentials are copied. Seed overrides are unsupported for this unit.
   Publication requires the RPC account to match the
   original auth partition before and after the read. Do not print auth,
   the cache, environment, lock contents or raw RPC.
4. Repeat once while fresh. Require unchanged observed_at. If any step
   fails keep the timer off and investigate sandbox or identity compatibility.
   Record only sanitized results. Do not change pickup or manually turn
   deployment or backup locks into test locks.

After separate authorization enable only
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
procedure. Never make the adopted Codex home writable for this timer.

### Distinguish a display refresh from a clean process exit

For the optional, already approved owner service only, the latest outcome
is recorded in `$XDG_RUNTIME_DIR/gway-agentops-quota-refresh.json` in the
same verified private tmpfs used for the display. A single mode-0600 file
is replaced atomically. No environment, identity, path, exception text,
quota values, RPC payload, account digest or credentials are included.
No history or persistent fallback is created. This is operational telemetry,
never admission authority or a substitute for a fresh display timestamp.

For one coordinated acceptance invocation, bracket the start with the
owner's monotonic clock and require the receipt's started_ns and finished_ns
to fall inside that interval. Ignore old or missing records. Do not poll
the RPC or clear cache, lock, retry or maintenance state. The fixed stage
identifies the reader slot, protected runtime or sandbox, account, due
check, AgentOps lock, pressure, RPC stage or publication.

* 0 can mean published, fresh, pressure, backoff or intentional deferral
  for a busy AgentOps lock. A deferred invocation never proves a
  successful refresh. Require published and a matching new live observed_at
  when due, then fresh with that observation unchanged on the second check.
* 75 means a failed prerequisite, changed account, failed RPC or unconfirmed
  publication. Use stage and reason only. Preserve all guards and backoff.
* 74 means the volatile outcome itself could not be recorded. Do not use a
  prior receipt. Check runtime and mount isolation before any new invocation.

A unit unloaded after completion can lose its transient systemd properties.
For acceptance, retain the user manager's unit reference during the test
and verify actual execution, sandbox, cleanup and normal status separately.
Do not treat a successful systemd job or an unloaded unit's default fields
as proof. Keep the timer disabled if live verification is incomplete.


### Optional owner identity for the display reader only

Default mode is adopted. A bare CODEX_HOME in the manager environment does
not select an account. The service uses its original adopted bindings unless
GWAY_AGENT_QUOTA_IDENTITY=owner is explicitly set. In owner mode require an
absolute canonical CODEX_HOME below the verified user's home. The directory
must be private, with owned non-symlink parents protected from other writers.
The account partition must match the existing AgentOps partition. A missing
variable, invalid mode, mismatched account or conflicting mount defers without
fallback. Check reader_identity or sandbox in the private diagnostic receipt.

After approval, with the timer stopped and no competing maintenance, use the
installation owner's explicitly authorized CODEX_HOME from their environment.
Do not source shell files or import a login environment into systemd. Run
`~/.local/share/gway-agent-ops/current/bin/python -IB -m gway_agent_ops.quota_owner --print-dropin`
and only on success install the rendered text in a new owner-only 0600
`~/.config/systemd/user/gway-agent-ops-quota-display.service.d/50-owner.conf`.
Reject other overrides. This captures the approved variable's value for
the service even if the user manager lacks the interactive environment.
Re-render on a path change. Verify the effective pair, reload the user
manager and repeat the authorized smoke procedure above before activation.
To revert, stop the display timer and service, remove only that drop-in,
reload and confirm the original bindings.

The selected authentication file is mounted read-only into fresh tmpfs.
The configuration stays bound to the adopted file. No copy or global
environment change. The child sees scratch as HOME and CODEX_HOME. The
application verifies the bound identity against the original account and
retains the original RPC and publication checks. Workers, manual diagnostics,
pickup, scheduling and admission keep their original authentication.

## Optional working-hours linear estimate (WLE)

The CLI and MCP status and quota diagnostic add
`working_linear_expected_used_percent` to each existing pacing row.
The account owner may configure `~/.config/gway-agent-ops/working-hours.json`
using this example (no schedule is installed by default).

```json
{"timezone":"America/Monterrey","windows":["08:00-23:00"]}
```

Use local 24-hour HH:MM ranges every day, inclusive start and exclusive
end. Multiple ranges form a union. An earlier end crosses midnight.
Equal endpoints are invalid. For 14 or 16 hours change the end to 22:00
or the start to 07:00 respectively. Time outside the union is unavailable.

WLE divides scheduled seconds from reset minus the window duration through
the verified observation by all scheduled seconds through reset. A weekly
reset at 08:00 followed by observation at 10:00 yields 2/105 = 1.90% WLE
and 2/168 = 1.19% LE. Skipped DST minutes contribute nothing and repeated
minutes count twice. Partial days count only inside the window. WLE reaches
100% at the scheduled end and stays flat outside working hours. Expired
observations require fresh evidence after reset. Missing or invalid config,
zero working seconds, inapplicable windows, stale evidence and session
fallback return null. Overnight automation still consumes actual quota.
Neither benchmark affects remaining quota, reset time, admission or pickup.
