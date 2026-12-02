# Deterministic background tasks and managed continuation (#146)

This is a ready-to-use node-local worker, not an LLM agent or a separate daemon.
The existing AgentOps schedule tick launches a stable user-systemd unit with
one independent background execution slot. Job identity is a 32-digit lowercase
hex key; a retry must reuse the same ID and exactly the same request. An
existing target is never overwritten. The scheduler must be installed and
running; submission only queues work. No model calls are made by the worker.

## Owner configuration

No separate configuration is required. The default private roots are
~/.local/share/gway-agent-ops/background-data and the existing owner-configured
GWAY_AGENT_WORKSPACE_ROOT from runtime.env (otherwise the managed workspaces
directory). The roots are created privately when needed. Caller environment
variables cannot expand the allowed roots. Relative CLI paths are resolved
from the caller's directory; MCP paths must be absolute. The target parent
must exist. Roots must remain private and separate from task state/config.

Downloads accept public HTTPS hostnames by default, with public DNS
addresses pinned to the connection and validated TLS. Private, link-local,
reserved and multicast addresses, redirects, credentials, URL queries and
non-443 ports are rejected.

Optional owner-owned 0600 overrides in
~/.config/gway-agent-ops/background.json can restrict roots, hostnames,
enablement and resource limits. Omitted keys inherit the defaults; an
explicit empty hosts list denies all downloads. For example:

    {
      "roots": ["/home/ubuntu/background-data"],
      "hosts": ["example.org"],
      "remote_enabled": false,
      "continuations_enabled": false,
      "policy": {}
    }

Existing explicit restrictions are preserved. MCP mutations still require
the existing GWay Remote execute scope and trusted provider registration.
Managed continuation is available by default only for eligible trusted
manual implementation issues; read-only and automatic tasks retain their
existing restrictions.

## CLI

    agent task download https://example.org/library.rar --target /home/ubuntu/background-data/library --profile slow --task-id 0123456789abcdef0123456789abcdef --json
    agent task extract /home/ubuntu/background-data/library.rar --target /home/ubuntu/background-data/library --json
    agent task status 0123456789abcdef0123456789abcdef --json
    agent task wait 0123456789abcdef0123456789abcdef --json
    agent task cancel 0123456789abcdef0123456789abcdef --json
    agent task list --json

Download defaults to extraction; --extract none publishes a single file.
--sha256 pins the complete archive digest. --policy accepts a JSON object
whose values may only tighten owner limits. Slow defaults: 1,000,000 bytes/s,
nice +15, idle I/O class, one concurrent worker, CPUWeight=10, CPUQuota=75%,
MemoryMax=512 MiB, TasksMax=16,
load <=3, I/O wait <=15%, 768 MiB available memory, 8 GiB disk reserve,
24-hour total deadline (maximum seven days). Owners may calibrate host-specific limits using optional overrides. Size/count/expansion limits are also enforced. Unit resource properties require user-systemd support. Launches are bounded;
failed/crashed workers retry checkpoints up to the documented launch limit.

Receipts are stored in ~/.local/share/gway-agent-ops/background. Partial
transfers with strong ETag use If-Range and validate Content-Range; if the
server cannot resume safely the transfer restarts. Retries are bounded.
ZIP entries are CRC checked, and native libarchive streams reviewed
RAR/RAR5 and uncompressed TAR entries; read failures are terminal.
The native reader requires the system libarchive library. No external
archive extractor or arbitrary shell is invoked. Native solid archives
must be streamed in sequence even when already verified staged files are
reused. Output stays in private sibling staging until atomic no-replace
publication. Archive, partial and scratch/checkpoint data are retained for
recovery; no automatic cleanup. An uncertain publish after a crash requires
independent reconciliation and is not represented as success.

## MCP

task_start (operation, source, target, task_id, optional sha256/policy/extract),
task_status, task_list and task_cancel. Mutations require the existing
GWay Remote execute scope and are enabled by default unless the owner disables them. The task list
is bounded to the latest 100 records. No logs or source URLs are returned.

## Managed yield and continuation

For an explicitly dispatched trusted implementation issue, unless the owner
disables continuation, the managed runner uses Codex JSONL events and
a random per-turn context. The agent can run:

    agent task download https://example.org/library.rar --target /home/ubuntu/background-data/library --yield --json
    agent task yield TASK_ID --json

The CLI writes a durable intent tied to the runner context and prints a yield
marker. The agent ends its turn with exactly that marker. The runner verifies
the intent, exact thread UUID and normal process exit, then persists the
continuation. It releases the model slot and shared segment reservation without
posting a final report. A local suspended-repository guard prevents competing
AgentOps work on that workspace. The original observation reports yielded,
execution_terminal=false, task_id and continuation_at. Observe the linked
timestamp for the subsequent segment and follow further links if it yields.

The existing scheduler wakes only on success, failure or cancellation. It
revalidates the original issue title/body/labels/comment count, hold status,
workspace and Codex home, maintenance, fresh quota and normal local/shared
admission. It resumes the exact session UUID, never --last, with only a
bounded sanitized terminal receipt. A frozen child identity makes repeated
ticks idempotent. Ambiguous launch/accepted execution is not blindly replayed.
Automatic pickup, recurring and scheduled invocations are not enabled for yield
in this release. A changed authorization or ambiguous child blocks automatic
continuation; reconcile explicitly rather than dispatching a different session.

Plain wait blocks the caller without model polling; it does not release an
existing Codex slot or extend the runner timeout. Unmanaged CLI sessions cannot
claim managed yield support, and an arbitrary MCP/ChatGPT client is not resumed
by the node. The scheduler checks durable state on its existing one-minute tick;
no model calls occur while the task is pending.

Field contract validated on gway-001 with Codex CLI 0.172.0: JSONL thread.started,
per-turn context propagation into the shell, and exact UUID resume in a
temporary user-systemd unit. Use synthetic fixtures for end-to-end acceptance,
not the original Metal GTX archive.
