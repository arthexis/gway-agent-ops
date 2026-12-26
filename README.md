# GWAY Agent Ops

Managed tasks are fully non-interactive; see [execution policy](docs/noninteractive-execution.md).

Source archive for local agent/approval helpers that should not remain as
ad-hoc state under the GWAY field workspace.

The [manual ABB diagnostic profile](docs/abb.md) is a separate,
operator-provisioned target for ocpp-abb-1 only. It has no issue runner,
scheduler, deployment authority or Remote provider. Never use the
appliance installer or adoption flow to provision that profile.

## Canonical managed deployment (issue #306)

On the appliance, use the owner-managed `deploy.sh` with a pinned checkout:

```sh
sh ./deploy.sh --expected-sha "$APPROVED_SHA"
```

Set `APPROVED_SHA` to the exact reviewed full commit SHA (not an unchecked
local HEAD). Verify the detached checkout matches it and execution admission is
idle before installation. Invoke through `sh`: the tracked script need not be
executable. **Do not pass `--apply`, `--dry-run`, or `--json` for installation**;
all three are prune-only options, and normal installation already prints JSON.
Both direct and broker installation require the approved full SHA and a clean
checkout. The installer checks AgentOps admission under the owner lock before
building and again before activation. Every approved installation, including a same-SHA reinstall, automatically
discards unlaunched explicit submissions and scheduled one-shot requests after
build verification. The receipt reports discarded_pending. A single UTC cutoff
supersedes older request identities. An authorized Remote CLI submission, MCP submit or schedule received after the cut gets a fresh
time if it carries an old timestamp. Use the returned time for observation.
Persisted worker inputs retain their original time and cannot relaunch. No inventory import or manual reconciliation is needed. Cancellation is
permanent even if publication rolls back. Active workers, ambiguous launches,
suspensions and resource conflicts still prevent unsafe activation. Execution
receipts, approvals and recurring policy survive. The checks are snapshots and do not reserve a maintenance window.
The installer reads systemd inputs from the approved Git blobs and compares
the publication playbook and all imported tasks with their Git blobs before
calling Ansible. Declaration-only refresh uses the approved target checkout
for both runner and playbook.
Installation and reconciliation use the same executable checks. The agent CLI
and broker runner must be regular files executable by their owner. Files and
their parent directories must belong to the installation user and disallow
group and other writes. Symlinked executables or parent directories are rejected.
The wrapper publishes and probes MCP while holding the installation lock. Verify both the installed CLI and manifest revision, and
preserve existing timers. For a user-bus probe from a non-login shell, use the
verified same-user `/run/user/$(id -u)/bus` with `XDG_RUNTIME_DIR` and
`DBUS_SESSION_BUS_ADDRESS` set accordingly.

This installs an immutable `~/.local/share/gway-agent-ops/releases/<SHA>`
environment and atomically updates `~/.local/bin/agent`. The installer holds
a nonblocking owner lock, independently verifies the installed `agent` CLI,
records successful revisions, maintains `current`/`previous` links, and
restores the previous executable link if installed verification fails.
The installer never adopts credentials, executes Codex, or deletes releases.
Private state remains outside the immutable release directory.

`gway-remote` invokes this canonical script, not a separate Agent Ops
installer. Do not invoke the wrapper as root.

Successful installation JSON includes `timings_us` in integer microseconds from
a monotonic clock. The sequence covers preflight (including lock acquisition),
release build or reuse and probes, activation preparation, the CLI and unit
switch, optional publication checks and Ansible, then history and retention.
`total` spans the same interval and excludes lock release and JSON printing.
Individual phases round down independently. The activation window through
provider acceptance includes `activate`, `publication_checks` and `ansible`.

The publication CI job reports one build and one repeat in a disposable home.
Its startup estimate runs from launching sudo to the first Ansible task banner.
The MCP task estimate spans the session task up to the response validation
banner, including Ansible module overhead. Both are included in `ansible`.
These runner samples are separate from appliance measurements.

The installer prepares the user units and rollback pointer before switching
the CLI and current release links in adjacent atomic replacements. The pair
is not atomic as a whole. Both links must resolve to the candidate before
the installed CLI probes run. The Ansible play uses local pipelining and
checksums only where needed for rollback and guarded refresh. A repeat
still verifies the installed CLI, registry readback and live provider.

The installer keeps one owner lock across preparation, activation, publication
and receipt generation. A change to activation links during preparation aborts
the switch. If publication fails, Ansible handles manifest rollback and the
installer restores the user units and links before releasing the lock. After
publication succeeds, a history write failure disables retention and leaves
the verified installation active. Cleanup requires a separate explicit prune
request and uses the same lock.

### Recovering an interrupted build

A new release receives a private completion marker tied to its SHA, device
and inode after the build probes succeed. This records build completion only.
Activation, verification history and live MCP acceptance remain separate.
A legacy release without a marker needs matching verification history.

If installation reports an unverified candidate, inspect the directory and
confirm sufficient space for another copy. With the same clean approved
checkout and idle owner admission, explicitly request recovery:

```sh
sh ./deploy.sh --expected-sha "$APPROVED_SHA" --recover-build
```

This installation mode moves the inactive candidate into a unique private
directory under `~/.local/share/gway-agent-ops/quarantine/` and builds afresh.
The path is printed to stderr and returned as `quarantined_build` on success.
No candidate tools run before quarantine. Completed or verified directories,
the active CLI, current and previous releases are protected. Quarantine is
outside automatic retention and survives another failure. If the original
directory is already absent, use normal installation. For interrupted
activation of a referenced release, use reconciliation instead.

### Reconciling an active release after interrupted acceptance

Use the idle installation owner and a reviewed checkout. Obtain both full
revisions independently from approved release records. This procedure needs
a distinct, previously verified rollback release. Stop on a first install,
missing history, conflicting pointers, a busy lock or a failed probe. Preserve
the evidence for review and leave links, history and retention untouched.

```sh
sh ./deploy.sh --reconcile --expected-sha "$ACTIVE_SHA" \
  --expected-previous-sha "$PREVIOUS_SHA"
```

The JSON preview probes the installed CLI and live MCP, checks the manifest
and compares evidence again under the installer lock. It leaves history
unchanged. If already `verified`, stop. For `preview`, review the revisions,
`manifest_sha256` and `history_rotation_required`. With approval to record
independent verification, pass the exact returned `evidence_sha256`.

```sh
sh ./deploy.sh --reconcile --expected-sha "$ACTIVE_SHA" \
  --expected-previous-sha "$PREVIOUS_SHA" --commit-evidence "$EVIDENCE_SHA256"
```

A full journal is archived before rotation. Stale evidence requires a new
preview and review. The receipt retains `original_install_success: not_attested`.
Reconciliation neither rebuilds nor activates a release.

### Refreshing only the broker declaration

This separate write requires a verified active release, an approved target
checkout under `~/.local/share/gway-agent-ops/checkouts/$TARGET_SHA` and the
current `manifest_sha256` from reconciliation. The target must descend from
both the active and previously declared revisions (equality is allowed).

```sh
sh ./deploy.sh --refresh-declaration --expected-sha "$ACTIVE_SHA" \
  --expected-previous-sha "$PREVIOUS_SHA" --approved-deployment-sha "$TARGET_SHA" \
  --expected-manifest-sha256 "$MANIFEST_SHA256"
```

