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
