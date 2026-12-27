# Managed App Server execution evidence (P2, epic #157)

## Current scope

Remote #1262 and AgentOps #266 supersede legacy reservation and rollout
descriptions below. These historical mechanisms are not acceptance criteria
for new work. Remote transports authorized operations. Local operational
evidence supports the current task. Installation discards pending dispatch,
and rollback cannot restore it. Completed history does not gate admission.
For diagnostic retention see [service diagnostics](service-diagnostics.md).

The existing opt-in backend now retains private, immutable-binding evidence per
accepted issue/dispatch timestamp under dispatch/app-server. No new admission
route, credentials, network listener, auto-retry or automatic activation.

| Phase | Evidence |
| --- | --- |
| prepared | Existing admission, canonical workspace, protected Codex home, policy digest, private account partition, optional prior thread |
| launch_pending | Validated exact thread, durably recorded before turn/start |
| acknowledged | Exact turn ID from correlated response |
| terminal_observed | Matching terminal notification and allowlisted error code |
| process_reaped | Existing bounded App Server process cleanup succeeded |

A missing acknowledgment may conceal a launched turn. An acknowledged turn or
even a terminal notification does not prove external effects, process cleanup,
report delivery or authorization to resume. Use current application-local task evidence. Only a reaped matching
terminal result can enter existing reporting/yield handling, and successful
legacy-shaped output must match the recorded thread. Never retry uncertain
launches or fall back to codex exec mid-flight. Keep journal data private;
it contains no prompt, raw answer, error text, credentials, or raw account ID.

This implementation adds durable evidence and explicit same-owner control, not
automatic reconciliation or release. P3 owns quota suspension/resumption. Canary remains gway-001 only,
feature flags unchanged.


## Read-only recovery inspection

`agent app-server-inspect OWNER/REPO#NUMBER --at TIMESTAMP --json` inspects a
recorded dispatch only. With the recorded account and Codex home still matching,
a separate bounded stdio server issues metadata-only `thread/read` followed by
`thread/turns/list` with itemsView=notLoaded, then rechecks thread metadata.
The returned thread, canonical workspace and unique exact acknowledged turn must
match. An unacknowledged launch never searches for a guessed turn. Output contains
fixed states and allowlisted error codes, no history items, raw IDs, binding paths
or account hashes. It refuses inconsistent or racing observations.

This command does not prove the original process stopped, nor release or update
the original dispatch, journal or outbox. A terminal history
record is evidence only. Pagination scans at most 8 pages of 32 turns, with a
4 MiB aggregate / 1 MiB frame cap and 15s RPC deadline; no items are hydrated.
The complete bounded scan is required even when the target appears early.
Repeated cursors, duplicate turn identities, missing or malformed history,
changed metadata and exhausted limits fail closed. Metadata comparison is not
a transactional server snapshot. Interrupt must be
delivered to the original live connection (not blindly resume a thread on a
new server). No inference or automatic retry is performed.


## Local interruption

`agent app-server-interrupt OWNER/REPO#NUMBER --at TIMESTAMP --json` is a
same-owner local request (not a new MCP surface or remote authorization).
It requires an acknowledged journal and atomically records a single request.
After acknowledgement the Linux worker watches the current journal inode
with a nonblocking close-on-exec inotify descriptor. It waits on that descriptor
and JSON-RPC together. Replacement or invalidation prompts a locked reread
after rearming. No event payload is trusted. A two-second reconciliation
check covers lost hints. Without a watch the prior 250 ms check remains.
Scoped authorization deadlines still apply. The first check follows the
initial receive, so requests already present at startup are observed too.
The live writer checks its original account, workspace, policy, Codex home
and prior thread, claims the exact thread/turn and persists send intent
before issuing one `turn/interrupt`
RPC on its existing pipe. Duplicate requests do not resend. Pending operator
answers are discarded once claimed; privileged requests remain unanswered.
An acknowledgment is not termination, release, reporting, or retry authority.
A matching terminal notification and process cleanup are still required.
If cancellation races a successful yield, keep the dispatch unresolved rather
than start another segment. A dead worker cannot consume a request; use
read-only inspection and existing explicit recovery procedures. No separate
credential or listener is introduced; same-user processes are not an OS
security boundary.