Check for `declaration_verified`, the unchanged `active_sha`, the approved
`deployment_sha` and `deployment_started: false`. A changed declaration uses
the guarded Ansible publisher. An identical declaration skips publication.
Both paths verify the resulting manifest.

### Acceptance evidence

The [isolated wrapper run](https://github.com/arthexis/gway-agent-ops/actions/runs/51509975533)
covers first install, contention, rollback and repeat with real Ansible.
For separately authorized appliance acceptance, record idle admission and
lock behavior, installed CLI and live MCP revision against the manifest,
user timer state, `sh ./deploy.sh --prune --json` preview and timing deltas
for comparable runs in [#230](https://github.com/arthexis/gway-agent-ops/issues/230).
Keep runner and appliance measurements separate.

## GWAY-001 agent issue routing

Any open, trusted-author GitHub issue in an accessible repository may be submitted
without a routing label. Labels remain optional task-policy hints (for example,
`agentops:implementation`); they do **not** authorize execution. Operator action,
trusted author, current GitHub issue validation, workspace checks, and single-slot
idempotent admission remain mandatory. Node labels now designate automatic pickup only; `local-agent` is retired. The read-only discovery path does not dispatch.

## Contents

### Experimental inline terminal

`agent terminal inline start trial` starts an experimental PTY broker running
`codex --no-alt-screen`. Attach using `agent terminal inline attach trial`;
Ctrl-] detaches, and `agent terminal inline stop trial` ends it. Inline sessions
are independent of the managed tmux sessions. The optional `bin/terminal`
shortcut starts or attaches to the inline `desk` session.

Multiple terminals share the output. The oldest attachment controls keyboard
input and the PTY size. When it detaches, the next attachment takes over.
Use `terminal --once` (or `agent terminal inline attach NAME --once`) to
require an exclusive attachment until you detach. Use `terminal --status`
(or `agent terminal inline status`) to list sessions and attachment counts.

`agent terminal inline inject NAME TEXT` writes raw input without checking the
composer or whether Codex is busy. It is for experiments only; arguments are
visible to local process inspection, so never pass secrets. The existing
`agent terminal send`, `active`, and `voice` commands cannot target inline
sessions. New attachments receive up to 1 MiB of recent raw output. A redraw
may be needed to reconstruct the screen. Slow attachments may be disconnected.
Stale socket cleanup and crash recovery remain manual.

- `scripts/gway/agent_alert.py`: file/Twilio-backed urgent attention bridge.
- `bin/agent-alert`: repo-local launcher for the agent alert script.
- `scripts/gway/operator-log.sh`: shared operator event logging helper.
- `AGENT_ALERTS.md`: original agent-alert usage notes.

Runtime request, response, outbox, and log directories are intentionally not
tracked.

## Validation

```bash
PYTHONPATH=. python3 -m pytest tests
python3 -m py_compile scripts/gway/agent_alert.py tests/*.py
bash -n scripts/gway/operator-log.sh
git diff --check
```

On a configured appliance, use the documented pytest command above with an
isolated test interpreter and an installed development wheel. The suite creates
its own temporary home and runtime directories before collection, clears inherited
credentials and feature opt-ins, redirects fixed host defaults, and guards against
accidental live commands and network access in its Python test processes. Tests
that exercise terminal or feed delivery must inject a fake runner. The guard is
not an OS sandbox and does not apply to raw unittest discovery, standalone
integration scripts, or deliberately untrusted code; do not substitute those on
an appliance.

For changes to the shared native-wait contract, the development acceptance
check must also compare the committed fixtures in the three sibling repositories
(`gway-agent-ops`, `gway-remote`, `gway-lcd-sound`). Use existing authorized Git
clones, fetch their reviewed `main` refs, then run from AgentOps:

```bash
python3 scripts/verify_native_wait_contract.py ..
```

A missing ref or different hash blocks acceptance. This offline check does not
fetch, publish, install or activate anything. CI tests the verifier itself;
cross-repository acceptance runs in the existing authorized development checkout.
For coordinated candidate branches, compare the corresponding reviewed refs
before merging, then repeat against `origin/main` after all merges.

## On-demand agent CLI (A1 foundation)

Install locally with `python3 -m pip install .` (prefer an isolated environment),
then run `agent --help` or `agent issue --help`.

Initial command grammar: `agent issue OWNER/REPO#NUMBER` (or `NUMBER --repo OWNER/REPO`),
`agent issues --json`, `agent status --json`, `agent adopt --check`,
and `agent hook EVENT`. Execution, account adoption, sound dispatch, and JSON
responses are **not yet implemented**: these commands return exit code 3
and print a clear diagnostic. They do not start Codex or read credentials.
Malformed inputs return argparse exit code 2. Existing `bin/agent-alert`
and operator-log scripts remain unchanged.

A1 does not add a daemon, queue, polling or priority-based budget admission.

## A1 JSON protocol (version 1)

`agent issue REF --json`, `agent issues --json`, `agent status --json`,
`agent adopt --json` and `agent hook EVENT --json` emit one JSON response
envelope on stdout with keys `schema_version`, `command`, `status`,
`data`, and `error`. Command implementations are not available until
subsequent chunks: exit code 3 and `status=not_implemented` are intentional.
No fake issue list or Codex quota data is returned.

The versioned data contracts in `gway_agent_ops.contracts` reserve
`budget.five_hour` and `budget.weekly` independently, each containing
`remaining_percent`, `resets_at`, `source`, `observed_at` and `available`.
Unavailable usage is represented as `null`, not zero. Issue rows include
`repository`, `number`, `title`, canonical `url`, `state`
(`open`, `sent`, or `attended`), cumulative `comments`, and `sent_at`.
Agent Ops will own actual providers and issue retrieval in later chunks.

### Codex plan and quota evidence

CLI and MCP status show one informational session event. The additive
`quota` object leaves plan and applicability unknown. The display index
binds to the private account digest and Codex bucket. Sparse observations
never fill in an older window or authorize work.

Use `agent quota-diagnostic --json` for a bounded, read-only full RPC.
Inspect the sanitized server version (null when unavailable), account match,
bucket, plan, observed durations, applicable windows and ordinary usage
controls. The supported fixture contract requires explicit `planType` on
the Codex bucket. Plus requires 300 and 10080 minutes in either order.
Pro and Pro Lite (`prolite` on Codex 0.179.0) require a single 10080-minute window. A non-applicable window has
`applicable=false`, `available=false` and null percentage and reset.
Missing entitlement, conflicting evidence and unknown durations defer work.
An exhausted or expired window needs fresh positive evidence. Credit balances
never grant permission. No command here enables metered usage.

Before rollout, verify the installed version and this contract in the
AgentOps runtime during an authorized read-only window. Keep only sanitized
diagnostics. Do not start a turn, sign in or copy raw provider data.

## A2.1: read-only adoption inspection

Run `agent adopt --check` (or `agent adopt --check --json`) to inspect
Codex executable availability, `CODEX_HOME` / `~/.codex` configuration
and auth-file **metadata**, and API-key presence without reading or printing
secrets. This command never provisions identity or copies files; regular
`agent adopt` still fails explicitly until A2.2. Adoption will create a
separate agent-owned configuration copy, not a live link.

## A2.2: copy-based provisioning

Run `agent adopt` to copy a small allowlist of Codex settings from
`CODEX_HOME` (default `~/.codex`) into
`~/.local/share/gway-agent-ops/codex-home`. No symlinks are installed.
Supported scalar settings are `model`, `model_reasoning_effort`,
`approval_policy`, and `sandbox_mode`; arbitrary hooks, MCP servers,
trust rules and external commands are deliberately excluded.

Authentication is **not** copied by default. Use `agent adopt --include-auth`
to copy an existing owner-only `auth.json` as a separate protected snapshot.
No environment API key is persisted. Identical files are left intact;
different existing files require explicit `--force`. Run
`agent adopt --check` for metadata-only inspection. Never run adoption
as root to provision another user's credentials.

## Worker-slot policy

AgentOps uses one owner-private host configuration for the actual count
reported by CLI/MCP/LCD and enforced by submission, dispatch, and resume.
The optional key `GWAY_AGENT_WORKER_SLOTS=8` in
`~/.config/gway-agent-ops/runtime.env` sets a reviewed integer limit 1–8;
an absent key keeps the historical CPU-based default (all but one logical
CPU, capped at three). A process environment variable cannot override this
shared policy. Invalid or insecure configuration fails closed. Adjust
only during an idle maintenance window after reviewing CPU, memory and
I/O capacity; this does not modify Remote's independent execution slots.

## A2.3: future runtime environment

`gway_agent_ops.runtime.runtime_context()` validates the adopted Codex
configuration directory and prepares an environment for future `agent issue`
execution. It requires private owner-owned directories and configuration,
rejects symlinked authentication, and passes only a short allowlist of
noncredential environment variables while setting `CODEX_HOME` to the
**copied agent configuration**. It performs no subprocess launch, network
access or automatic identity provisioning.

This is an environment boundary, **not an operating-system sandbox**:
invocations retain the permissions of the Linux account launching them.
The CLI/adopter should be invoked under the intended GWAY-001 user; Remote
must not receive credential files or inherit arbitrary command execution.
A2.4 will validate this environment end-to-end before Codex execution lands.

## A2.4: verify the copied agent runtime

Run `agent adopt --verify` or `agent adopt --verify --json` to check the
copied Codex configuration and optional credential file **without running
Codex, reading usage budgets, or calling GitHub**. This verifies private
permissions, parses the copied TOML and checks the JSON structure of existing
authentication. Auth values and detailed parsing failures never appear in
output. A missing credential is reported independently from configuration
readiness: some installations may use another supported authentication
mechanism in a later integration. Exit 0 means the copied configuration is
structurally ready; exit 1 indicates a missing/unsafe/invalid configuration.

Atomic adoption commits remain authoritative even if a previous process left
an incomplete `.agent-adopt-*.tmp` file. Verification ignores such temporary
files and never deletes them automatically.

## A3.2 — Timestamp-addressed invocation admission

The future `agent issue REF` command accepts `--at` with an ISO-8601
timestamp containing an explicit timezone. Android should freeze the value
when the operator presses Send and reuse it only for delivery retries.
A deliberate second Send uses a fresh timestamp. No `--resend` or UUID.

`gway_agent_ops.dispatch.admission(issue, at)` provides the building block:
a nonblocking cross-process `flock` single-execution lock and an fsynced,
append-only journal keyed by the pair `(issue, UTC timestamp)`. Duplicates
are rejected even after process restart; another issue with the same
timestamp is a distinct identity. The lock is held for the full context,
so future execution code must keep that context open through Codex
completion. It does not queue work. Timestamps are normalized to UTC, and
values more than five minutes in the future are rejected.

**A3.1 trust checking is not yet integrated.** The CLI remains a deliberate
`not_implemented` stub: no user-provided reference can write dispatch state
or launch Codex. Once trusted issue resolution is wired, the validated
canonical issue key will be supplied to the admission component.

## A3.1 — trusted issue lookup

`gway_agent_ops.github_issues.resolve(REF)` performs read-only GitHub API
lookup via the installed `gh` CLI against any repository already accessible
to that identity. No repository allowlist is required. Only open GitHub
**issues** authored by `arthexis` pass validation. Pull requests, closed issues, mismatches
and unavailable GitHub authentication fail closed. Only a canonical issue
object is returned; the untrusted title/body must be treated as task data,
never shell arguments.

A3.1 deliberately does **not** invoke Codex, create a dispatch record, or
route an untrusted issue through `agent issue`. Integration follows once
trusted issue resolution and execution admission are connected. Future
agent execution must use the copied agent-owned authentication environment
rather than passing Android/Remote credentials.

## A3.3 — One-shot Codex execution

`agent issue OWNER/REPO#NUMBER [--at UTC_TIMESTAMP] [--json]` now
resolves and validates the GitHub issue, acquires the A3.2 single-agent
execution lock, and runs one bounded `codex exec` subprocess. Configure
`GWAY_AGENT_WORKSPACE_ROOT`; existing checkouts must live at
`WORKSPACE_ROOT/OWNER/REPO`. No arbitrary working directory may be supplied
by a remotely submitted issue. Use `agent adopt --include-auth` to prepare
an agent-owned Codex login before starting. Environment variables containing
operator tokens are not passed into Codex.

The subprocess receives issue text on stdin and is given up to 30 minutes by
default. The lock is retained throughout its lifetime; concurrent invocations
return `busy` without queuing. Each fresh operator submission uses a new
UTC timestamp; delivery retries reuse the frozen value. Dispatch identity
is durable across restarts. stdout/stderr from Codex are **never returned to
Remote** because they can contain credentials or unexpected data. Output
contains the exit code and issue body fingerprint; a zero exit code is **not
a claim that the issue was successfully resolved**.

**Important:** GitHub result comments and crash recovery belong to A3.4;
there is no automatic report yet. This A3.3 implementation runs
synchronously from the invoking process; safe detached Remote invocation is
part of the later transport integration. This is not a daemon or scheduler.

## A3.4 — GitHub comments and recovery

Execution now persists a minimal report in a protected, fsynced local
outbox before sending a GitHub issue comment. The report contains only the
canonical issue, frozen dispatch timestamp, process exit code and an
idempotency marker; it never includes Codex stdout, stderr, prompts or
credential contents. GitHub comments report that Codex finished, failed,
or was interrupted, **not** whether the issue was solved.

A failed GitHub request retains the report for later delivery. The next
`agent issue` attempts delivery via the authenticated GitHub CLI. Repeating
a report checks for an existing marker in issue comments before posting,
and keeps a durable local delivered acknowledgment. Interrupted accepted
invocations are reconstructed from the dispatch journal under the
exclusive lock on the next invocation, without rerunning Codex.

This is intentionally best-effort crash recovery: a host that never
executes another Agent Ops command cannot send a pending comment by
itself, because there is no persistent daemon or scheduler. A3.5 will
expose and test read-only reporting/issue projections.

## A3.5 — Issue list projection

`agent issues --json` uses bounded GitHub search to list open issues
created by `arthexis` across accessible repositories, regardless of labels.
Closed issues, pull requests and other authors are excluded.
GitHub listing failures return an error rather than a misleading partial
success.

The response uses the versioned CLI envelope and an `issues` array with
title, URL, repository, issue number, cumulative comment count, latest send
timestamp, and projection state: `open` (no accepted send), `sent` (no
newer comment than the last accepted send), or `attended` (comment count
greater than that send's stored baseline). A new accepted dispatch resets
the baseline. Older dispatch records missing a comment baseline remain
`sent` rather than guessing that they have been attended.

This projection reflects **comments**, not verified issue completion.
The command is read-only and does not launch Codex or deliver pending
reports. Field validation on GWAY-001 and remote Android integration remain
separate follow-up work.

## S4 — Supported Codex sound notification adoption

For Codex `/voice` device-stage failures on the affected ALSA PulseAudio
plugin, see the [local workaround and removal procedure](docs/codex-voice-alsa.md).

Use `agent adopt --with-sound` to add an opt-in, copied root-level
`notify = ["agent", "notify"]` setting to the **agent-owned** Codex
configuration, while preserving the existing allowlisted preferences.
Re-running the same adoption is idempotent; changes require `--force`.

Codex passes one JSON argument to `agent notify`. The adapter handles
only the documented external `agent-turn-complete` notification and
calls `/usr/local/bin/sound --event Stop --source codex`; it does not
forward prompts, output or arbitrary JSON fields. Unsupported types are
ignored, and sound hardware failure is nonfatal. This is independent of
the TUI notification settings. Other lifecycle event names previously
considered (SessionStart, PermissionRequest, etc.) are not assumed to be
supported by Codex's external notify API. Verify the installed Codex
version and event behavior during S5 field validation.

## S5 — GWAY-001 sound field verification

Before checking audio hardware, update `gway-lcd-sound` and `gway-agent-ops`
on GWAY-001 using their supported installation/deployment procedures.
Do not modify the operator's `~/.codex` manually.

1. **Sound mappings:** run `sound --resolve --event Stop --source codex`
   and confirm sound `ok`. Run `sound --resolve --event disconnected
   --source wifi` and confirm `warning`.
2. **Motif sequence:** with sound unmuted, run `sound --event SessionStart
   --source codex`, then `sound --event Stop --source codex` within
   45 seconds. The first should include Codex motif, the second should
   play only its event sound. Switch to `sound --event disconnected
   --source wifi`; then return to Codex to confirm motif reannouncement.
   Repeat Codex after over 45 seconds to confirm expiry.
3. **Adoption:** run `agent adopt --with-sound --verify` only as
   independent commands (`agent adopt --with-sound`, then
   `agent adopt --verify`). Confirm the agent-owned `config.toml`
   contains exactly one `notify = ["agent", "notify"]` and the
   operator config remains unchanged.
4. **Notify adapter:** invoke `agent notify '{"type":"agent-turn-complete"}'`
   and verify the expected sound event. Run an actual Codex turn under
   the agent-owned `CODEX_HOME` and verify Codex invokes notification
   after completion. Observe that unknown types do not play.
5. **Resilience:** verify muted GPIO, missing sound binary, interrupted
   playback, rapid concurrent emitters and existing direct `sound ok`
   remain safe. Collect diagnostic results *without* copying prompts,
   auth files, or user content.

Automated tests cannot prove physical GPIO/audio or a specific installed
Codex version's support for `notify`. Record those observations in
the dedicated S5 field issue before marking this stage complete.

### Immutable release cleanup

The release owner can inspect prior releases without changing services or persistent data:

```sh
sh ./deploy.sh --prune
sh ./deploy.sh --prune --json
sh ./deploy.sh --prune --apply
```

Dry-run is the default; `--apply` is an explicit destructive operation. Only owner-managed
immutable release directories are candidates; `current`, the available `previous` rollback
pointer, and installed CLI references are preserved. Unknown names, unsafe symlinks,
lock contention and excessive candidate counts block cleanup. Apply uses the same
deployment lock and rechecks each candidate before removal.

The installation receipt reports `prune_enabled` using the same persisted evidence as
the retention preview. A failed history write leaves the accepted installation active
and reports false. Missing or ambiguous history, a latest verification that does not
match the active CLI and release, or an unverified rollback directory blocks cleanup.
Only inactive releases matching a recorded SHA, device and inode are eligible.
Replaced directories and releases outside the last 32 verification records appear
as protected (`unverified`). Review them separately. An enabled receipt does not
imply there are candidates or authorize automatic deletion.

No database, credentials,
shared dependencies or system services are removed, and deployment never prunes automatically.

## Node-owned MCP provider discovery

The immutable release now installs `bin/agent-mcp`, exposing the read-only MCP
stdio provider. After deploying an approved release, the node's administrative
Ansible convergence publishes a root-owned `/etc/gway-mcp-providers/agentops.json`
manifest with the release SHA and executable path. The presence of that manifest
in the installation directory is sufficient for automatic discovery: no manual
approval, tool catalog maintenance, or Watchtower configuration is required.

Inspect a pinned installation or the base fields expected in the active registry:

```sh
release="$HOME/.local/share/gway-agent-ops/releases/$APPROVED_SHA"
python3 -m gway_agent_ops.mcp_manifest --release "$release"
python3 -m gway_agent_ops.mcp_manifest --release "$release" --active
```

The first command reports the immutable executable. The second requires
`current` to resolve to that release and reports the stable launcher in both
`executable` and `argv`. Both commands are read-only. Neither inspects the
root-owned manifest, includes its broker pin or proves live MCP health.

Installation and declaration refresh share one local Ansible entry point,
`ansible/publish-mcp.yml`. It statically imports release and broker validation,
manifest inspection, snapshot preparation, publication, live verification and
rollback from `ansible/tasks/`. Keep that directory flat and limited to tracked
tasks. The installer checks its inventory and contents before activation and
again before publication. A declaration refresh checks the approved broker
target. Older standalone playbooks have no task directory.

An ordinary checkout preserves the broker pin. A guarded refresh requires the
approved target checkout, the prior manifest checksum and live verification of the active SHA.
The playbook derives the owner home from `agentops_checkout_owner` (default
`arthe`) and uses `agentops_install_root` for releases, current and checkouts.
The executable must belong to the configured owner. The registry defaults to
`/etc/gway-mcp-providers` and is independent of the owner home.

When the trusted manifest already matches the desired JSON and root group,
Ansible skips snapshot creation and manifest writes. It still checks the
manifest readback, the guarded refresh checksum when supplied, and the live
MCP session requested by the installer. Failure on this path leaves the
existing manifest untouched.

Before changing an existing manifest, Ansible checks the private rollback copy against the original
bytes. A preparation failure discards the temporary copy without writing to the
registry entry. After publication, the complete readback must match the desired
document. A failed verification restores the original bytes or removes the new
entry on first installation. If restoration fails, the backup remains for recovery.

Reconciliation independently opens a new MCP session and checks initialization
and ping against the active revision.

## Repository-agnostic AgentOps issue handling (#75; pending acceptance)

AgentOps can preview and request issues from **any GitHub repository accessible to
its existing authenticated `gh` identity**, without enrolling each repository.
The old `GWAY_AGENT_ALLOWED_REPOS` setting is retained as a compatibility-only
configuration key and **ignored for issue admission**. This does not grant
new GitHub permissions or make a repository a deployment target. The
`gway-remote deploy-targets` registry stays independent and restricted.

An issue is trusted only when it is a real open GitHub **issue** (not a PR)
with canonical identity, created by `arthexis`, ; manual execution requires no node label. Preview does no execution.
`submit` requires an authorized operator call with `gway:execute`, fresh
revalidation, a frozen UTC identity, and the existing one-at-a-time durable
admission. `READ-ONLY DEFAULT` remains active. Neither repository access nor
an issue body grants permissions to write or deploy; task-level authorization,
existing Codex sandbox and approval settings still apply.

Execution/audit require a pre-existing checkout under the private
`GWAY_AGENT_WORKSPACE_ROOT/OWNER/REPO`, never an arbitrary path from an
issue body. There is deliberately **no implicit clone** or credential
installation: a missing or unsafe checkout fails closed and must be provisioned
separately through approved workspace setup. Preview works without checkout.

The MCP/CLI issue list performs bounded GitHub-wide search for trusted open issues from `arthexis`; automatic pickup searches only the exact installed node label. The search is at most 3 pages of 100 issues, and rejects
incomplete results instead of representing a partial list as complete. A
search result never authorizes execution; `submit` re-fetches the issue.

Acceptance target: `agentops__preview` for
`arthexis/ocpp-reports#211` succeeds with no allowlist. This code change
does **not** run that issue, deploy Reports, change authentication or reach
production. PR Ready/merge and AgentOps runtime deployment need separate
approval.


## Deferred one-shot scheduling (issue #80, Draft / opt-in)

This feature is **not enabled automatically** by installation or issue discovery.
Scheduling persists a one-shot job in the owner-private AgentOps SQLite ledger
(`GWAY_AGENT_LEDGER_PATH` or `~/.local/state/gway-agent-ops/tasks.sqlite3`).
It does not invoke Codex when a schedule is created.

```sh
agent schedule arthexis/ocpp-csms#355 --run-at 2026-11-20T16:00:00-06:00 --json
agent schedule-list --json
agent schedule-show SCHEDULE_ID --json
agent schedule-cancel SCHEDULE_ID --json
# Explicit opt-in scheduler pass only (not run by discovery):
agent schedule-tick --json
```

Schedule list and detail include a read-only `execution_state` projection for
submitted schedules when execution evidence is available. The original schedule
state remains unchanged; `unavailable` means the evidence could not be verified.
An execution state does not by itself establish issue completion.

The dedicated MCP tools are `schedule` and `schedule_cancel` (execute scope),
and `scheduled_list` and `scheduled_get` (read scope).
The caller must enforce `gway:execute` for write tools. AgentOps keeps the
existing trusted issue and approval gates (routing labels are optional); a schedule does not grant any
production deploy or privileged host authorization. Only owner-managed
`gway-001` is an initial eligible controller.

Only timezone-qualified ISO-8601 instants within 90 days are accepted.
`--run-at` specifies **not-before** scheduling, distinct from the frozen
dispatch identity `--at`. Actual start may be later if unavailable.
At due time, a scheduler tick records a durable `claimed` state **before**
any external call, revalidates live issue trust, and submits through the
existing one-shot nonblocking dispatcher only after a fresh, positive
observation of every applicable Codex quota window. Interrupted claims, revoked trust
and uncertain launches are **not automatically retried**; inspect receipts
before scheduling a new invocation. Definitive busy and quota deferrals
are retried as described below. Cancellation only applies
before claim and cannot stop Codex after dispatch.

**Deployment gate:** Do not enable `schedule-tick` automatically from the
read-only `discover-worker`. A separately approved, AgentOps-owned user timer
or service must explicitly invoke it after field validation; the canonical installer stages the user unit files but does **not** reload,
enable or start them. No autonomous time-based execution occurs until the
operator deliberately activates the timer.


### Optional owner user timer (installed as files, disabled by default)

The repository contains systemd user units in
`packaging/systemd/gway-agent-ops-scheduler.service` and
`packaging/systemd/gway-agent-ops-scheduler.timer`. They run the dedicated
`agent schedule-tick` every minute, separately from read-only discovery.
The canonical installer stages these unit files idempotently in the same
installation user's `~/.config/systemd/user/`, but **never** reloads systemd,
enables or starts the timer. After separate approval and verification on the
owner node, an operator may reload the user manager and explicitly enable
the timer. Do not perform
this activation on Watchtower or satellites. This Draft changes no running
services.

### Durable report delivery

The same canonical installer stages `gway-agent-report.service` and
`gway-agent-report.timer` from `systemd/` into the owner's user unit
directory. Unit publication is idempotent; a failed release or MCP publication
restores the previous unit files (including absent files). No unit is enabled
or started by installation. After verification on the authorized owner node,
activate the outbox-only timer explicitly:

```sh
systemctl --user daemon-reload
systemctl --user enable --now gway-agent-report.timer
```

The timer retries queued reports every five minutes using the existing bounded
`agent report --json` outbox, including older pending reports. It checks
GitHub delivery markers and does not invoke Codex, submit issues, or repeat
inference. No new credentials or permissions are required. Inspect pending
reports before activation; disable the timer independently if delivery needs
to be paused. Do not enable the scheduler as part of report activation.

For transport retries, preserve the exact frozen `--at` identity supplied
at the first schedule request. A deliberate new scheduling action uses a
new timestamp. The scheduler does not resubmit ambiguous/claimed work.


### Scheduling authorization and recovery (issue #80)

Scheduling is denied unless the existing private `TaskLedger` contains the
canonical issue in state `approved` with a durable operator `approve` event.
The event ID is bound to the schedule. Both due-time claim and immediate
pre-dispatch checks require that *same* approval generation; a veto,
withdrawal, or approval after revocation cannot revive an old schedule.
The normal GitHub open/trusted-creator gates still
apply. Scheduling does **not** authorize an external production deployment.

Use the canonical `GWAY_AGENT_LEDGER_PATH` when configured. Schedule list/get
open the ledger read-only and do not create files, run DDL, or change its
mode; schedule creation and scheduler ticks own schema migrations.
The scheduler can defer a definitive `busy` response for two minutes, at most
six times. Missing, stale or exhausted quota is a pre-dispatch deferral,
not a dispatch failure: the native scheduler uses the existing app-server
rate-limit probe, preserves the approved identity in SQLite and rechecks
no sooner than five minutes, for up to 24 hours after the due instant.
The ledger exposes the reason, first deferral, retry count and next attempt;
expiry blocks the schedule. All applicable windows must be freshly observed and
positive, including after a reset. It never retries unknown/ambiguous
launches or claims left unresolved by a crash. Operator reconciliation
remains necessary.

Use the native schedule for future one-shots rather than a chat automation
that calls submit once and disappears after a blocked preflight. The frozen
identity is not the submission time. New observations preserve actual
submitted, accepted, execution started, terminal-recorded and delivered
UTC timestamps where available, plus source and trigger. Existing records
without those fields remain unknown; no historical timestamps are invented.
A native scheduler launch is source=scheduled/trigger=scheduler-due; an
explicit federated submit is source=remote-api/trigger=mcp-submit.

**Federated OAuth admission:** the MCP write-tool annotations are only
classification metadata, **not an authorization check by themselves**.
GWay Remote must demonstrate denial of `schedule`/`schedule_cancel`
with `gway:read` and dispatch only with `gway:execute`, at its provider
authorization boundary, before rollout. The systemd timer remains opt-in;
do not enable it until this check and owner runtime environment are verified.

## Local execution history

Use `agent history` to list accepted local Agent Ops executions, newest first.
`agent history --limit 3` limits the results; `agent history --limit 3 --json`
returns a versioned JSON envelope. This reads the local dispatch and report
journals without contacting GitHub or starting work. The recorded process state
and report delivery do not establish that the issue was resolved. This is
separate from `agent tasks`, cloud executions and other nodes.


## Recurring issue schedules (issue #93; operator opt-in)

This extends the existing one-shot scheduler without changing its
`schedule`/`schedule-tick` contract. A recurring definition is **paused by
default** and can do no work until the installation operator explicitly
activates it. Existing installations do not acquire active recurring work on
upgrade. This feature is code-only until a separately accepted deployment.

```sh
# Fixed issue, hourly while open (bounded by --max-runs and no-progress limit):
agent schedule-recurring arthexis/ocpp-csms#346 --every 1h --until closed --max-runs 20 --json

# Repository-scoped discovery of future matching issues:
agent schedule-recurring arthexis/ocpp-csms --title-prefix '[auto-fix]' --every 6h --until closed --json
# Conservative, anchored regex without groups/alternation:
agent schedule-recurring arthexis/ocpp-csms --title-regex '^\[auto-fix\]\s+' --every 1h --until closed --json

agent recurring-list --json
agent recurring-show DEFINITION_ID --json
agent recurring-resume DEFINITION_ID --json  # explicit opt-in only
agent recurring-pause DEFINITION_ID --json
agent recurring-cancel DEFINITION_ID --json
```

MCP equivalents are `recurring_create`, `recurring_list`,
`recurring_get`, `recurring_pause`, `recurring_resume` and
`recurring_cancel`. The gateway must enforce `gway:execute` for creation,
pause, resume and cancel, and may serve list/get with `gway:read`.
The provider's `readOnlyHint` is classification metadata, not an OAuth
authorization boundary. No bearer token or request scope is obtained from
the issue body.

**Authorization and lifecycle:** A recurring definition never creates
per-issue operator approvals. Every matching issue still needs its own
existing `approved` task-ledger state, current operator approval event,
fresh trusted GitHub identity and an available, non-exhausted current Codex
budget before an invocation is claimed. New matches from a selector are
not implicitly authorized. A fixed definition completes when its issue is
closed; a title-selector definition keeps discovering until explicitly
cancelled. Closed selector matches are completed and do not auto-restart
on reopening. A completed fixed issue can only be rearmed by an explicit
operator `recurring-resume` after reopening.

Each active tick enumerates bounded, fully fetched issue pages (maximum 3),
at most 50 candidate issues per definition, 8 definitions, and 2 requests
per tick. GitHub outages, ambiguous pagination, missing/expired budgets or
revoked approval do not authorize dispatch. Every successful request has
a unique frozen UTC identity, a durable claim and an event trail in the
private existing SQLite ledger; no second dispatch is attempted while the
prior identity is unresolved. A definitive `busy` response is deferred
using that **same** frozen identity. A claim lost to a crash, an uncertain
launch or mismatched identity remains blocked for operator reconciliation:
it is never automatically retried with a new timestamp.

Terminal result processing requires delivered findings before another
successful Codex invocation may be scheduled. Per-issue max runs
(default 100) and consecutive unchanged issue-title/body limit
(default 3) pause the issue to avoid unbounded no-progress loops.
A Codex exit code 0 does **not** prove host changes, successful deployment
or issue resolution. No issue is auto-closed.

**Deployment safety:** The activated `gway-agent-ops-scheduler.timer`
continues using `agent schedule-tick`. It can evaluate recurring policies
only after the approved code is deployed and definitions are explicitly
resumed. Do not activate new recurring definitions on a production node
without separate operator authorization. Restart/crash-safety tests and
local CLI/MCP tests do not certify a live GitHub + Codex recurring run.

### Review local AgentOps Codex sessions

Run `python3 scripts/review_agent_sessions.py` (or add `--json`) to inventory
unarchived local Codex sessions whose initial prompt identifies an AgentOps
trusted issue. The read-only report compares issue states, local AgentOps
history and current reservations. It does not archive or mutate sessions.
The current Codex index schema and `agent`, `gh`, and GitHub access are
required; the report marks unavailable evidence as unknown. Execution history
is limited to 1,000 entries. A nearby invocation timestamp is only a possible
match and does not establish thread identity or completion.

Before archiving, inspect the exact Codex thread, its latest turn and
unarchived descendants, the current issue and AgentOps reservations. Use a
supported Codex archive interface, preserve history, and never interrupt
active work. Closed issues and terminal AgentOps receipts do not alone establish
that a thread or its administrative outcome is complete. The inventory covers
only the local index and the recognized trusted-issue prompt, not other Codex
homes, hosts, providers or prompt formats.

### Reconcile existing task ledger entries

Run `agent reconcile-tick --json` as the installation user. This verifies
existing requested/approved entries against live GitHub; it neither discovers
new tasks nor dispatches agents. A failed verification preserves the record.
Discovery ticks also reconcile existing entries even when search fails.

For periodic reconciliation, explicitly install the two
`packaging/systemd/gway-agent-ops-reconcile.*` files in
`~/.config/systemd/user/`, run `systemctl --user daemon-reload`, then
`systemctl --user enable --now gway-agent-ops-reconcile.timer`.
This is independent of the scheduler and discovery worker. Inspect timer
status and next due time with `systemctl --user list-timers`; inspect
`journalctl --user -u gway-agent-ops-reconcile.service` for timestamped
JSON outcomes, including the last successful (status ok) run retained in
the journal. A degraded run exits nonzero and reports verification failures;
journal retention bounds historical visibility. Disable with
`systemctl --user disable --now gway-agent-ops-reconcile.timer`.


### Activity Feed publisher policy
The opt-in file `~/.config/gway-agent-ops/activity-feed.enabled` (mode 0600,
content `enabled`) or the existing environment opt-in enables the hook only
for repositories listed in `~/.config/gway-agent-ops/activity-feed.repositories`.
The owner-private regular file must contain 1–32 exact owner/repository names,
one per line, no wildcard, no duplicate and no empty entries. Missing or
invalid policy denies all publication, including environment opt-in. Match the
Watchtower-issued grant explicitly; never infer broader authorization from
GitHub access. No work or state transition is triggered by the publisher.

### Daily MCP control-path assessment and emergency recovery (#114)

The daily audit consumes the existing independent GWay Remote external monitor's
root-owned sanitized status projection. It rejects stale, unsafe or invalid
records. It does not read the monitor's OAuth credential. The projection checks
public MCP initialization, catalog/scopes, provider reads and execution preview.
A separate explicitly approved execute probe identity, supplied only as a private
`~/.config/gway-agent-ops/mcp-health-execute.token`, can exercise the real
node_exec and node_result path with a unique nonce and fixed harmless command.
Do not reuse the cloud operator credential or expand the existing read grant.
Without a separately approved identity the execute path is reported unverified.
A synthetic node-side probe never attests an actual ChatGPT client session.

Recovery is refused for missing credentials, expected auth denial, isolated
provider failures, stale samples, or ambiguous execution rejection. Two distinct
failed external samples, repeated execution-path failure, independent local
fault evidence and idle admission are required. A root-owned policy pins a
fixed reviewed recovery executable by SHA256 and the installed runtime revision.
Its transient systemd unit has a fixed runtime and cgroup termination boundary.
The local ledger claims the episode before any effect; uncertain attempts are
not replayed, including across days. A healthy public read and execution probe
clears the episode. Attempts retain sanitized before/after evidence. See GWay
Remote's `docs/operations/mcp-health.md` for the disabled-by-default provisioning
procedure and supported service-start/rollback recipe. No novel arbitrary code
repair, credential mutation, or charging changes are authorized by that recipe.

### Protected execution probe and independent recovery evidence

Daily health consumes `/var/lib/gway-mcp-execution-health/status.json` from the
root-managed purpose-exclusive probe helper, never a raw MCP token. Missing,
stale or unauthorized evidence is unverified. Emergency repair requires an
independent signed complete cloud route inventory sampled within five minutes:
`/var/lib/gway-mcp-cloud-repair/status.json` and pinned root-owned
`/etc/gway-remote/cloud-repair-monitor.pub` (Ed25519 PEM). Schema 1 includes
`sample_at`, `source: independent_cloud_monitor`, `complete: true`, `routes`
with watchtower_deployment, github_workflow and alternate_node_control states
(available/blocked/unverified), and base64 `signature` over canonical sorted
compact ASCII JSON without signature. These are the initially selected routes;
the independent monitor must attest the inventory is complete. Available or
unknown routes, invalid signature or missing key prevent repair. No signer or
producer is installed by this PR. Require distinct execution and route samples;
when both read paths are failed their samples must also advance. Read-healthy,
typed execute failure qualifies only with all independent routes blocked and
proven local fault. 17.5-minute sample separation fits the existing 30-minute
budget. Cached post-repair failure is not restoration; later healthy evidence
clears the episode. Recovery remains disabled pending controlled acceptance.


## Automatic node assignment (#126)

The exact issue label `gway-NNN` means automatic pickup by that node only.
`on-hold` suppresses new automatic pickup; it does not interrupt an accepted
worker or revoke separately authorized manual execution. No label is required
for preview, submit, direct execution or explicit fixed schedules. Neither
legacy discovery nor a workflow may attach a node label as descriptive
metadata or as a prerequisite to manual dispatch. Runner labels and device
identities are unrelated. Do not bulk migrate historical issue labels.

The existing one-minute scheduler processes one bounded round-robin candidate
per tick after the established schedule/recurrence/daily-health work. Both
Codex quota windows are read from the installed app-server using the existing
protected runtime; exhausted or unavailable budget records a durable deferral.
A reset timestamp alone is not proof of available quota. The stable GitHub
label-event ID and the frozen dispatch timestamp bind claims and receipts.
Only a definitive non-launch result permits retry. Existing local manual
history, explicit approvals/schedules, active recurrence and maintenance
block automatic claims. Historical assignment to another node blocks pickup
pending independent reconciliation; this is not a cross-node shared lock.

Commands (read-only):
```sh
agent pickup-preview --json
agent pickup-status --json
agent status --json
```

Deployment leaves pickup disabled. Absence of the owner-only 0600
`~/.config/gway-agent-ops/pickup.json` means disabled. Initial controlled
activation is restricted to gway-001. After a reviewed cutover, the owner can
stage a mode `canary` configuration with exactly the keys `schema` (1),
`node`, `mode`, `cutover` (UTC instant before the new assignment),
`issue` (canonical ref) and `generation` (string GitHub labeled-event ID).
Use one explicitly authorized harmless issue, fresh label, and independently
verify the real terminal delivered receipt, hold behavior, quota deferral and
duplicate protection. Do not arm an existing historic assignment.

Mode `enabled` replaces `issue`/`generation` with `canary_issue` and
`canary_generation`; the scheduler requires the actual matching successful
delivered receipt before any general pickup. Do not enable until the canary,
legacy producers, deployment convergence and cross-node/independent manual
coordination have been reviewed. Other nodes remain disabled until separately
accepted. Removing the config stops new automatic claims without cancelling
in-flight work. Never use a new timestamp to replay an uncertain invocation.
# Spare budget estimate

`agent spare-budget --json` is a read-only forecast, not permission to dispatch.
It reads fresh quota for the Agent Ops runtime account and returns `data.spare`
and a reason. Without all four calibrated inputs it returns false with
`calibration_required`. For example (illustrative numbers, not measurements):

```sh
agent spare-budget --normal-weekly-per-hour 0.5 --task-weekly-percent 3 \
  --task-five-hour-percent 10 --task-minutes 30 --json
```

An operator-owned mode 0600 JSON file can hold the six numeric calibration
fields (`normal_weekly_per_hour`, `task_weekly_percent`,
`task_five_hour_percent`, `task_minutes`, `weekly_reserve`, and
`five_hour_reserve`). Supply it with `agent spare-budget --profile PATH --json`.
Do not combine a profile with individual estimate flags.
Weekly-only profiles can omit both five-hour fields. A verified Pro or Pro Lite read
uses only the weekly reserve and reset and skips the short-window scenario.
Plus still requires both task costs.

Calibrate normal weekly percentage points per hour from representative account
history, and use conservative per-task cost and duration estimates measured in
each window separately. Defaults reserve 10 weekly and 20 five-hour percentage
points; override with `--weekly-reserve` and `--five-hour-reserve`. Forecast
normal demand to the current weekly reset, subtract it and the reserve from
weekly remaining, then require enough surplus and five-hour headroom for a task.
Tasks crossing either reset, stale or unavailable observations, and missing
calibration fail closed. Reset timestamps do not prove future replenishment.
Percentages have different denominators and are never converted or added.
The result also projects sequential task slots in the current and subsequent
five-hour windows until the weekly reset. Future windows starting at 100% are
a hypothetical planning scenario, not observed or guaranteed quota. Capacity
is expressed in weekly percentage points using the independently calibrated
per-task weekly cost; it does not subtract future normal five-hour usage beyond
the configured per-window reserve. The at-risk-if-deferred figure estimates
weekly surplus exceeding all future task capacity, so it is optimistic about
future availability. The current boolean still requires a fresh reading and
one task fitting before either reset. A new reading is required after each reset.
Concurrent or external use and changing task costs can invalidate the estimate;
re-read immediately before any separate admission decision. This command does
not collect history, enforce spending, schedule tasks, or enable pickup.

## Owner-authorized self-selecting task

On gway-001, `agent self-select-create --json` creates this independent schedule
paused. `agent self-select-resume --json` starts its four-hour cadence; it does
not run a backlog. `agent self-select-status --json` displays its current claim
and the private spare-budget calibration. `agent self-select-preview --json`
performs quota and discovery checks without claiming or launching work.
`agent self-select-pause --json` stops new scheduled claims; `agent
self-select-cancel --json` permanently cancels that definition. These controls
do not interrupt a task already accepted by Agent Ops.

Each due slot checks the calibrated spare budget, local capacity and maintenance
state, then searches active `arthexis` repositories for open issues and PRs
untouched for at least three hours. Priority labels influence ranking; within
each class the most recently updated eligible item is preferred. Hold labels
exclude candidates. Draft PRs remain eligible for work but are never merged by
this task. Open items with recently updated cross-referenced work are deferred.
The selected target and budget are fetched again before submission.
The agent must inspect current comments and related work, respect owner holds,
and use an isolated worktree for a PR. It may make local changes and run tests;
it is instructed not to push, merge, close or deploy.

The existing submission and Watchtower reservation gates remain in force. A
durable claim holds one target and timestamp; a definitive busy response may be
retried with that same identity, but an uncertain launch is never retried. An
unresolved claim blocks later slots until reconciliation. Task output is kept
in the private local Agent Ops report store, not posted to GitHub. Use `agent
observe OWNER/REPO#NUMBER --at TIMESTAMP --json` with the identity in status
to read the observed local outcome. The budget is a forecast based on the
operator's provisional profile, not a spending limit; a new live observation
is required immediately before each submission. Schedule activation does not
prove a real run has been accepted or completed.

### Adaptive quota forecast (shadow only)

While the self-select schedule is active, its existing scheduler records at most
one private, account-wide quota observation per 55 minutes. Unavailable reads
retry no more often than every 10 minutes. Samples contain timestamps, remaining
percentages and reset times; they contain no prompts, raw account identifiers or
credentials. A private hash of the runtime's account identifier partitions
observations across accounts and survives ordinary token refreshes; it is not
proof that all account activity is visible. Samples
and read-attempt records older than 35 days are pruned on successful collection.

`agent self-select-status --json` and `agent self-select-preview --json` report
the fixed estimate alongside `adaptive_shadow`. After at least 48 valid hourly
intervals in the last seven days across three local dates and a recent sample,
the shadow model projects local weekday/weekend and four-hour usage buckets.
It uses a recency-weighted upper quartile, a baseline weight that decreases
gradually with history, and a near-term adjustment for recent heavy use. Missing
or reset-crossing intervals are excluded. These account-wide observations
include all usage and cannot reliably distinguish manual from automatic work.

When a self-selected task is accepted and later observed terminal, the scheduler
attempts private pre- and post-task snapshots and records process duration when
available. Deltas are labelled unverified and are not used to recalibrate task
costs: another client may have used quota at the same time. The adaptive result
is for comparison only; dispatch continues to use the fixed profile and its
existing reserves and fresh-quota gates. Cold start or telemetry errors never
enable a task. No live task is needed merely to collect hourly observations.

### Codex voice session

`agent voice toggle` starts or stops Codex's built-in live voice in a dedicated
local tmux session. Voice is conversational: Codex can respond and start work
while listening, without waiting for the next toggle. It uses the invoking user's
Codex authentication and settings. It requires `tmux` and `codex` on PATH.

Run `agent voice setup` once to build a user-local runtime under
`~/.local/share/gway-agent-ops/voice-runtime`. It downloads hash-verified ALSA
plugins 1.2.7.1 source, builds a corrected Pulse PCM plugin, and copies the
current standalone Codex package. Its helper alone uses the corrected plugin.
Setup requires a C compiler and ALSA and Pulse development headers; it does not
install packages or change system audio. A different Codex or ALSA release is rejected until the runtime is refreshed.
Close all dedicated voice tmux sessions, then run `agent voice setup --refresh`;
the previous runtime is retained as a backup. The workaround is limited to the
tested ALSA plugin version 1.2.7.1. Existing voice sessions
using another executable are never controlled by this helper.

Run `agent voice start`, then `agent voice stop`, to test manually. Use
`agent voice status` to check the voice panel and
`tmux -L gway-agent-voice attach -t voice` to view the session (detach with
Ctrl-b, d). The same session accepts English and Spanish.
The session persists after voice stops. On first creation `--thread UUID`, or
`CODEX_THREAD_ID` if present, resumes that thread; otherwise Codex
starts a new session. An RFID service normally has no current thread context.
An existing dedicated session is reused; the helper will not inject a slash
command into a nonempty composer. Bind a card to `agent voice toggle` only after
manual acceptance using the local RFID command queue.
### Readiness in a worker context

Run `agent readiness --json` as the intended worker identity in its actual
execution environment. It checks launch prerequisites, private Codex
configuration and authentication presence, executable availability, GitHub CLI
authentication status, and the local registry's freshness without dispatching
an issue or creating a ledger. It reports the calling process context only;
running it from an interactive shell does not establish the environment or
success of a separate transient worker. GitHub authentication status is not a
repository access check, and this command never runs Codex or tests a checkout.

### Named interactive Codex terminals

`agent terminal open NAME [--thread UUID]` creates and attaches to a named tmux
session running Codex, or attaches to an existing named session. Run it from an
interactive SSH terminal or Raspberry Pi Connect remote shell. Detach with
Ctrl-B, D; reconnect with `agent terminal open NAME`. To continue a particular
conversation, supply its thread UUID on the first open. A session already
running cannot be rebound with `--thread`. The shell and Codex process run on
this GWAY host; their environment and working directory come from the tmux
server and session at creation. This does not move an already running CLI.

`agent terminal active` reports the most recently active attached managed
terminal. It uses tmux client input activity; it cannot tell which SSH window
or browser tab is visible. Detached terminals are excluded, and if two
sessions share the latest timestamp, specify a name instead.

`agent terminal send /voice` selects that terminal and submits the slash
command. Use `agent terminal send NAME /voice` to choose a particular terminal,
or another single slash command with simple arguments, for example
`agent terminal send '/voice stop'`. It requires a pane whose
foreground command is Codex, checks the visible composer is empty and Codex is
not visibly working, then verifies the typed command before pressing Enter.
These screen-based checks are best effort: another client typing concurrently
can race them. Stop typing during an external trigger. The sender reports
submission only, not that the requested operation succeeded. Choose distinct
names when multiple terminals are open. This interface does not itself bind a
physical button or alter the separate `agent voice` session.

`agent terminal voice [NAME]` uses Codex's native F8 voice shortcut without
editing the composer, and reports success only after the voice panel says it
is listening. It refuses to toggle an existing call. It selects the latest
attached session if NAME is omitted. A custom or conflicting Codex F8 binding
may prevent startup. F8 during a native question and voice-to-question response
semantics require separate acceptance testing; do not infer a question was
answered from a listening indicator.

For RPi Connect's login shell, `agent terminal rpi-install` adds an idempotent
origin-gated block to `~/.profile`, preserving a private backup. It refuses if
`.bash_profile` or `.bash_login` takes precedence. A new interactive shell
started directly by `rpi-connectd` attaches session `desk` (override with
`GWAY_RPI_TERMINAL_NAME`); if attaching fails or the user detaches, the normal
shell remains available. SSH and nested tmux shells do not auto-attach. Set
`GWAY_RPI_TERMINAL_SKIP=1` before login to skip. This does not change the current
shell or prove an RPi Connect browser session has been exercised. To undo,
remove only the block between `BEGIN GWAY RPI CONNECT TERMINAL` and its END
marker from `~/.profile`, preserving other changes.

For MCP, `agentops__observe` accepts optional `summary_only: true` for an
exact issue and dispatch timestamp. This read returns a versioned summary
with state and available execution/delivery booleans, not the report,
findings, provenance or progress. A missing flag means the state did not
provide that information; it is not a negative confirmation.
Full observations are unchanged when the option is omitted or false.

### Findings validation and manual review

A completed Codex process, validated findings, and confirmed GitHub delivery
are separate facts. Inspect an exact run with `agent observe OWNER/REPO#NUMBER
--at TIMESTAMP --json`. A legacy receipt may have no rejection reason;
new invalid findings carry a stable code without rejected text. Compatible
one-shot Codex CLI runners receive a JSON schema and a private temporary
final-message file; managed continuation turns retain their control-marker
protocol. All paths use the same strict local validation.

For an invalid terminal run, `agent review-findings OWNER/REPO#NUMBER --at
TIMESTAMP` reports whether an original response is available for review.
If you independently establish the provenance of a retained original final
message, add `--original-final /path/to/private-file` (and `--structured`
for a bare schema JSON response). The file must be a private regular file
owned by the local operator. This is an explicit local read-only review,
not proof of source provenance. It returns only a validated candidate or
a safe reason, never raw rejected text, and does not rewrite receipts,
publish comments, release reservations or run Codex. If no original can
be safely tied to the run, the result remains unavailable.
