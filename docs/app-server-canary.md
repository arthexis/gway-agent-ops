# P3.6b — gway-001 canary acceptance plan (#157)

This is a plan, not authorization to deploy, change flags, or start inference.
Initial deployment and subsequent activation each require explicit approval.
No other node may be changed. Keep general pickup disabled and the existing
capacity of at most three slots; use one slot for the controlled canary.
Do not create credentials, bypass sandbox/approval, or alter producer ACLs.

## Gate A — preflight (read only, repeat immediately before any rollout)

* Resolve exact approved full SHA from protected main, all CI green, no
  unexpected changes in the paired Watchtower and Aeon Score contracts.
  Record actual installed revision of each producer/coordinator; a green
  historical push/deploy run is not independent installation attestation.
* Read MCP source status and AgentOps admission; require idle 001, no active
  or uncertain dispatch, reservation/lease/session, continuation, suspended
  turn, pending release or external worker. Inspect both mailbox and central
  claims, not just inference capacity. Do not sweep or clear unrelated claims.
* Verify owner-controlled user systemd bus, scheduler/reconcile timers and
  readiness, actual protected runtime context, Codex exact allowlisted
  version, existing feature flags and their content, workspace provenance.
  Read only sanitized fields; never dump runtime.env, auth.json, claim
  tokens, question/answer contents or raw RPCs.
* Verify entry/current/previous release links and provider manifest revision,
  deployment declaration and exact checkout SHA/cleanliness. Existing
  owner/permissions and broker pin must remain unchanged at preflight.
* Generate exact installed schema offline using a private temporary
  CODEX_HOME and validate with scripts/validate_app_server_174.py.
  Run the isolated protocol, lifecycle, reservation and installer suites
  on the candidate. Run quota-diagnostic with the worker context: exact
  account match, ordinaryUsageAllowed true, no reported reached limit,
  both windows available and fresh. Do not treat this observation as
  launch permission or reuse it after an elapsed cooldown.
* Record preflight evidence: revision, schema fingerprints, normalized
  health, UTC observation and test receipts. Abort on missing/ambiguous
  evidence or a new active reservation.

## Gate B — inert code rollout (separate approval; NOT performed here)

Use the existing owner-controlled immutable installation and authorized
root publication path, on 001 only. Stage an approved, detached clean checkout
at `~/.local/share/gway-agent-ops/checkouts/<full SHA>`. Verify HEAD and
porcelain before invoking its fixed broker-deploy.sh with the existing
systemd user environment. The runner requires the checkout basename and
HEAD to match, non-root owner and a clean tree. Do not run it from the
mutable development checkout or improvise a sudo command.

The installer exports the committed tree to a disposable private build
directory, probes the pinned bundled gway-reserve and executable before
switching the owner entry, and preserves current/previous. Root Ansible
publication binds agent-mcp and the broker declaration to the exact revision.
No feature flag changes, no new grant issuance, no automatic general pickup.
Inspect the exact release receipt, links, provider manifest/executable/pin,
registry discovery, timers and readiness after the authorized deployment.
Repeat the same exact revision only if prior state is proven settled;
verify idempotence and cleanliness. A nonterminal or unknown receipt is
not permission to retry.

**Installer audit:** owner release switch and root provider publication
are separate stages, not a single crash-atomic transaction. Ansible restores
its previous manifest on a publication verification failure, but the owner
CLI/current link may already have advanced. Failed build directories may
remain at the destination by design. On any mismatch stop the rollout,
keep flags off, retain both releases and require an explicit reconciled
receipt before activation. Do not delete partial release trees or manually
retarget links to force success. Reusing an existing owner release is
not a fresh byte-for-byte attestation of its entire installed virtualenv.
Inspect exact source and probes as separate evidence.

## Gate C — acceptance with controlled activation (additional approval)

Use a dedicated test repository/issue, an enrolled disposable checkout,
the existing authorized account, exact Watchtower claim and one controlled
inference slot. Keep all real operational repositories excluded. Start
with an isolated dry fixture; only approved live cases use real inference
or systemd execution. No deployments/render jobs just to generate test
receipts: use previously authorized exact terminal receipts or an explicitly
approved isolated producer. Apply narrowly scoped per-watch delegation with
expiry only if separately authorized. No paid-credit/spend authorization.

