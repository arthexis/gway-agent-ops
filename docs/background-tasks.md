# Deterministic background tasks and managed continuation (#146)

This is a default-enabled node-local worker, not an LLM agent or a separate daemon.
The existing AgentOps schedule tick launches a stable user-systemd unit with
one independent background execution slot. Job identity is a 32-digit lowercase
hex key; a retry must reuse the same ID and exactly the same request. An
existing target is never overwritten. The scheduler must be installed and
running; submission only queues work. No model calls are made by the worker.

## Zero-configuration operation

For download/extract only, no additional setup or authorization is required on an
existing AgentOps installation with its scheduler running. Compute requires
separate administrator-owned authorization. Default destinations and archive
sources are the verified checkouts under the existing protected runtime.env
workspace root and the owner-private ~/.local/share/gway-agent-downloads
directory (created automatically on first use). Relative CLI paths resolve
against the caller's directory; MCP paths must be absolute. The target must
not exist and its parent must exist, except for the default download root
itself, which is created lazily. Arbitrary home paths, .git metadata, symlinks,
non-owner-writable/shared directories and unverified checkouts are not granted.
The protected runtime configuration, not an ambient environment variable or
a request-provided workspace root, establishes workspace authority.

Public HTTPS on port 443 is allowed without a host registration. DNS results
must all be globally routable unicast addresses; the connection pins a
validated public IP while verifying TLS against the original hostname.
Private, loopback, link-local, multicast and IPv6 transition addresses are
denied. Redirects, credentials and URL queries remain unsupported.
The trusted MCP gateway already enforces execute scope for task_start/cancel;
read-only callers can inspect receipts. Existing trusted managed implementation
issues are eligible for continuation without a new owner switch.

## Optional owner overrides

Only create ~/.config/gway-agent-ops/background.json (owner-owned, mode 0600)
if the built-in policy needs adjustment. Missing fields inherit defaults.
Explicit roots replace the built-in destinations and must be existing private
directories separate from the background state and configuration. Explicit
hosts restrict public HTTPS to those names; an empty host list denies downloads.
Existing explicit false switches continue to disable their respective features.
For example:

    {
      "roots": ["/home/ubuntu/background-data"],
      "hosts": ["example.org"],
      "remote_enabled": false,
      "continuations_enabled": false,
      "policy": {"bytes_per_second": 500000}
    }

No config file is created automatically. Malformed or unsafe overrides fail
closed. All workers recheck the current policy before starting or recovering
work.

## CLI

    agent task download https://example.org/library.rar --target $HOME/.local/share/gway-agent-downloads/library --profile slow --task-id 0123456789abcdef0123456789abcdef --json
    agent task extract $HOME/.local/share/gway-agent-downloads/library.rar --target $HOME/.local/share/gway-agent-downloads/library --json
    agent task status 0123456789abcdef0123456789abcdef --json
    agent task wait 0123456789abcdef0123456789abcdef --json
    agent task cancel 0123456789abcdef0123456789abcdef --json
    agent task list --json

Download defaults to extraction; --extract none publishes a single file.
--sha256 pins the complete archive digest. --policy accepts a JSON object
whose values may only tighten owner limits. Slow defaults: 1,000,000 bytes/s,
nice +19, idle I/O class, one concurrent worker, CPUWeight=10, IOWeight=10
(best effort; requires delegation), CPUQuota=75%,
MemoryMax=512 MiB, TasksMax=16,
load <=3, I/O wait <=15%, 768 MiB available memory, 8 GiB disk reserve,
24-hour total deadline (maximum seven days). Owners may customize limits where necessary. Size/count/expansion limits are also enforced. Unit resource properties require user-systemd support. Launches are bounded;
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

## Local compute slow-mode

For trusted local commands (e.g. rendering, compression or analysis), use:

    agent task slow-run -- ffmpeg -threads 1 -filter_threads 1 -filter_complex_threads 1 -i input.wav -c:a flac -threads 1 output.flac
    agent task slow-run --cpu-percent 35 --wait-resources 120 -- python3 analysis.py

