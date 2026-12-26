# Legacy Watchtower reservation mailbox

This is a compatibility inventory for existing deployments. The target
[dispatch and recovery contract](../recovery/developer-continuation.md)
retires global grants. Remaining grant paths below are migration work.
Do not introduce new callers or use the mailbox as backup authorization.

Replaces PR #131's GitHub coordination backend. No credential or GitHub
coordination write. AgentOps keeps local owner-private SQLite intent state;
Watchtower is the only global reservation authority and uses its existing
pinned relay to fetch/apply bounded data. See GWay Remote #786.

In the coordinated path, a local systemd launch or direct/audit acceptance
requires an exact acknowledged grant for the repository/issue/frozen UTC
identity. The separately enabled destination-owned MCP path is below.
For explicit MCP `submit`, the node first durably records the authenticated
execute entry point, its local node execution account, the issue, original
frozen timestamp, workspace, and provider trace when present. The existing
`schedule-tick` then reconciles that exact request without another submit.
The gateway does not currently delegate a distinct end-user principal to
AgentOps; the node account and trace are provenance, not a reconstructed
OAuth identity. Tokens and mailbox epochs are not returned by status/observe.

`awaiting_grant` indicates no grant; reason `coordination_contention`
indicates a Watchtower busy decision. `coordination_unavailable` reports
a local inability to verify the mailbox. `awaiting_dispatch` means the
grant is present (for coordinated requests) or the node owns admission; a
local gate or quota may still defer launch. These
states do not occupy a worker slot. Replays with the original issue and
timestamp report the existing state and keep the original provenance.
Existing mailbox-only rows do not grant permission to resume. Direct
operators still use the legacy explicit same-identity retry.

The native scheduler timer must already be enabled to make progress; this
change does not enable it or automatic GitHub pickup. A tick attempts at
most one launch from at most 32 queued/settling requests and rechecks
existing trust, maintenance, local repository/capacity and live quota. An
unstarted request's launch authorization expires after 24 hours. Cancelled
or expired work cannot start, but a late exact grant is reconciled to a
terminal receipt before Watchtower acknowledges release. This is not a
lease timeout and never releases an ambiguous or started worker. Once the
durable launch fence is written, an uncertain systemd result is not retried;
observe the original invocation and use existing operator reconciliation if
needed.

After definitive terminal evidence, the worker records a terminal intent
under the local gate; central release is later acknowledged through the
pinned transport. A crash/timeout or missing evidence retains the fence.
The owner can use coordination-reconcile for a settled or definitively
never-launched granted identity; this records a release intent, not an
assertion that Watchtower has acknowledged it. The existing verified
systemd recovery paths are preserved. No TTL or automatic expiration.

Root-owned /etc/gway-agent-ops/coordination.json has schema 1,
epoch (32 lowercase hex), members (exact enrolled nodes), and
general_pickup_accepted (false until separately accepted). Absence means
legacy compatibility only before cutover. Removing config with an existing
mailbox blocks admission. Enable only after all execution-capable nodes
have the new receiver/provider/CLI, workers and schedules reconciled, a
seeded central ledger and independent acceptance. Do not enable general
pickup in this PR.

A separately provisioned root-owned /etc/gway-agent-ops/coordination-canary.json
with a different epoch and false acceptance uses the fixed private
coordination-canary mailbox, never an actual dispatch path. This permits
two-node transport acceptance without Codex or production reservations.

## Identity-only migration
The validated mailbox transaction drops the legacy active_repo index and
preserves existing pending, reserved and terminal rows. The exact invocation
remains the primary key. Different invocation identities may coexist in the
mailbox even when the repository is identical. Local repository/workspace
admission locks are deliberately unchanged until independent invocation
workspaces are implemented and accepted. A legacy central coordinator can
still defer distinct identities, so coordinate rollout with Watchtower.

## Opt-in destination-owned admission for explicit MCP sends

The root-owned coordination configuration may set the optional boolean
`explicit_mcp_local_admission` on the selected destination. Omitted or false
preserves the existing grant flow. The setting applies only to the existing
authenticated AgentOps MCP `submit` entry point on that destination, not CLI,
Android's separate submission adapter, automatic pickup, scheduled work, or
continuation. There is no request argument that selects this policy.

In node-local mode the provider records the authorized `(issue, at)` and
returns `awaiting_dispatch` with `admission_owner: node`. The existing native
tick rechecks issue trust, maintenance, quota, local capacity and workspace
locks before recording a launch fence and starting a worker. It never creates
a Watchtower grant for this path. A local read of the old mailbox checks exact
identity ownership; any prior row or unavailable migration evidence fails
closed. Existing centrally owned requests continue on their original path.

Retry only against the same destination, issue and timestamp. A different
destination has independent receipts and is not an automatic failover path.
The worker still validates the local launch fence, policy, node, epoch,
workspace and exact identity. Cancel/expiry of a queued local request does not
release a central lease. Repository/workspace locks on the same node and
existing physical-resource controls are unchanged. The managed App Server backend still needs central claims for native external
receipts and quota resumption. While it is enabled, new sends use the existing
coordinated path; already-local queued sends remain fenced. No configuration change or production rollout is part of this PR.
