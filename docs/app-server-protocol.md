# App Server protocol baseline (#157 P1)

Pinned executable: `codex-cli 0.173.0`. Existing native bridge and managed execution remain opt-in. Local stdio only. No automatic reconnect, turn replay, or approval.

P0 generated stable and experimental schema bundles on gway-001; see [epic evidence](https://github.com/arthexis/gway-agent-ops/issues/157#issuecomment-7370710095). The synthetic lifecycle fixture records the exact stable schema fingerprints; it is not a captured provider response. Regenerate using `codex app-server generate-json-schema --out TEMP_DIR` on the pinned executable. Validate shape and compatibility before upgrading. The fixture intentionally uses only the lifecycle fields consumed by the projection, not a full wire capture.

`agent quota-diagnostic --json` is a read-only live quota probe using the existing protected runtime, no inference. It returns normalized windows, a fixed stage and allowlisted reason; no raw provider text. Run under the intended worker identity/environment. Exit 0 indicates both windows available (not necessarily positive); exit 1 indicates degraded. It does not authorize execution. Existing scheduler interface is unchanged.

`app_server_events.lifecycle_event` projects ordinary errors and matching terminal notifications into typed data. A retry notification is not terminal. Only a failed terminal with usageLimitExceeded is a quota-terminal candidate; the orchestration layer must correlate exact task/thread/turn, durable state and fresh quota before continuation. No recovery behavior is enabled by this increment.
