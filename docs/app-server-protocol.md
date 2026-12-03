# App Server protocol baseline (#157 P1)

Pinned executable: `codex-cli 0.173.0`. Existing native bridge and managed execution remain opt-in. Local stdio only. No automatic reconnect, turn replay, or approval.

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
