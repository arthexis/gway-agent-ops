> **Superseded for managed task execution (#208).** The native question and
> new operator-request yield paths below are historical protocol documentation.
> New managed turns never ask an operator. Historical receipts remain readable
> and retain their existing reconciliation contract. Interactive terminals are
> separate. See [non-interactive execution](noninteractive-execution.md).

# Operator request continuations

P3 of [GWay Remote #851](https://github.com/arthexis/gway-remote/issues/851),
requires GWay Remote's P1 request CLI and an operator-approved, separately
provisioned producer credential. No new privilege or command approval path.

## Activation (disabled by default)

After the matching GWay Remote API and CLI have been deployed and reviewed,
provision the producer credential and private operator request configuration
for the existing AgentOps installation account. The bridge calls the fixed
`/usr/local/bin/gway-remote request` command with argv, never a shell.
Set `~/.config/gway-agent-ops/operator-requests.enabled` to `enabled` in an
owner-only regular file (0600). Do not provision the responder credential
on the agent host. No changes to scheduler units or global credentials.

Only eligible manually managed implementation turns can ask; the existing
continuation feature and its per-turn yield context must also be enabled.
The managed prompt advertises this option only when the flag is present.

```sh
agent task ask "Deployment decision" \
  --message "Which permitted target?" \
  --request-id 0123456789abcdef0123456789abcdef \
  --expires-at 2026-12-03T03:00:00Z \
  --choice canary:Canary --choice hold:Hold --allow-text --json
```

The ID and absolute expiration must be generated once and retained for
identical retries. The date above is illustrative. No secrets or private
customer data in question/answer text. The CLI persists an immutable
intent hash before submission, derives a non-secret request task binding
from the per-turn yield context, and rejects a second question in the same
turn. On successful submission, end the turn with the exact returned
`AGENT_OPS_ASK: <request-id>` marker. Do not poll or wait in Codex.

The executor checks the marker against the private intent and authenticated
request receipt, then persists a continuation tied to the precise Codex
thread, original issue policy, workspace and CODEX_HOME. It uses the
existing `yielded` segment state for compatibility with reservation and
coordination contracts, and exposes `wait_state=waiting_for_operator` and
`request_id` in observation. This releases the execution slot while retaining
the local repository reservation.

The existing scheduler checks the private request status without model calls.
Only an authenticated answered receipt can produce a continuation dispatch;
its answer digest is persisted before the frozen child dispatch is submitted.
Admission, budget, maintenance and original issue policy gates still apply.
The resumed worker verifies the same immutable answer again, then passes it
as bounded JSON data in the prompt to the exact existing Codex thread. It
does not pass answer text as shell syntax or as an execution approval.
The existing at-most-once dispatch marker prevents duplicate launches.
Cancellation or expiry records a stopped continuation and releases the local
repository reservation without launching a model. Network failure leaves
the continuation waiting, not authorized. The shared reservation lifecycle
uses the existing yielded segment reconciliation.

An orphan question can remain if a process stops before its final yield
marker or before persisting its continuation. It must be reconciled with
the original request identity, not automatically recreated. Existing
uncertain dispatch/recovery rules remain in force. The new interface is
explicit question submission; native app-server interception is P4.
No production activation or real Codex question is part of this PR.

## Validation

`python3 -m pytest -q tests/test_operator_request_continuation.py tests/test_background_continuation.py`

Tests use synthetic receipts and a fake Codex process, not production
credentials, systemd launch, or actual model usage.


## P4a — native Codex app-server question bridge

The explicit P3 yield remains the default for managed `agent issue` turns.
A separate, opt-in `agent codex-bridge` stdio command launches the same
locally resolved Codex binary and adopted runtime configuration, without
changing sandbox, approval, auth, or model settings. It is for a trusted
local app-server client that normally launches `codex app-server --listen
stdio://`. Configure that client to launch `agent codex-bridge` instead
and negotiate the experimental API as usual. There is no network listener.
The bridge is version-gated to the inspected Codex CLI 0.173.0 protocol.

In addition to the P3 owner-private enable flag and scoped producer
configuration, create the owner-only regular file
`~/.config/gway-agent-ops/native-operator-requests.enabled` (0600) containing
`enabled`. Do not enable it without reviewing the privacy of native
non-secret question content. No installer or production configuration
changes are included.

The bridge recognizes only the blocking
`item/tool/requestUserInput` server request from the generated experimental
app-server protocol. It validates the whole batch (up to four questions,
eight choices per question), preserves option labels and descriptions
within the GWay length/character limits, and rejects duplicate question
IDs and duplicate option labels. An unsupported batch, secret question,
nonblocking question, or additional request while the bridge is busy
is forwarded unchanged to the local client. All other RPCs, especially
command, file and permission approvals, remain local and unmodified.
The adapter never grants execution permission.

Each eligible question receives an immutable private GWay request ID derived
from the connection identity, RPC ID, thread/turn/item and question ID.
The intent is persisted before submission, retaining IDs, deadline and
payload digest rather than text. There is no retry with a different ID.
The live worker collects every answer via the scoped CLI without inference
polling, maps selected IDs to the original option labels, and returns the
native `{"answers": {"question-id": {"answers": ["label or text"]}}}`
response on the exact original RPC ID. A single option and permitted custom
text, when both supplied, become two strings in the native answers array.
No partial answer is delivered.

Remote questions expire after ten minutes (five-second nominal checks;
bounded HTTP calls and best-effort cleanup can add latency). On expiry,
cancellation, invalid receipt or transport failure, the RPC receives a
generic error rather than a fabricated answer. The bridge drops late
results after matching serverRequest/resolved, turn/completed, thread/closed,
or disconnect. It does not replay a live native RPC after process restart.
Pending remote cards are cancelled best effort; server-side expiration
handles orphan cards. The live server and turn remain open while waiting,
so this path does not release a managed execution slot like P3. Local
stdio and owner identity are the trust boundary.

The ordinary managed `codex exec` runner cannot intercept a native
app-server RPC. P4b below supplies a separate opt-in managed app-server execution path.
P4a itself adds native interception for local app-server clients.
No real question, production credential, task, or model turn was used
in validation.

Validation:
`python3 -m pytest -q tests/test_codex_native_bridge.py tests/test_operator_request_continuation.py tests/test_background_continuation.py`.
The real installed app-server initialization was also exercised through
the proxy with a temporary HOME/CODEX_HOME and no inference.


## P4b — opt-in managed execution

Once P0–P4a are deployed, tested together and approved for the installation
account, enable the owner-private `managed-app-server.enabled` flag in
`~/.config/gway-agent-ops/` (0600, contents `enabled`) in addition to the
two earlier operator-request flags. With any flag absent or invalid, the
existing CLI runner is selected. The new runner is restricted to the same
eligible manually managed implementation/continuation path used by P3;
ordinary read-only and self-selected execution are unchanged. The
installed Codex version must match 0.173.0 before admission. No flag is
installed or enabled automatically.

The existing admission journal, shared reservation, per-repository lock,
adopted CODEX_HOME, workspace provisioning, model timeout, final report
and explicit P3 yield/continuation path remain authoritative. The managed
app-server client negotiates the experimental API over private stdio,
starts a non-ephemeral thread (or resumes the exact durable thread ID),
checks the returned idle state and absolute workspace, and starts one
turn with the existing task prompt. It does not set a sandbox, approval
policy, permissions, model or developer-instruction override.

Only the supported blocking non-secret native question RPC for that
exact thread and turn is bridged. The fresh trusted issue policy and
activation flags are checked before turn start, before relaying a question
and before replying. The client drains queued server lifecycle notifications
after the latter check. Native question waits expose the private progress
phase `waiting_for_operator`; execution capacity remains reserved while
the live turn waits. There are no additional model calls merely to check
the status of an answer. P3 is still the way to release the execution slot.

There is no local interactive approval reviewer in this managed runner.
Command, file, permission and other unsupported server requests therefore
stop execution with uncertain status, rather than being approved or routed
to the ordinary operator question API. Secret questions never leave the
server connection. Request expiry, cancellation, loss of the connection,
unexpected identity or changed policy also stop the runner. The existing
accepted identity and uncertainty/recovery rules remain in force; never
retry a possibly executed turn via the legacy CLI.

Only the exact turn's terminal notification can produce a legacy-compatible
JSONL result for the existing findings and continuation handlers. A failed
or interrupted terminal turn produces a nonzero result; commentary and
messages from other turns do not become final findings. The stdio reader,
writer, frame sizes, total output, question count and turn duration are
bounded; the runner attempts to reap its app-server child before reporting
terminal evidence. Pending card cancellation is best effort and the
server-side expiry remains authoritative.

Validation uses synthetic protocol fixtures and the existing admission and
continuation journals. A real isolated Codex 0.173.0 initialization and
thread/start probe verifies the workspace and identity contract without
sending turn/start. Native questions, real turn completion, production
credentials, physical Android replies and cross-process thread resumption
still require an integrated canary. P4b does not promise recoverability of
a lost live native RPC, nor does it suspend a live native turn across
process restart.

## P4.1 — durable native-wait observation
The original managed turn and every resume generation use the same exact
journal binding. Before publishing cards, persist a redacted wait snapshot
with batch identity, request IDs, expiry and sequence; before sending the
single live response, persist reply_pending. A successful pipe write is
reply_sent, not delivery confirmation; only the matching serverRequest/resolved
changes it to resolved. Failed writes leave pending uncertainty; no replay
or inference-slot release. On normal cancellation before sending, mark
abandoned; server expiry/cleanup of remote cards remains authoritative.
A matching terminal turn supersedes the wait for observation purposes.
The read-only dispatch projection native_wait exposes only state, sequence,
request count, timestamps and delivery confirmation, not question text,
answers, RPC IDs, request IDs or account data. A snapshot is not liveness
proof; expired waits remain unconfirmed until reconciliation. No new
credentials or approvals, no flags or deployment. Exact 0.173/0.174 supported.

P4.2: admission.reservations[].native_wait reuses the same redacted observe projection, with explicit segment generation (0 for the original). This is advisory status only, not a request card, answer action, sound event or release permission. Consumers must distinguish recorded wait, expired/unconfirmed and confirmed resolution; existing authenticated request ledger remains the sole question notification source.
