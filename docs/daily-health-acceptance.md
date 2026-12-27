# Daily health acceptance (#114)

The existing scheduler checks the local calendar at 05:00 America/Monterrey.
Creation remains paused. Only an active due schedule reaches the busy check
and transactional claim. A busy minute can defer within the existing
30-minute window. Reopening the ledger cannot replay the same local date.
An existing stopped-worker reconciliation may mark an old claim failed.
The scheduler does not restore or launch historical dispatch.

Scheduled MCP checks are report-only. The daily caller supplies no repair
runner. It consumes the existing bounded read, execute and signed route
projections without waiting for a retry or writing a recovery episode.
An unavailable anonymous check or unverified route coverage makes the audit
incomplete. Optional provider failures are reported independently.
A synthetic healthy read and execute pair never verifies a cloud client.

The isolated recovery protocol requires fresh read and execution samples
before reporting restoration. Rollback and stale success cannot clear
an unresolved episode. No timer, permission or deployment change here.

## Field evidence still required

After separate authorization, record a real scheduled slot, its local date,
next due time, terminal status and sanitized provider and route outcomes.
Verify independent route signatures and actual cloud catalog and execution
reachability. Any recovery activation requires separate security review,
controlled fault and rollback tests, fresh independent observations and
explicit approval. Never interrupt production to create a failure.