The default compute quota is 50% of one core (12.5% of a four-core node),
or the stricter owner CPU policy. Explicit percentages cannot exceed owner
limits. Before launch the existing load, memory, disk and I/O safeguards
are checked. The optional resource wait is bounded to 3600 seconds and
defaults to fail-fast. A user-systemd transient scope sets CPUQuota,
CPUWeight=10 and best-effort IOWeight=10. The payload checks actual cgroup
CPU quota and weight before executing, at nice +19 and idle I/O class.
If CPU controls cannot be verified the command is not started. On gway-001
the I/O controller is not delegated, so IOWeight is not effective; idle
I/O class still applies. No system-wide controller changes are made.

This is a synchronous, local-only resource wrapper, not a sandbox, durable
background task, managed-yield continuation, or arbitrary-command MCP tool.
It preserves the command's own output and exit status. It does not
automatically rewrite command-specific threading options or continuously
pause a running arbitrary process. Select single-threaded options explicitly
where appropriate. Existing archive jobs retain their 75% default CPU quota
and durable identity; pass --policy '{"worker_cpu_percent":50}' to tighten
a new job, or configure the existing owner policy when appropriate.

## MCP

task_start (operation, source, target, task_id, optional sha256/policy/extract),
task_status, task_list and task_cancel. Mutations require the existing
GWay Remote execute scope; no separate enablement is needed unless an owner
has explicitly disabled remote mutations. Without arguments, `task_list`
still returns at most the latest 100 receipts with `tasks` and `truncated`.
Pass `limit` (1–100) for a page, then pass back `next_cursor` with the same
limit; null means there is no next page. Ordering is newest creation time
first, with ascending task IDs breaking ties. Receipts added ahead of a
cursor do not shift the remaining pages; this is not a snapshot of each
receipt's state. The listing is read-only even before the first task has
run. It bounds result size by row count and does not add a database or
index; it still scans existing receipt metadata for each page. No logs
or source URLs are returned.

## Managed yield and continuation

For an explicitly dispatched trusted implementation issue, unless explicitly
disabled by an owner override, the managed runner uses Codex JSONL events and
a random per-turn context. The agent can run:

    agent task download https://example.org/library.rar --target $HOME/.local/share/gway-agent-downloads/library --yield --json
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

## Approved compute recipes (#204)

A separate typed `compute` operation reuses the durable worker and scheduler,
not the synchronous `slow-run` wrapper. There is no arbitrary-command or
caller-supplied environment/argv interface. Before compute can be admitted,
an administrator must explicitly provision a root-owned, non-group/world-writable
JSON approval at `/etc/gway-agent-ops/compute-recipes/RECIPE.json`. All
ancestors must be root-owned and not group/world-writable. No approval or
configuration is created by the agent. Compute additionally requires a separate administrator-owned scope file;
see below. The regular background archive policy is not used for compute.

The approval has exactly the fields `schema` (1), `repository` (canonical
owner/name), `workspace` (absolute dedicated private Git checkout),
`revision` (exact 40-hex HEAD), `script` (relative Python recipe path),
`inputs` (relative immutable file paths mapped to SHA-256, including the
script), `target` (absolute nonexistent output), and `policy` (all background
policy keys, administrator-approved ceilings/floors). The submitted SHA is the
SHA-256 of UTF-8 `json.dumps(approval, sort_keys=True, allow_nan=False)`.
Request policy may only tighten both the separate compute scope policy and
approval caps. Archive roots and ceilings are unchanged.
A recipe must never modify its declared immutable inputs; mutable build
intermediates may stay in the dedicated checkout. Large dependency trees can
be bound via approved checksum manifests that the recipe itself verifies.

    agent task compute RECIPE --target ABSOLUTE_OUTPUT --sha256 APPROVAL_DIGEST --task-id TASK_ID --policy '{"deadline_seconds":3600}' --json
    agent task await-background WATCH_ID owner/repo TASK_ID --json