## Crash-boundary acceptance

Synthetic subprocesses exit abruptly after each journal phase and interrupt
send intent. Restarted readers verify the exact durable phase; the accepted
ledger remains unresolved and blocks another task in that repository even
when the app-server child was reaped but reporting did not finish. A journal
alone never creates a terminal report. No inference is required by these tests.

Pinned pagination schema evidence on gway-001 (receipt
21bfe66911e986ac032b3fb3851c1539): ThreadTurnsListParams SHA-256
2a8b93d7d4437cc25e16a1dde16d8db3c338d39e16c5eece2a56e943a21577d7;
ThreadTurnsListResponse SHA-256
9c06257271b91acdc0805efb6b57bea138d9854d7e26a26df6fbc44a6fb770de.


## P3.1 — structured terminal outcome

The exact known CodexErrorInfo variants are derived from the generated stable
0.173.0 ErrorNotification and TurnCompletedNotification schemas (receipt
4fadda91806e0adc07cf1e4a944a1232; unchanged pinned SHA-256 fingerprints).
Object variants are projected to their allowlisted variant names, with HTTP
status and provider detail discarded; a 429 is not proof of included quota
exhaustion. Unknown/future variants remain unknown. No output-text matching.

quota_outcome distinguishes included quota, rate limiting, session/context
budget, spending controls, service capacity, policy, authentication,
configuration, sandbox, transport, execution conflict and unknown errors.
Only the exact failed terminal turn with usageLimitExceeded, reaped process,
and no interrupt request is a candidate for later quota recovery. Earlier
error notifications (even willRetry=false) never replace terminal evidence.
Journal.classify derives this from the existing private durable journal;
app-server-inspect reports recorded_outcome and, when available, the separate
history_category. History alone is never a recovery authorization.

P3.1 does not change admission, reporting, capacity or continuation behavior.
P3.2 must persist the suspended record before releasing any slot, and P3.3/4
must verify current policy, binding, authoritative ordinaryUsageAllowed,
both fresh quota windows and coordination before resuming.


## P3.2 — durable quota suspension and orphan grants

An exact reaped quota failure is fsynced under dispatch/quota-suspensions
before returning a quota_suspended segment. The accepted dispatch is not
terminal; no failure report is created. Local inference capacity is free,
but its repository remains excluded from fresh admission and the shared
Watchtower claim stays reserved. The private account partition and exact
turn are bound to the journal. Status exposes only sanitized suspensions.
No auto-resume or account-wide coordination in this increment.

A mailbox-only Watchtower grant with no local request or acceptance and
older than 24 hours can be retired by reconcile_orphan_grants at scheduler
ticks or fresh submission only after at least 15 minutes of local durable
orphan observation. A retry of the exact frozen identity resets that grace. Exact identity, no local request, no frozen
continuation, and repository/submission locks are rechecked; no live unit
is stopped. At most eight candidate outcomes per pass. A recorded release
still requires Watchtower acknowledgment. Legitimate quota suspensions are
not orphan grants. This is not an age-only timeout for accepted executions.

Automatic stash is deliberately not performed: a mailbox-only grant has no
owned local checkout, while accepted work may have independent jobs or
uncommitted changes. Workspace checkpoint/isolation before new work on an
abandoned accepted checkout needs separate ownership and background-writer
evidence; do not mutate a shared/user checkout on elapsed time alone.

Local stale systemd recovery now rechecks full absence under submission and
repository locks rather than automatically calling systemctl stop. Scheduler
passes inspect at most one stale local candidate, in addition to the bounded
orphan grant sweep. A unit appearing between observations is never stopped.
The existing pending/accepted grace periods remain 5/65 minutes; an accepted
execution must have a bound request marker and no active supervisor evidence.


## P3.3a — managed checkout preservation

