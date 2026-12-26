# Offline developer recovery

Build group-developer-continuation.py with the Box offline release tool.
Under a held owner reservation, bind opaque SHA-256 session IDs to reviewed
content digests. Measure isolated binary streams and compare exact coverage
before using the session digest alongside independently verified Git and
SQLite manifests. Require identical normalized task states and explicit
pending-only restart selections after recovery. A successful comparison
does not schedule tasks, acquire leases or validate a live machine.

## Restoring issue dispatch offline

Keep schedulers, workers and automatic imports stopped on the isolated target.
Inventory frozen issue references and UTC timestamps from the surviving
producer and the independently retained submission history, including requests
newer than the backup. Include each continuation identity. For each affected
identity run the following as the installation owner before enabling dispatch.

    python -m gway_agent_ops.restore_issue /absolute/target/dispatch 'owner/repo#123' 2026-01-01T00:00:00Z --producer /absolute/verified/source/dispatch

The optional source must be a trusted, separately retained, private, offline
producer directory. Omit it when unavailable. Directory ownership alone cannot
prove provenance or freshness. The command records permanent non-replay for
that identity even if the target has neither request nor unit history. It
reads matching local reports and outbox records, never transports results or
writes a synthetic completion. Repeating the command reads evidence again.
Producer status describes the issue report only. It does not settle every
external write. Conflicts, invalid reports and missing evidence return unknown.

For unknown effects inspect the destination's own audit log for the exact
operation, payload, target and result. Retain that evidence and reconcile any
partial changes with the destination owner. Do not resubmit the original
identity or clear its record. Any new work requires separate authorization.
Retain original claims, receipts and workspace protections until reconciled.

Reapply this step after every restore, including migration to another node.
If the independent inventory is incomplete, leave the affected dispatch
installation offline. A wholly rolled-back directory cannot detect its own
rollback. This is an explicit recovery procedure, not an automatic restore
hook. Other applications need no coordination with this procedure.
