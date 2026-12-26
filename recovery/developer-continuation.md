# Offline developer recovery

Build group-developer-continuation.py with the Box offline release tool.
Within a provider-verified consistent snapshot, bind opaque SHA-256 session IDs to reviewed
content digests. Measure isolated binary streams and compare exact coverage
before using the session digest alongside independently verified Git and
SQLite manifests. Require identical normalized task states and explicit
pending-only restart selections after recovery. A successful comparison
does not schedule tasks, acquire leases or validate a live machine.

## Architecture and acceptance for #1262

Remote transports authorized operations and reports the observed result.
It does not decide application consistency, inspect private provider models,
grant ownership or serialize unrelated publications. Each application owns
its receipts, publication, rollback, recovery and resource transactions.
A shared lock, reservation, lease or equivalent global approval is obsolete.
Keep authentication, authorization, capacity limits, resource identity,
consistent capture, service recovery and media integrity checks.

* A provider schema change behind the same interface needs no Remote change.
  Transport success alone cannot certify capture. Poll by the returned
  identity. If correlation is lost, report unknown without resubmitting.
* Cut over dispatch on install, upgrade and requested same-SHA reinstall.
  Discard pending requests and dispatch history. Rollback must not resurrect
  them. A deliberate authorized resend after the cut is new. Test immediate
  dispatch without tombstones, independent inventory or manual reconciliation.
* Exercise independent publications concurrently and interrupt publication
  and rollback. Check native receipts and keep unrelated resources available.
  Exercise manual and scheduled backup, reject incomplete or changing evidence,
  and verify restoration and destination checks. An unsupported provider is a
  rollout blocker, never permission to certify an inconsistent backup.

These criteria supersede contrary legacy descriptions. They specify the
target architecture, not an assertion of rollout readiness.

The session comparison above applies only to retained developer artifacts.
It cannot establish dispatch continuity or authorize replay. If a consistent
session snapshot is unavailable, report the capture failure.

## New dispatch after a cut

For a clean cut, exclude the old issue dispatch directory and pending
scheduler inputs from the restored installation. Stop old workers and
producers first. Send no previous request to the destination. Run as the
installation owner on an empty private staging directory before activation.

    agent recover-dispatch initialize /staged/dispatch

This writes one UTC time boundary and no per-request history. It requires
neither an inventory nor manual reconciliation. A frozen request time at or
before the boundary is discarded. A new authorized submission for the same
issue uses its new timestamp and normal trust, capacity and admission checks.
Do not restore old queue files, delayed messages, schedules or job receipts
into the new destination. Preserve enrollment, configuration and application
security independently. A clock alone cannot identify a future-dated message
from an old producer. Isolate the old inputs at cutover.

The command refuses an installed or populated destination. It never erases a
live installation or certifies that an external effect has been undone.

## Legacy offline recovery of retained dispatch state

### AgentOps issue inventory v1

Keep the source and restored staging directory offline, with writers,
schedulers, workers and imports stopped. Never start a restored service
directly from backup. Use absolute paths and private owner directories.
Run the installed provider against the surviving producer after the last
possible submission, independently of the earlier backup.

    agent recover-dispatch capture /verified/producer/dispatch /private/archive/issue-inventory

Capture writes a new opaque, private artifact. Retain its SHA-256 separately
in the authenticated recovery record. Confirm coverage against independent
submission history, including later requests, other nodes and continuations.
A matching digest proves byte identity only. This command inventories
accepted issues, requests, local reports, outbox, releases, prior recovery
records, initial waits, quota journals and continuation identities. It cannot discover
requests missing from all those sources or attest to producer freshness.
No authoritative independent inventory is provisioned by this repository.

Before enabling any service on the staged target, import the verified
inventory, using the separately retained digest.

    agent recover-dispatch restore /staged/dispatch /private/archive/issue-inventory --expected-sha256 "$VERIFIED_DIGEST"

For automation, require exit zero, a single JSON object with format
`agentops-issue-inventory-v1`, matching sha256 and identities, and status
`inventory_captured` or `replay_suppressed` for the respective operation.
Restore must return automatic_resume false. unknown_reports counts missing
producer outcomes. Neither result grants permission to activate, establishes
a complete backup or proves external effect success. Box can carry the
artifact and validate these fields without reading the dispatch model.
The broader developer group still needs its existing offline controls.

A mismatch, interruption or unverified result leaves the target offline.
Visible identities can already be suppressed on failure. Repeat the full
import with verified evidence before proceeding. Keep the directory offline
if completeness cannot be established. The normal submit, worker, quota,
continuation and stale recovery paths enforce the imported non-replay records.
Only separately authorized new identities can run after recovery checks.

### Investigating a single identity

For a specific frozen issue and timestamp, check the producer report again
or add non-replay evidence for an independently discovered request.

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