Newly provisioned checkouts receive creation provenance bound to repository,
device and inode. Accepted execution binds this identity and refuses a changed
checkout before execution. Existing unmarked checkouts are not moved.
Stale submitted accepted executions with verified absence and a bound clone
are parked before release. Explicit same-owner release --park also supports
quota-suspended submitted work. Background task registry and workspace locks
are held during parking; overlapping registered nonterminal tasks block it.
Repository locks, exact execution identity and registered task receipts are
the cooperative authority. There is no global same-UID process enumeration.
Unwrapped writers are outside this contract and must use separate checkouts. The entire clone is atomically renamed without
replacement to a hidden sibling .parked-<dispatch key>, after a durable intent.
A crash after rename is reconciled by inode, never by overwriting a successor.
Normal provision creates the next clean clone. No stash/reset/clean, deletion
or automatic restoration. Legacy enrollment, direct-worker parking and
long-suspension expiry policy remain follow-up work.


### Cooperative external writers and legacy enrollment

Three writer types share the local repository lock: AgentOps dispatches,
interactive Codex sessions and direct GWay Remote commands. The latter two
use an owner-local wrapper, which does not consume an inference slot:

    agent workspace-run --actor terminal OWNER/REPO -- codex
    agent workspace-run --actor remote --cwd /absolute/checkout OWNER/REPO -- git status

Run the first command from a verified standalone checkout root; it holds the
lock for the child session. For remote multi-step work, use one bounded
command/session or a separate checkout; per-call locks do not reserve time
between calls. GWay Remote must still authorize the existing execution
surface; this is not a new MCP tool or a cross-node claim. Raw terminal
commands that bypass the wrapper are not fenced or detected by parking.
Use the wrapper for managed checkouts, or work in separate checkouts. This
is not OS-level isolation against arbitrary same-UID writers.
No automatic expiry while a kernel lock is held.

Explicit enrollment of an existing, idle checkout under the protected
workspace root uses agent workspace-enroll OWNER/REPO --json. It verifies
origin, absence of local reservations and overlapping registered background tasks
and records provenance only for future dispatches, never an old identity.
Direct systemd recovery also acquires the repository lock and supports
recover-direct --park for an exact attested stopped worker. No automatic
enrollment, restoration, or forced takeovers.


### Independent reservation infrastructure