Return exactly the managed await marker. Legacy `--yield` is intentionally
not supported for compute; the external wait binds the immutable task digest,
repository and exact managed session. The worker verifies CPU, memory, task
limits and NoNewPrivileges in the dedicated systemd unit; wall-clock expiry
includes queued time. It runs the pinned script with a sanitized host environment
and an owner-private output staging path as its single argument. Logs are
capped at 8 MiB and are not delivered to the model by the observer. The worker
checks disk pressure, cancels/reaps descendants in its unit, hashes
outputs and atomically publishes without replacement. Terminal receipts
include request and cleanup evidence. Unknown launch, crash or publication
is fenced as uncertain, never automatically replayed; the original workspace
and target remain reserved until independent reconciliation. No new daemon.

This is trusted administrator-reviewed local code, **not a security sandbox**:
it must be offline, not read credentials from disk, not access unrelated
paths or invoke privileged/system-install/deployment commands. Environment
sanitization does not itself prohibit network access or arbitrary file reads.
Output and disk checks are not a filesystem quota. Real unit capabilities,
limits and operational acceptance require separate approval before use.

### Operational admission and failure receipts

A compute request requires an explicit stable task ID. Its durable digest
also binds creation time, repository, workspace identity and task ID. A
corrupt or missing terminal receipt cannot wake a managed turn. Unknown
execution is not terminal; a synchronous wait reports reconciliation
required rather than retrying. A nonempty unit before payload execution is
uncertain, not a verified cleanup. A missing user bus is not evidence that
a previous unit has stopped.

Hard memory accounting is mandatory. In particular, a Raspberry Pi booted
with `cgroup_disable=memory` may accept a systemd MemoryMax setting without
enforcing it. The worker must see the actual finite `memory.max` in its
dedicated cgroup, along with verified CPU and PID limits and NoNewPrivileges.
If the memory controller is absent, the worker records
`compute_memory_controller_unavailable` and never launches the recipe.
Do not replace aggregate cgroup memory enforcement with a per-process limit
or weaken the gate to make such a host pass. Host configuration changes
require separate authorization and subsequent disposable acceptance.

Receipt hashes detect inconsistent records; they are not signatures
against an adversary with write access to the worker's own state. The
trusted local administrator and same-UID boundary remain unchanged.

### Separate compute authority

Compute is disabled unless the administrator provisions
`/etc/gway-agent-ops/compute-policy.json`, using the same root ownership,
ancestor, file-mode and duplicate-key validation as recipe approvals.
It has exactly this versioned structure:

    {
      "schema": 1,
      "recipes": {
        "example-compile": {
          "workspace": "/home/operator/private-build/engine",
          "output_root": "/home/operator/private-build/receipts",
          "policy": {
            "worker_cpu_percent": 100,
            "worker_memory_bytes": 2147483648,
            "deadline_seconds": 14400
          }
        }
      }
    }

Each recipe ID binds one exact private Git workspace and a separate private
output directory. The approved target must be an immediate child of that
output directory. The workspace and output root may not overlap, include
the task state/configuration directories, or be broad home/ancestor roots.
Input paths must remain within the exact workspace; symlinks, hardlinks,
parent traversal and Git metadata are denied by the existing path checks.
The approval still pins the script, immutable input hashes, exact target,
Git revision, repository and per-request policy.

Only this per-recipe scope supplies compute ceilings; missing fields inherit
the original defaults. Download, extract and local slow-run keep their
existing `background.json` policy, including implicit download/workspace
roots and existing limits. Global remote and continuation disable switches
remain effective. No compute permissions are granted to archive operations.
An absent or invalid compute policy fails compute closed without disabling
archive operations. Policy and approval are rechecked before scheduler launch,
before execution, periodically while executing and before output publication.
Revocation terminates the payload and emits a verified failure receipt only
after cleanup; ambiguous cleanup remains uncertain, never replayed.

This is an authorization boundary for declared paths and recipes, not an OS
sandbox. Trusted recipes may read explicitly reviewed supporting files outside
their workspace; no unrelated donor directory belongs in their declared
workspace or output scope. Review such dependencies before approval.