| Case | Pass condition |
|---|---|
| Managed completion | Exact reaped thread/turn, one durable terminal report, released claim acknowledged |
| Native blocking question | Only supported ordinary nonsecret question; exact reply; no approval RPC auto-answer |
| Unsupported message/approval | Async, moderated, unknown phase or privileged request never produces accepted final marker/approval |
| Wait external CI/background | Original claim remains; slot freed only at confirmed reaped boundary; pending/mismatched result does not wake |
| Ansible/render receipt | Exact owner, application/job, revision/MIDI digest, source/target/epoch, no producer launch; duplicate terminal delivery idempotent |
| Quota | Synthetic exhausted terminal (never intentionally burn quota); probe demand bound to account, fresh positive both windows, same thread/new turn |
| Multiple waits | Successive external and quota segments retain original acceptance, independently archived generations |
| Lost launch/ack | No legacy fallback, no duplicate turn, exact worker identity remains fenced |
| Stop/reboot/disconnect | Isolated fault injection first; actual host reboot only with separate approval; no TTL-only takeover, no claim release on uncertainty |
| Abandoned wait | Terminal producer receipt revalidated, archive verified, interruption report, central acknowledgment before repo reuse |
| External writer/lease/session | Competing nodes denied under the same canonical repo reservation, stale owner/epoch rejected |
| Resource bound | At most one canary slot, no inference polling, bounded scheduler candidates and receipt observations |

Record exact generation/receipt/state transitions, slot count, repository claim
and release acknowledgment; redact all provider/user payloads. If a negative
case unexpectedly wakes, launches, releases or grants another owner, abort
rather than trying subsequent cases. Phase P2/P3 is not operationally accepted
until these gates pass.

## Rollback / stop criteria

If admission, identity, version, readiness, quota authority, schema,
provider compatibility or release verification fails, stop new canary
submissions and keep or restore flags to their original disabled state
using the approved owner procedure. Do not turn off the reconciliation
path while claims remain unresolved. Explicitly reconcile the exact
generation and producer receipt under normal locks; preserve checkout
and terminal evidence. Never downgrade with newer outstanding leases,
MCP sessions, waits or unacknowledged release intents, because the old
runtime cannot enforce all newer fences.

After proven quiescence and explicit rollback approval, use the **previous
revision's own** clean pinned checkout and canonical installer/publication
procedure to restore owner entry, current and provider/broker pin; use its
own release probes rather than assuming that the pre-P3 previous version
contains gway-reserve. Verify rollback manifest, timers, entry/current
and exact pin, readiness and unchanged flags. Do not prune either release,
restore stale ledger snapshots over current state, or grant forced takeover.
If the rollback cannot be verified, keep admission closed and escalate.

## Preflight evidence (2026-12-03 Monterrey)

* 001: installed AgentOps `1d0adb289c8a5baa2f4e21ff7b399e06b6ab4122`,
  previous `ef9091c75e1310fa196ccf84751bdcf3a15bc31f`; both executable
  version probes succeeded; current checkout clean. The new candidate
  is not installed.
* Codex CLI 0.174.0: 26 schema fingerprints, supported synthetic wire
  fixtures and 69 targeted protocol checks passed (receipt
  f4e1d1a6036d8c3662a0e5885a3c40fd); real temporary stdio initialize
  reaped without requesting a thread or turn. Candidate authenticated
  read-only quota diagnostic: stage ok, account match and ordinary
  permission true, both windows available, 74% / 76% remaining at
  2026-12-04T03:51:30Z (receipt a91457366692b8251fdb7737625c73dd).
* 15 installer/rollback/publication fixture tests passed in a temporary
  source tree; current/previous and current clean checkout inspected
  read-only (receipt 303220a91bac59ada81068a84c1275de).
* Managed App Server, quota resume, external await flags absent at
  inspection (receipt 3645167f572ebd4c7263bd93f6f7abd3).
  AgentOps MCP admission idle, 0/3 slots, no reported reservations,
  Watchtower mode members 001/004, general pickup disabled. MCP source
  discovery AgentOps and Aeon Score available. The **installed old**
  budget projection remains unavailable; candidate diagnostic success
  does not establish installed runtime readiness. Central claim inventory
  and exact coordinator/producer installed revisions still require
  confirmation before deployment.
* Previous Watchtower automatic workflow succeeded; do not infer all
  running binaries from a CI job alone. No deployment or flag activation
  was performed in this phase.
