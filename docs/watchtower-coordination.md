## Checkout writers

Enabling external writers no longer routes ordinary dispatch through a
Watchtower grant. New writer sessions bind to a single destination, epoch,
secret and checkout snapshot. The allowlist, repository lock, live-token
checks and parking before release still apply. Installation discards unopened sessions
and parked writer requests under the existing session and submission gates.
An issued checkout must be parked before switching versions. No Watchtower
acknowledgment is needed for parked requests. Update each destination independently.
After the local cut an authenticated empty decision batch can confirm that
no former dispatch or writer intents remain. The confirmation carries no
request identity. It never gates submission. Snapshot replies remain
unchanged for older Watchtower instances.
Rollback cannot restore discarded requests.
Use independent working directories per node. Sharing a checkout between
nodes with separate state directories is unsupported.

### Destination quota policy

AgentOps owns the reader, cooldown, private result and resume checks.
The existing root-managed quota_probe_coordination switch enables ordinary
local probes only for suspended demand. With it disabled only an explicitly
authorized, unexpired local continuation with producer evidence qualifies.
Neither case sends a quota request to Watchtower.

AgentOps checks the node, account, home, policy and scope before and after
the read. Uncertain process cleanup blocks replay. Only a fresh local result
from the same node and epoch can support resume. Previous relay decisions,
transport success and display cache entries cannot authorize it.

Cooldown and exclusion apply within an installation. Independent machines
sharing an account may read concurrently. The account provider remains
responsible for its own limits. Do not rely on a fleet-wide reader limit.

# Historical Watchtower reservation mailbox (pre-cut only)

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

## Destination-owned dispatch

Ordinary CLI, automatic and explicit MCP submissions use local workspace,
capacity, trust and execution checks. Explicit MCP requests enter the
destination queue by default. A root policy explicitly disabling local MCP
admission remains effective. Existing grants keep their original route.
Worker acceptance rechecks the destination, epoch, workspace and exact
identity. Never fail over automatically to another destination.

Managed App Server suspension and ordinary resume verify the original local
acceptance, node, epoch, workspace and native effect receipts. Scoped
continuation, coordinated account quota probes
and legacy writer grants still require compatible settlement.
These paths cannot infer a successful effect from an absent receipt. Drain
old workers before upgrading. A node-local invocation has no global replay
or mutual exclusion guarantee across destinations.
