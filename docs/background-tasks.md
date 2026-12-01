# Deterministic background tasks (#146, phase 1)

This is an opt-in node-local worker, not an LLM agent or a separate daemon.
The existing AgentOps schedule tick launches a stable user-systemd unit with
one independent background execution slot. Job identity is a 32-digit lowercase
hex key; a retry must reuse the same ID and exactly the same request. An
existing target is never overwritten. The scheduler must be installed and
running; submission only queues work. No model calls are made by the worker.

## Owner configuration

Create an owner-private existing output/source root (0700), separate from
AgentOps state and configuration. Create the following owner-owned 0600 file
at ~/.config/gway-agent-ops/background.json, replacing the illustrative root
and hostname with the reviewed values:

    {
      "roots": ["/home/ubuntu/background-data"],
      "hosts": ["example.org"],
      "remote_enabled": false,
      "policy": {}
    }

No automatic creation of broad workspace permissions or network allowlists.
Only HTTPS on approved hostnames/port 443, public DNS addresses pinned to the
connection and validated TLS; redirects, credentials and URL queries are
not supported in phase 1. Relative local paths are resolved in the caller's
directory; MCP paths must be absolute. The target parent must exist. The
configured root must be private and not overlap AgentOps state or config.
Remote mutations remain disabled until the gateway execute-scope routing is
independently accepted. Provider methods annotate read/write intent.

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
nice +15, idle I/O class, one concurrent worker, CPUWeight=10, TasksMax=16,
load <=3, I/O wait <=15%, 768 MiB available memory, 8 GiB disk reserve,
24-hour total deadline. Owner must calibrate host-specific limits before
enablement. Size/count/expansion limits are also enforced. Unit resource
properties require user-systemd support; actual cgroup enforcement must be
checked on the canary before production use.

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
task_status, task_list and task_cancel. Mutations are disabled by default
until existing GWay Remote scope classification is validated. The task list
is bounded to the latest 100 records. No logs or source URLs are returned.

## Continuation boundary

wait blocks a local OS subprocess with bounded deadline; it does not call a
model, but does not release an existing Codex admission slot or change the
Codex runner timeout. The managed --yield/continuation protocol remains a
separate phase: existing AgentOps executor uses synchronous codex exec,
records the invocation terminal on process return, and does not currently
capture a supported thread ID or a suspended state. Do not substitute
SIGSTOP, artificial sleep, repeated model queries or a fresh unrelated
invocation. Need exact installed Codex resume contract, durable continuation
and existing coordination/admission/recovery changes with canary validation.