The generic reservation library lives in arthexis/gway-reserve (PR #1).
It uses the exact existing repository flock path. AgentOps optionally
uses the installed library's path helper and fails closed if its result
differs from the compatibility path. No mandatory private Git dependency
or runtime installation is introduced in this increment.

During migration, gway-reserve run repo:OWNER/REPO -- COMMAND delegates
to the existing AgentOps workspace-run adapter, preserving durable
accepted/suspended admission checks. Generic device/audio/service leases
are independent of AgentOps. Persistent repository leases remain disabled
until every admission path respects the shared lease state. Do not
introduce a second authority or bypass the adapter. Next: pinned release
installation and migration of repository leases, remote multi-call
sessions and eventual Watchtower federation.


### Staged persistent local repository leases

gway-reserve's trusted adapter writes to dispatch/repository-leases under
the existing repo flock, with acquisition also holding submission.lock and
checking accepted/suspended dispatches. Both direct admission and nonblocking
submission refuse any existing lease file, regardless of TTL or optional
library availability. A token-bound writer uses the same flock; the token
is removed from its command environment. Lease inventory is separate from
inference capacity. Repository lease creation/renewal is disabled until a
private migration marker attests all local admission consumers are migrated.
Nodes with Watchtower coordination refuse creation/renewal until federation
is implemented. This increment does not create the marker or install the
library into AgentOps. Explicit owner release remains possible; expired
repository leases remain reconciliation-required until safe workspace
preservation is implemented, rather than blindly freeing a dirty checkout.

### Immutable bundled reservation adapter

The AgentOps wheel includes an exact reviewed snapshot of the independent
arthexis/gway-reserve Python package (revision 1c3bcaf3ba6db6184f292766ad869e8527b06946).
PIN.json records the upstream Git blob identities; the canonical immutable
installer verifies the installed snapshot with isolated Python and probes the
bundled CLI before switching the AgentOps link. No private-repository fetch or
credential is required at deployment. Update the snapshot and pin together
from an approved upstream revision; do not independently edit the copy.
The independent Ansible installer remains usable for other systems.

Repository status, list --repositories and remote run now route to the same
adapter; the bundled CLI chooses its own release's agent executable. Status
is a local projection, not a Watchtower grant. Generic inventory is separate.
Persistent local leases remain gated; no migration marker is provisioned.
Do not roll back to an admission-unaware release while any repository lease
exists or lease creation is enabled. Coordinated multi-call leases require
Watchtower protocol support and are not activated by this change.

### External lease recovery

New local leases on an existing enrolled or newly provisioned checkout bind
its exact checkout and .git inode to the lease identity before returning a
successful token. Token-bound writers must use that checkout. Existing
unbound leases (including non-managed checkouts) remain manual-only.
On expiry in the same boot, explicit reconcile, fresh submission for that
repository or the bounded scheduler sweep may archive the bound checkout.
The submission gate and repository flock are held; admission, coordination,
workspace provenance and registered background jobs are rechecked. The original checkout is moved via durable intent and no-replace
rename. The exact lease is removed and its directory fsynced only after a
verified parked receipt. A missing/changed binding, reboot, active lock or
ambiguous managed writer keeps the lease fenced. No automatic restore or deletion.
List external receipts with agent workspace-lease archives. Explicit owner
release is still possible; do not use it for work needing preservation.
No raw command or detached-writer fencing beyond the existing cooperative
contract, and no Watchtower activation. Existing unbound leases cannot be
retroactively enrolled for automatic parking.

The scheduler uses a private rotating cursor and attempts at most four lease
records per pass (maximum 4096 entries), including blocked records, so a
permanently unbound reservation cannot starve a recoverable one.


### P3.3b.1 — staged distributed external claims

The node mailbox has a separate external_intents table, domain-separated
identity (repository + caller-generated 64-hex nonce), and private claim
kind=external_repository. The existing issue wire remains unchanged. Both
kinds share the bounded authenticated snapshot/apply exchange and total
history limit; existing issue orphan recovery cannot touch external rows.
Creation requires an explicit external_repository_leases=true setting in
the root-managed node configuration. The coordinator must also support
and enable the new claim kind. There is no central expiry or remote takeover.
External claims contend with every active claim on that repository, while
the existing distinct-issue policy is unchanged.

These are trusted mailbox primitives, not exposed through workspace-lease
or public MCP. The next increment must atomically link a local lease,
checkout and coordinator claim, handle pending/granted-but-unacknowledged
requests, and verify local preservation before terminal evidence. Until
then the local adapter continues to refuse coordinated acquisition.
No configuration, rollout or activation in this change.


### P3.3b.1b — durable distributed adapter (staged library)

The trusted distributed_leases API requires a caller-generated 64-hex secret
before requesting a grant. The local journal stores only its digest and
the exact checkout snapshot, epoch and request clock. Retries use the same
identity; no lease or writer authorization before a matching grant. An
issuing journal precedes publication of the local lease and binding; retries
verify both. Active authorization checks the exact mailbox grant, checkout
and token under the same repository flock. Renewal updates only the local
deadline. Pending cancellation never publishes a lease and waits for a
possibly already committed grant before sending exact terminal evidence.
Granted cancellation/expiry parks the checkout before removing the lease
and records a retiring journal that fences admission until release ack.

The trusted API is not yet connected to CLI acquisition/renew/release or
automatic sweeps. It requires explicit node config and a separate local
migration marker with mode=watchtower. No such marker or flag is deployed.
Unwrapped writers, all-member migration, caller token delivery, bounded
recovery sweeps and public MCP session integration are remaining gates.


### P3.3b.1c — CLI routing and automatic reconciliation

A migrated Watchtower node routes repository acquire/renew/release/reconcile
to the distributed adapter. Callers generate a fresh 64-hex secret before
acquisition, pass it via GWAY_RESERVATION or gway-reserve acquire
--token-stdin, and retry with the same owner and TTL. Pending, contended and
grant_pending_publication are not execution grants. Retired secrets cannot be
reused. Local-only and generic acquisition continue issuing their own tokens.
When the root-managed external flag is enabled, tokenless workspace-run
is denied, including on a repo without a local journal. Enroll managed
checkouts before activation. Raw shell/MCP write surfaces remain cooperative;
do not enable until every participating writer is migrated.
Status/list report sanitized local projections, not central liveness.
The scheduler scans at most four distributed journals per pass using a
durable rotation cursor, independently of the local lease inventory; it
can retire expired requests, continue cancellation and finish acknowledged
releases even when no local lease exists. It never publishes a granted lease
without a caller retry. No TTL-only remote takeover or automatic restore.
The bundle pin includes upstream gway-reserve d5959e3b33699bd0c94f947f73c6236300f4ab16.
No deployment or configuration changes.


### P3.3b.2 — persistent owner-local MCP workspace sessions

The existing federated AgentOps provider exposes workspace_session_open,
status, renew and close. Mutations require the existing gway:execute scope.
Caller supplies a fresh stable 32-hex session ID (not a secret), repository,
and TTL for open; retries use exactly the same parameters. A private owner
journal retains the generated reservation secret, never returned in MCP or
put in command arguments. The node's existing distributed lease adapter is
the only authority; no extra coordinator or inference slot. Pending grants
cannot execute. Use the same target node across calls. After grant, existing
authorized node_exec can run:

    agent workspace-session-run SESSION_ID -- git status

This wrapper uses the bound managed checkout and passes the private token
directly to the local writer guard. No new arbitrary-command MCP method.
Close preserves the checkout via distributed retirement and may return
release_pending; retry/status after the existing scheduler acknowledges.
The distributed sweep recovers expired work independently of MCP connection.
Session records are bounded to 4096; no reuse or automatic deletion. Session
IDs are owner-local references, not per-principal ACLs; anyone with the
existing trusted execute authority on that node can act on a session. Raw
node_exec and direct GitHub mutations remain outside cooperative fencing.

Separate private workspace-sessions-enabled.json requires schema=1 and
repositories list of exact normalized names; distributed activation and
root-managed Watchtower flag are additionally required for open/renew/run.
Status and retirement remain possible after disablement. Do not enable before
all writer entrypoints and members are migrated. No config or rollout here.

Session journals also pin the Watchtower epoch; changes fail closed. The scheduler separately rotates up to four session records per pass to finish durable close intents or mark acknowledged sessions closed, without granting or renewing work. Closed session references are retained as tombstones.


### Local account recovery probe

The AgentOps scheduler reads its own policy and pending suspension evidence.
A local quota_probe_coordination opt-in enables ordinary probes. An exact
administrator-approved continuation can use its one-shot scope instead.
No Watchtower permission, mailbox entry or release acknowledgment is needed.
The account, node, epoch, policy and provider evidence must remain valid.
A reader with uncertain cleanup cannot run again. Cooldowns and local
reader exclusion do not serialize separate installations.


### P3.4a — first same-thread quota recovery segment (disabled)

The owner-local quota-resume.enabled file is additionally required, as are
managed App Server, the original destination acceptance, an unchanged
implementation issue policy, the original account/CODEX_HOME and enrolled
checkout, and a locally verified eligible quota probe after suspension
(max age 120 seconds). The scheduler can queue one fixed transient systemd
worker under the original repository and capacity locks. Its durable queued
intent counts against inference capacity and fences stale/manual legacy release;
no second acceptance, no new issue claim and no repeated systemd launch.
The worker resumes the exact thread, verifies the latest turn is the exact
reaped quota-failed turn, and rechecks backend ordinary permission plus both
fresh windows on the same App Server connection before sending turn/start.
The prompt is continuation, not replay of the original task. The new turn
has a separate immutable journal under quota-resume-segments and cannot
reuse the previous turn ID. Only verified reaped completion may report and
settle the original claim. No legacy fallback. A second quota exhaustion,
ambiguous launch or preflight rejection stays fenced; no blind retries.
Follow-up: chained quota suspensions, exact worker recovery and interrupt,
durable reporting/release reconciliation and integration acceptance. The
pre-turn quota read is a launch authorization check, not a background probe.
No flag or deployment in this change.

The scheduler rotates at most four candidates per tick with a private durable cursor, queues at most one worker, and rechecks the current runtime's canonical CODEX_HOME as well as its account at each authorization check.

### P3.4b — successive quota segments and exact reconciliation

Each attempt has a bounded generation (1–256), a distinct transient unit and immutable
segment journal. Original acceptance and repository claim never change. A reaped
quota-failed segment publishes a new suspension pointing to the exact latest turn;
old probe receipts cannot authorize a new segment. Previous attempt records are
archived before advancing. Late workers must match the current generation. A queued
unit absent after a five-minute grace can be revoked under both locks; a running
pre-launch worker requires exact inactive systemd invocation evidence. Prepared or
absent segment evidence permits retry only after a new quota probe; launch_pending
or acknowledged uncertainty never replays. A reaped terminal segment may recover
its report with missing findings if output was lost. Terminal receipt precedes report
and mailbox release, and a local repository fence remains until acknowledgement.
Reconcile with agent quota-resume-reconcile REF --at TIMESTAMP --generation N;
rotating scheduler recovery examines up to four records independently of activation.
Legacy generationless records remain fenced for manual review. No activation or
production rollout. Exact live interrupt and read-only inspection are exposed as quota-resume-interrupt
and quota-resume-inspect with the same generation argument. An operator may
explicitly use quota-resume-reconcile --retire for ambiguous launched work
only after exact inactive supervision is proved. Durable retirement intent
precedes parking; interruption report and central release are reconciled
idempotently. No claim of remote effects or safe replay is inferred.

### P3.5a — retained-claim external receipt waits

An optional private external-await.enabled flag (also requires quota-resume.enabled,
managed App Server and coordinated account/repository authority) exposes await-ci and
await-background to the original managed turn. Register an already-started exact
GitHub run ID, attempt and full SHA, or an existing background download/extract ID,
with a fresh 32-hex watch ID. Return exactly AGENT_OPS_AWAIT: WATCH_ID. No external
work is launched by this interface. A successful reaped non-interrupted turn binds
the watch to its context, authorized repository and original checkout, retains the
central claim and frees the local inference slot. Scheduler reads at most four
unresolved watches per pass using fixed read-only providers, pins terminal receipts
immutably, then demands a fresh eligible coordinated quota observation after the
receipt. Resume uses the original acceptance and exact same-thread generation worker;
failed/cancelled external outcomes are data, not permission to retry. No raw logs,
credentials or arbitrary command input. Previous legacy AGENT_OPS_YIELD remains unchanged.
Initial external wait can be followed by quota suspension chains; additional awaits
inside a resumed turn, exact Ansible/render receipt adapters, operator retirement
of initial waits and live integration acceptance remain follow-up increments.
No flag changes or deployment.

### P3.5b.1 — chained external waits
A resumed segment may register a new watch with a fresh context. The exact final marker intent is retained before process_reaped; reconciliation consumes that marker without replay. A source generation is archived and bound to its terminal turn. No deployment or activation.

Explicit quota-resume-reconcile --retire on generation zero or a suspended generation requires the exact external producer's terminal receipt. It never cancels the provider, never infers inactivity from age, and parks only after local writer checks. Generation zero is an original reaped wait, with epoch pinned when the wait is registered; older initial waits without epoch remain fenced. Durable retirement/report/central acknowledgement reuse the P3.4 path.

### P3.5b.2 — terminal-only producer adapters (staged)
Ansible reads the fixed root-owned broker request receipt (exact application,
request ID, revision, declaration digest and exit status). Normal private root
permissions mean it remains unavailable until an authorized read projection is
installed. Aeon Score reads existing terminal owner/tombstone records on this
node only; requires private render-receipt-principals.json with schema 1 and an
explicit list of allowed 24-hex principals. Verifies job identity and MIDI digest,
not artifact availability. No new credentials, sudo, job launch or status mutation.
Remote producer federation/read projection and live validation remain gated.

### P3.5c — protected producer federation
Ansible/render watches are no longer locally read by the scheduler. Fixed internal receipt-query/receipt-apply operations use the same authenticated Watchtower coordination relay and epoch. Only a durably suspended exact watch with retained issue claim can be observed/applied; terminal receipts are immutable and duplicate terminal delivery is safe. The operator must explicitly delegate the exact watch, source/target and existing producer principal in Watchtower; no principal or bearer is accepted from AgentOps. No new public MCP action. No fallback to private producer files. No activation or deployment.

### P3.6a — original await crash fence
Arm a private epoch/context-bound intent before the original managed turn can start an external wait. After child cleanup, persist the exact final marker (or verified ordinary result) before process_reaped. A crash before marker confirmation stays fenced; a reaped exact await intent can be recovered by the bounded scheduler or quota-resume-reconcile --generation 0 without inference. Old generic release cannot retire this uncertainty. Retirement revalidates the immutable terminal receipt digest across archive/release retries; resumed and federated waits require matching source epoch. Existing generationless records lacking epoch remain fenced. No configuration or deployment.

### #204: one invocation-scoped compute continuation (staged)

The separately approved root-owned file
`/etc/gway-agent-ops/managed-continuation-scope.json` is optional. It is
not installed by deployment and does not enable any global flag. It uses
the same protected file/ancestor validation as compute approvals. Its
exact schema-1 fields are:

- node (gway-001), issue (canonical trusted owner/repo#N), at (normalized
  UTC microsecond dispatch timestamp), epoch (existing coordination epoch);
- workspace and codex_home (canonical absolute paths), account (existing
  runtime account digest), policy (trusted issue policy digest);
- task_id, watch_id (distinct stable 32-hex IDs), approval_sha256 (approved
  compute recipe digest), probe_nonce (64-hex), expires_at (UTC, at most
  24 hours after at).

Only the exact manually managed eligible initial issue may select the
scoped runner, subject to ordinary admission and its verified local
acceptance. The private dispatch journal pins the complete authority
digest once. No legacy fallback after binding; expiry, changed or missing
authority fences execution. Only the approved compute receipt and exact
armed context/watch are accepted. No legacy yield, native questions,
approval RPCs, arbitrary external producers or chained scoped resume.
The resumed turn must be the exact original thread with a new turn ID.
Existing durable cleanup, reporting, release and uncertain recovery remain
authoritative. Do not remove the pin or infer successful cleanup on expiry.

With ordinary probes disabled, only the exact scoped nonce can be used
after the terminal producer receipt is observed. Old scoped results cannot
authorize new work or allow the same one-shot permission to be reused.

Scoped protocol selection requires exactly codex-cli 0.177.3 or 0.177.4; legacy
runner selection is unchanged. On the development canary, experimental
JSON Schema generation and credential-free stdio initialize/reap using
temporary HOME/CODEX_HOME passed. Inspected thread/start/resume,
turn/start/completed, thread/turns/list, account rate-limit and item
completion shapes. Synthetic tests exercise the same lifecycle projections
and reject unsupported questions, approval RPCs, ambiguous output and
revoked scope. No live inference or actual same-thread resume has yet
been fully accepted on 0.177.3. On gway-001 the 495 generated experimental
JSON schemas for 0.177.3 and 0.177.4 were byte-identical; both binaries
passed credential-free initialize, idle thread/start, noninteractive policy
and process reap using the existing transport. No turn/start was sent in
that comparison. Full materialized continuation remains a live acceptance
gate. The scope is not an OS sandbox. Do not activate
until coordinated review, exact CI and separate rollout authorization.

#### Coordinated review gates

Use the explicit MCP submission route: the request marker pins the scope
digest before creating the coordinator-visible intent. It cannot become
node-local or fall back to a legacy invocation after scope revocation.
The accepted scope pin retains its immutable authorization fields for
evidence-only reconstruction of a captured/reaped wait after revocation.
This historical pin never authorizes a new probe or resume. The running
scope checks local account, runtime home, workspace provenance, epoch and
retained claim; the ordinary trusted issue guard is still checked before
each turn. Never activate scoped and general quota coordination together.

Generate the central allowlist entry from the exact node candidate:
`issue_identity=coordination.keys(issue,at)[1]` and
`account_partition,probe_identity=coordination.quota_keys(account,probe_nonce)`.
Verify identical node, epoch and expiry before publication. Scope removal
must be coordinated: revoke node-side execution first, preserve all
accepted grants and reconcile the exact task/watch/unit; remove central
grant authority only under the separately approved change. Revoking the
central allowlist alone does not cancel a previously reserved probe.
A denied ungranted request remains fenced; do not delete its pending
mailbox row or pretend that a grant was released. Reconcile before
authorizing another scope.

Actual 0.177.3 credential-free thread/start returned the expected idle
identity and cwd. Empty thread history and resume returned -32600:
the thread is not materialized until its first user message. No first
message was sent. The materialized thread/turn lifecycle and exact live
same-thread continuation remain separate live acceptance gates.

If either scoped turn exhausts quota, it remains fenced rather than
entering general quota recovery. For the isolated acceptance only, the
existing explicit quota-resume reconciliation with retirement may settle
the exact reaped quota terminal after both compute authorization paths
are absent. It checks the historical scope, terminal journal and exact
task receipt (or verified absent task before the initial turn's wait)
under the registry lock. It preserves the workspace archive and claim
until the ordinary terminal acknowledgement. Never reauthorize or replay
the scope merely to clean up. This path does not apply to general quota
suspensions.

### Recovery of a stopped pre-journal resume

The worker records its generation as running before the preflight checks
and before creating a segment journal. An exception in those checks is
not a turn acknowledgement. The projection remains uncertain until the
existing exact systemd supervision evidence can be reconciled. For a
loaded, stopped invocation with an unset task counter, reconciliation
requires matching identity, zero main/control PIDs, no restart, the
original kill mode, empty ControlGroup, two identical manager snapshots
and repeated kernel confirmation that the original cgroup is absent.

Reconciliation does not require reactivating the revoked scope or its
compute approval. For the historical scoped test, release the uncertain
admission slot through the existing reconciliation path and preserve
the repository claim until explicit retirement can safely archive the
workspace. Do not replay the generation. The ordinary workspace process
scan is unchanged except for a sanitized error when access is denied.
If that evidence remains unavailable, retirement must remain blocked;
do not skip processes or introduce privileged helpers, new approvals,
or permission changes. The original failing preflight was not recorded
with sufficient detail to prove its cause retrospectively.

The persisted `preflight` phase precedes the runner. A safe diagnostic
records only a fixed stage, allowlisted reason, and timestamp. The existing
recovery sweep can reconcile stopped pre-journal or prepared segments without
live authority; the public projection is `quota_resume_preflight_failed`.
The legacy `retryable` storage phase remains readable, but automatic scheduling
only sees ordinary suspended/waiting work, never a recovered failed attempt.
Capacity release is independent of execution and repository release; the
retained reservation continues fencing writers until the existing retirement
or settlement contract is fulfilled. No new privilege or approval is involved.

The admission summary preserves the existing capacity-counted `reservations`
list and `active_count`; `retained_resume_reservations` separately exposes
local claim evidence for resumptions that no longer consume capacity. These
are local protocol states, not new attestations from Watchtower.

## Event checks before same-thread continuation (#157)

The resume worker reads the latest turn and live account limits on its
original pipe. During those two replies, account changes, closure or
archival of the target thread, a new turn or contradictory terminal
evidence stop preflight. An exact duplicate of the previous terminal
is harmless. A notification cannot replace either full response.
Sparse quota updates are never used to infer available capacity. The
latest-turn read, account binding, applicable windows, 30-second live
freshness check and final authorization guard still apply.

These checks cover events observed while waiting for the two RPCs.
The server does not provide an atomic compare-and-start transaction.
A disconnect after launch intent remains ambiguous. Reconcile the exact
generation with quota-resume-reconcile. A missing acknowledgement cannot
justify a second turn or a fallback to legacy exec. The ordinary RPC
helper retains its prior behavior outside this opt-in preflight.

The synthetic test_local_resume_cli_event_boundary fixture counts one
latest-turn read per attempt. An observed closure skips the quota read.
Eight duplicate terminal hints still require just one live quota read
and the five normal segment journal writes. Duplicate interrupt requests
produce a single interrupt RPC. Repeated reconciliation of a lost launch
acknowledgement produces no segment or resume-record writes. These counts
exclude unrelated task, workspace, reporting and OS activity.
