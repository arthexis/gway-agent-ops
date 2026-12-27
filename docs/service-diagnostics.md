# Periodic AgentOps diagnostics

The packaged reconcile, scheduler and report units set
`GWAY_AGENT_SERVICE_DIAGNOSTICS=1`. They suppress raw streams and send a
nonblocking native datagram to journald on failure (3), partial error or
unresolved recovery (4), or processed schedule/pickup/report work (6).
Inspect with `journalctl --user SYSLOG_IDENTIFIER=gway-agent-ops`.
Filter AGENTOPS_COMMAND, AGENTOPS_COMPONENT and AGENTOPS_EVENT. AGENTOPS_COUNT counts scheduled
results, pickup submissions and reports sent. Use journal-provided UID,
unit and invocation metadata for correlation. No issue, account, prompt,
exception, model output or receipt is interpolated. Idle checks stay quiet.
An absent or full socket loses diagnostics only. Early process crashes
remain visible via systemd exit status. Interactive CLI JSON is unchanged.
Journal retention belongs to the host. No fallback file or service activation.

## Persistence boundaries

* The SQLite task ledger, actual approvals, schedules, pickup generation
  and progress, report outbox, delivery markers and current execution
  receipts serve local recovery. Repeated identical pickup deferrals,
  reconciled outcomes, scan positions, invalid registry flags and report
  cursor positions need no update. updated_at describes change, not polling.
  Successful registry refresh still renews its one-hour freshness.
  WAL, SQLite checkpoints and transaction durability are unchanged.
* App Server phase journal, interrupt acknowledgements, thread and turn
  bindings and worker result artifacts support exact execution recovery.
  Do not forward worker streams to timer diagnostics. Use existing local
  status and report lookup even after journal eviction. Completed records
  do not imply active work. No new dispatch history, admission check,
  Remote or Box dependency, migration or change to clean-cut installation.
* Quota display and diagnostic status remain private and volatile.
  Live quota decisions and continuation data stay application-local.
  Codex databases, session JSONL, archives and upstream logs are separate.
  No upstream log redirection is assumed or configured.
* Deployment checkpoint and rollback data and release retention remain
  separate from installer console diagnostics. The operator interaction
  shell helper is outside these timer paths. No cleanup of existing files.

## Isolated measurement

Run `python -m pytest -q tests/test_service_diagnostics.py`.
Ten unchanged single-candidate scans and busy deferrals use the prior SQL
as a control (20 row updates) and the current API (0). Ten retries after
a first failed delivery previously replaced the cursor once per pass.
The fixture counts ten cursor reads, ten outbox reads and zero file writes via _write before successful resume.
These are logical operations, not device bytes. Reads, lock acquisition
and GitHub retries still occur. No production measurement or inference.
