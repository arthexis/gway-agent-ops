# App Server protocol baseline (#157 P1)

Historical fixture baseline: `codex-cli 0.173.0`. Runtime admission does not compare version strings; it uses the bounded stdio handshake and validates the specific RPC response and identity needed by each operation. Existing native bridge and managed execution remain opt-in. Local stdio only. No automatic reconnect, turn replay, or approval.

P0 generated stable and experimental schema bundles on gway-001; see [epic evidence](https://github.com/arthexis/gway-agent-ops/issues/157#issuecomment-7370710095). The synthetic lifecycle fixture records the exact stable schema fingerprints; it is not a captured provider response. Regenerate using `codex app-server generate-json-schema --out TEMP_DIR` on the pinned executable. Validate shape and compatibility before upgrading. The fixture intentionally uses only the lifecycle fields consumed by the projection, not a full wire capture.

`agent quota-diagnostic --json` is a read-only live quota probe using the existing protected runtime, no inference. It returns normalized windows, a fixed stage and allowlisted reason; no raw provider text. Run under the intended worker identity/environment. Exit 0 indicates both windows available (not necessarily positive); exit 1 indicates degraded. It does not authorize execution. Existing scheduler interface is unchanged.

`app_server_events.lifecycle_event` projects ordinary errors and matching terminal notifications into typed data. A retry notification is not terminal. Only a failed terminal with usageLimitExceeded is a quota-terminal candidate; the orchestration layer must correlate exact task/thread/turn, durable state and fresh quota before continuation. No recovery behavior is enabled by this increment.


## Repeatable offline validation

On a host with the pinned executable and development-only `jsonschema` installed:

```sh
schema_dir=$(mktemp -d)
trap 'rm -rf "$schema_dir"' EXIT
codex app-server generate-json-schema --out "$schema_dir"
python3 scripts/validate_app_server_fixtures.py "$schema_dir"
```

The validator checks the exact schema fingerprints, JSON Schema conformance and
notification envelope. It does not start a server or consume inference quota.
The stable generated schemas validated all three fixtures on gway-001
(receipt e2be9d7fc5b47e469ab1677e08958aa9).

## Worker-context evidence

AgentOps CLI calls `load_runtime_environment()` before quota probing. A direct
Python call that omits it may use a different Codex home and report unavailable.
Use the CLI or load the configuration first; do not reauthenticate in response
to that result alone. On 2026-12-03, the installed probe succeeded after loading
the private runtime configuration (1.686s; receipt 389394088ae132abfe61420c69924c3b).
The candidate CLI returned stage ok, both windows available
(receipt c4af3b6c910817ae2edc1565e0cf179d); a bounded, temporary user service
with PrivateTmp and NoNewPrivileges also validated the installed probe with
the intended owner (receipt 73e55101f393d6ac82b14314b705ac12).
No credential values were exported. These are no-inference checks, not
authorization to run a turn. Registry readiness was still stale in the user
service; retain that as an activation gate.


## Ordinary usage authority (P1 follow-up)

Codex 0.173.0's GetAccountRateLimitsResponse describes ordinaryUsageAllowed
as backend permission for ordinary included usage, validated against the
active account; null means unavailable, not recovery. The scheduler's
live probe now additionally requires an explicit true permission, a matching
private account partition (using existing adaptive_budget.context_id),
an explicit codex bucket, and no reported reached limit or spend restriction.
A missing, conflicting or unbound response fails closed. The historical
single-bucket view is accepted only when it explicitly identifies codex;
a present multibucket map must contain that bucket. No credit balance, raw
account identifier, account hash, or raw provider payload is returned.
The diagnostic exposes normalized observed_budgets separately from budgets
(the existing admission-compatible two-window shape), plus sanitized authority
and fixed reason codes. Session-log status remains observational, and no
percentage or reset time alone authorizes work. This does not enable paid
credits, modify credentials, or implement automatic continuation.

Field evidence on 2026-12-03: installed read-only probe returned ordinaryUsageAllowed
true, account match true, explicit codex bucket, spendControlReached false,
no reached-type, and 100%/98% remaining (receipts
1316c772785d33171806341dad80af62, 3e6c524beaf6c76a3111482ac9878d07,
ce0974cf31f7c9316ed73a2fb8c7facd). Earlier discrepant historical
observations cannot be retrospectively validated because those fields were
not recorded at the time. No inference or quota-reset action was performed.

## 0.174.0 compatibility gate (P3.6b)
Only exact 0.173.0 and 0.174.0 version strings are allowed, not a version range.
The installed 0.174.0 experimental schema was generated on gway-001 using a
private temporary CODEX_HOME, with no inference or credential access. 26 exact
schema fingerprints are retained in tests/fixtures/app_server_0_174_schema.json.
The stable ErrorNotification fingerprint is unchanged from 0.173; the stable
TurnCompletedNotification fingerprint changed (additive fields in turn/item
schemas). Validate the previously consumed lifecycle, thread/resume/history,
interrupt, blocking question and ordinary account quota shapes using:

    codex app-server generate-json-schema --experimental --out TEMP_DIR
    python3 scripts/validate_app_server_174.py TEMP_DIR

Partial answers are not terminal marker evidence. Async delivery, async
questions, moderated/redirected and unknown message shapes fail closed in the
managed runner; they are not new supported operator interactions. The existing
native proxy only intercepts known blocking non-secret requests and passes other
RPCs to its local client. Quota still requires explicit account match and backend
permission, both windows, and existing coordination; the schema alone does not
establish live account or inference compatibility. No automatic rollout.
